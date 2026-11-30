from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import act, book, report, respond, send, status
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared scenario clock
from test_followup_cadence import team as team  # noqa: PLC0414 — required by the controlled-clock team
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import change, nurse_checkin_action, staff_assignment
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle
from test_patient_entry import team_case

from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.knowledge import RELEASE
from continucare_v2.patient_assist import (
    asks_next_action,
    report_question,
    scheduled_checkin_days,
    scheduled_checkin_question,
    submitted_report_day,
)


@pytest.mark.parametrize(("wording", "expected"), [
    ("11月29日我提交了什么近况？", date(2026, 11, 29)),
    ("2025年11月29号我提交的近况是什么？", date(2025, 11, 29)),
    ("2026-11-29提交的近况有回复吗？", date(2026, 11, 29)),
    ("12月32日已提交的近况", None),
    ("12月2日我提交了什么近况？", None),
    ("11月29日还是11月30日我提交的近况", None),
    ("11月29日我还没提交的近况", None),
])
def test_report_calendar_dates_are_exact_and_do_not_guess(wording, expected):
    assert submitted_report_day(wording, date(2026, 12, 1)) == expected


@pytest.mark.parametrize(("wording", "expected"), [
    ("上周三我报了啥？", date(2026, 11, 25)),
    ("上星期天提交的近况有人回复吗？", date(2026, 11, 29)),
    ("这周一我报了什么？", date(2026, 11, 30)),
    ("上礼拜二我报的是什么近况？", date(2026, 11, 24)),
    ("3天前我报了啥？", date(2026, 11, 28)),
    ("两天前我报了什么近况？", date(2026, 11, 29)),
    ("本周五我报了什么近况？", None),
    ("周三我提交的近况是什么？", None),
    ("上周三还是昨天我已经提交了什么近况？", None),
    ("120天前我报了什么近况？", None),
    ("前两天提交的近况是什么？", None),
])
def test_report_relative_date_does_not_fall_back_to_unrelated_latest_record(wording, expected):
    assert report_question(wording) == "dated"
    assert submitted_report_day(wording, date(2026, 12, 1)) == expected


def test_dated_checkin_route_keeps_only_the_two_explicit_requested_dates():
    question = "上周三和两天前，我都按计划签到了吗？"
    wording = scheduled_checkin_question(question)
    assert wording == ("上周三", "两天前")
    assert scheduled_checkin_days(wording, date(2026, 12, 1)) == (date(2026, 11, 25), date(2026, 11, 29))


def test_agent_answers_dated_callback_outcomes_separately_from_the_next_booking(team_on_controlled_clock, cadence):
    patient, nurse, doctor, _, path, _, _, source = team_on_controlled_clock
    fields, move, _ = cadence
    first = move(0, 8).date().isoformat()
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17, 30)
    task = status(nurse, path)["tasks"][0]
    assert act(nurse, path, task, "no_answer").is_success
    move(0, 18, 20)
    assert act(nurse, path, status(nurse, path)["tasks"][0], "no_answer").is_success
    move(0, 18, 45)
    assert act(nurse, path, status(nurse, path)["tasks"][0], "reached").is_success
    today = move(1, 10).date().isoformat()
    assert book(nurse, path, status(nurse, path)["tasks"][0], today + "T14:00").is_success
    source["available"] = False
    reads = source["appointment_reads"]

    def ask(question, actor=patient):
        return send(actor, path + "/ask-plan", {"revision": "1", "question": question})

    history, future = ask("昨晚护士的电话打了吗？今天几点回拨？").json()["replies"]
    assert history["callback_history"]["day"] == first and history["callback_history"]["period"] == "evening"
    assert [item["outcome"] for item in history["callback_history"]["attempts"]] == ["no_answer", "reached"]
    assert "callback_status" not in history and "14:00" in future["answer"]
    asked = ask("昨天护士有给我打过电话吗？").json()["callback_history"]
    assert [item["outcome"] for item in asked["attempts"]] == ["no_answer", "no_answer", "reached"]
    assert ask("前天的电话回访有结果了吗？").json()["callback_history"]["attempts"] == []
    assert ask("昨天护士有给我打过电话吗？", nurse).status_code == 403
    assert ask("昨晚护士的电话打了吗？我现在喘不上气。").json().keys() == {"notice"}
    move(1, 14)
    assert act(nurse, path, status(nurse, path)["tasks"][0], "contacted").is_success
    assert ask("今天几点回拨？").json()["callback_status"] is None
    assert ask("昨天护士有给我打过电话吗？").json()["callback_history"] == asked
    closed = ask("今天的电话回访有结果了吗？").json()["callback_history"]
    assert [item["outcome"] for item in closed["attempts"]] == ["contacted"]
    assert source["appointment_reads"] == reads


def test_agent_uses_exact_beijing_callback_dayparts_without_broadening_the_query(team_on_controlled_clock, cadence):
    patient, nurse, doctor, _, path, _, _, source = team_on_controlled_clock
    fields, move, _ = cadence
    move(0, 8)
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17, 30)
    for hour, minute in ((0, 0), (5, 59), (6, 0), (11, 59), (12, 0), (17, 59), (18, 0)):
        move(1, hour, minute)
        task = status(nurse, path)["tasks"][0]
        assert act(nurse, path, task, "no_answer").is_success
    dated = move(1, 19).date().isoformat()
    move(2, 10)
    source["available"] = False
    before = source["appointment_reads"]

    def ask(question, **context):
        reply = send(patient, path + "/ask-plan", {"revision": "1", "question": question, **context})
        assert reply.is_success
        return reply.json()

    expected = (
        ("昨天凌晨护士打过电话吗？", "overnight", ("00:00", "05:59")),
        ("昨天上午护士打过电话吗？", "morning", ("06:00", "11:59")),
        ("昨天下午护士回访了吗？", "afternoon", ("12:00", "17:59")),
        ("昨天晚上护士打过电话吗？", "evening", ("18:00",)),
    )
    for question, period, times in expected:
        selected = ask(question)["callback_history"]
        assert selected["day"] == dated and selected["period"] == period
        assert [datetime.fromisoformat(item["at"]).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%H:%M")
                for item in selected["attempts"]] == list(times)
    inherited = ask("那天后来接通了吗？", callback_context_day=dated, callback_context_period="afternoon")
    assert inherited["callback_history"]["period"] == "afternoon"
    changed = ask("那天上午后来接通了吗？", callback_context_day=dated, callback_context_period="afternoon")
    assert changed["callback_history"]["period"] == "morning"
    for wording in ("昨天上午和下午护士打过电话吗？", "昨晚十二点左右护士打过电话吗？", "上午护士打过电话吗？"):
        uncertain = ask(wording)
        assert "callback_history" not in uncertain and ("时段" in uncertain["answer"] or "哪一天" in uncertain["answer"])
    assert source["appointment_reads"] == before


def test_phone_keeps_yesterdays_calls_visible_when_todays_booking_changes(browser, cadence):
    fields, move, scheduler = cadence
    first = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, nurse, *_ = team_case(store, first, scheduler, fields)
    actor = store.login(invite, role="patient")
    store.detail(actor, visit)
    move(0, 18, 20)
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    move(0, 18, 45)
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task["id"], "reached", uuid4().hex, "", task["basis"])
    today = move(1, 10).date().isoformat()
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.plan_callback(nurse, visit, task["id"], today + "T14:00", uuid4().hex, task["basis"])
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 740}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.clock.install()
        page.goto(address + "/preparation#invite=" + invite)
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("还没有发出的合成近况草稿。")
        page.get_by_label("我想问", exact=True).fill("昨晚护士的电话打了吗？今天几点回拨？")
        page.get_by_role("button", name="提问", exact=True).click()
        history = page.get_by_role("region", name="指定日期的回访记录")
        expect(history.get_by_text("护士登记未接通", exact=True)).to_be_visible(timeout=2500)
        expect(history.get_by_text("护士登记已接通，待后续回访", exact=True)).to_be_visible()
        expect(history).to_contain_text("18:20")
        expect(history).to_contain_text("18:45")
        current = page.locator("#personal-answer [data-callback-reply]")
        expect(current).to_contain_text("14:00")
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.plan_callback(nurse, visit, task["id"], today + "T15:00", uuid4().hex, task["basis"])
        page.clock.fast_forward(6000)
        expect(current).to_contain_text("15:00")
        expect(history).to_contain_text("18:20")
        expect(history).not_to_contain_text("15:00")
        expect(draft).to_have_value("还没有发出的合成近况草稿。")

        def ask(text):
            page.get_by_label("我想问", exact=True).fill(text)
            with page.expect_response("**/ask-plan") as response:
                page.get_by_role("button", name="提问", exact=True).click()
            return response.value

        mixed = ask("那晚后来接通了吗？")
        assert "callback_context_day" not in mixed.request.post_data_json
        assert "哪一天" in mixed.json()["answer"]
        assert ask("昨晚护士的电话打了吗？").json()["callback_history"]["period"] == "evening"
        expect(history.get_by_text("护士登记已接通，待后续回访", exact=True)).to_be_visible()
        continued = ask("那晚后来接通了吗？")
        assert continued.request.post_data_json["callback_context_day"] == first.isoformat()
        assert continued.json()["callback_history"]["period"] == "evening"
        assert len(continued.json()["callback_history"]["attempts"]) == 2
        afternoon = ask("昨天下午护士回访了吗？")
        assert afternoon.json()["callback_history"]["period"] == "afternoon"
        expect(history).to_contain_text("12:00–18:00")
        expect(history).to_contain_text("该时段未查到")
        assert ask("那天晚上后来接通了吗？").json()["callback_history"]["period"] == "evening"
        expect(history).to_contain_text("18:45")
        ambiguous = ask("后来接通了吗？")
        assert "callback_history" not in ambiguous.json() and "哪一天" in ambiguous.json()["answer"]
        assert ask("那今天护士打过电话了吗？").json()["callback_history"] == {
            "day": today, "period": "day", "attempts": [],
        }
        expect(draft).to_have_value("还没有发出的合成近况草稿。")


@pytest.mark.parametrize("prior_draft", [False, True], ids=["new-message", "existing-unsent-message"])
def test_after_a_missed_call_patient_can_offer_a_time_without_creating_a_booking(browser, cadence, prior_draft):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, nurse, nurse_code, _ = team_case(store, day, scheduler, fields)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    move(0, 17, 30)
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    note = "合成：周二下午 2 点到 4 点方便接听。"
    previous = "已经写好、还没发送的合成留言。"

    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as phone,
        browser.new_context(viewport={"width": 1280, "height": 830}) as desk,
    ):
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        message = page.get_by_label("想请护士确认什么？", exact=True)
        if prior_draft:
            page.get_by_role("button", name="给随访护士留言", exact=True).click()
            message.fill(previous)
            page.get_by_role("button", name="收起草稿", exact=True).click()
        callback = page.get_by_role("region", name="护士回访进展", exact=True)
        expect(callback).to_contain_text("下一次回拨时间待安排")
        action = callback.get_by_role("button", name="留言告诉护士方便接听时间", exact=True)
        action.click()
        expect(message).to_be_focused()
        expect(message).to_have_attribute("placeholder", "例如：周二下午 2 点到 4 点方便接听。")
        expect(message).to_have_value(previous if prior_draft else "")
        assert store.detail(patient, visit)["task"]["events"] == []
        message.fill(note)
        with page.expect_response("**/action") as sent:
            page.get_by_role("button", name="确认发送", exact=True).click()
        assert sent.value.ok and sent.value.request.post_data_json["detail"] == note
        expect(action).to_have_count(0)
        expect(callback).to_contain_text("下一次回拨时间待安排")

        workstation = desk.new_page()
        workstation.goto(origin + "/preparation?visit=" + visit)
        workstation.get_by_label("访问码", exact=True).fill(nurse_code)
        workstation.get_by_role("button", name="进入工作区", exact=True).click()
        expect(workstation.get_by_text(note, exact=True)).to_be_visible()
        saved = scheduler.status(nurse, visit)["tasks"][0]
        assert saved["id"] == task["id"] and saved["next_callback"] is None and saved["bookings"] == []
        assert [event["detail"] for event in store.detail(patient, visit)["task"]["events"] if event["action"] == "ask"] == [note]


@pytest.mark.parametrize("when_reported", [10, 17, 18, None], ids=["on-time", "at-cutoff", "late", "skipped"])
def test_agent_reads_the_signed_schedule_for_each_day_without_counting_independent_reports(
    team_on_controlled_clock, cadence, when_reported,
):
    patient, nurse, doctor, _, path, _, _, source = team_on_controlled_clock
    fields, move, scheduler = cadence
    first = move(0, 8).date().isoformat()
    assert send(doctor, path + "/cadence", {**fields, "ends": first}).is_success
    assert patient.get(path).is_success
    move(0, 10)
    first_state = status(patient, path)
    if when_reported is None:
        assert send(patient, path + "/cadence/skip", {
            "schedule": str(first_state["schedule"]["id"]), "day": first,
        }).is_success
        expected, record = "skipped", None
    else:
        move(0, when_reported)
        saved = respond(patient, path, status(patient, path), "same")
        assert saved.status_code == 201
        expected, record = ("late" if when_reported >= 17 else "on_time"), saved.json()["id"]
    today = move(1, 10).date().isoformat()
    separate = send(patient, path + "/checkins", {
        "revision": "1", "trend": "better", "body": "今天单独补充的合成近况。",
        "separate": "1", "request_id": uuid4().hex,
    }).json()["id"]
    source["available"] = False
    reads = source["appointment_reads"]

    def ask(question, actor=patient, revision="1"):
        return send(actor, path + "/ask-plan", {"revision": revision, "question": question})

    response = ask("我昨天和今天都按计划签到了吗？")
    assert response.is_success
    rows = response.json()["scheduled_checkin_days"]
    assert [(row["day"], row["state"], row.get("report_id")) for row in rows] == [
        (first, expected, record), (today, "no_schedule", None),
    ]
    assert separate not in response.text
    assert ask("我昨天和今天都按计划签到了吗？", nurse).status_code == 403
    assert ask("我昨天和今天都按计划签到了吗？", revision="2").status_code == 409
    assert ask("昨天签到了吗？我突然喘不上气。").json().keys() == {"notice"}
    assert source["appointment_reads"] == reads
    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_checkins").fetchone()[0] == (2 if record else 1)


def test_resigning_does_not_erase_a_prior_checkin_that_already_became_nurse_work(team_on_controlled_clock, cadence):
    patient, nurse, doctor, _, path, _, _, _ = team_on_controlled_clock
    fields, move, _ = cadence
    first = move(0, 8).date().isoformat()
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    previous = status(patient, path)["schedule"]["id"]
    last = move(1, 10, tick=False).date().isoformat()
    move(0, 18)
    assert status(nurse, path)["tasks"][0]["kind"] == "contact"
    assert send(doctor, path + "/cadence", {
        **fields, "schedule": str(previous), "starts": last, "ends": last,
    }).is_success
    move(1, 10)
    sent = send(patient, path + "/ask-plan", {"revision": "1", "question": "我昨天，今天都按计划签到了吗？"})
    assert sent.is_success
    assert [(row["day"], row["state"]) for row in sent.json()["scheduled_checkin_days"]] == [
        (first, "cutoff_passed"), (last, "pending"),
    ]


def test_phone_can_open_yesterdays_exact_checkin_from_the_agent_even_when_today_is_unscheduled(browser, cadence):
    fields, move, scheduler = cadence
    first = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, _, _, _ = team_case(store, first, scheduler, {**fields, "ends": first.isoformat()})
    actor = store.login(invite, role="patient")
    store.detail(actor, visit)
    move(0, 10)
    schedule = scheduler.status(actor, visit)["schedule"]["id"]
    saved_text = "昨天按计划提交的合成说明。"
    record = store.record_checkin(actor, visit, 1, "same", saved_text, uuid4().hex,
                                  occurrence=(schedule, first.isoformat()))
    move(1, 10)
    separate = store.record_checkin(actor, visit, 1, "better", "今天单独补充的合成近况。", uuid4().hex, separate=True)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("仍在写的另一条合成草稿。")
        page.get_by_label("我想问", exact=True).fill("昨天和今天，我都签到没？")
        page.get_by_role("button", name="提问", exact=True).click()
        result = page.get_by_role("region", name="分日签到状态", exact=True)
        expect(result.get_by_text("已按时签到", exact=True)).to_be_visible(timeout=2500)
        expect(result.get_by_text("未查到当天有签到安排", exact=True)).to_be_visible()
        with page.expect_response(lambda reply: reply.url.endswith("/checkins?include=" + record)) as exact:
            result.get_by_role("button", name="查看该次签到", exact=False).click()
        assert exact.value.request.method == "GET"
        expect(page.locator("#checkin-" + record)).to_be_focused()
        expect(page.locator("#checkin-" + record)).to_contain_text(saved_text)
        expect(page.locator("#checkin-" + separate)).not_to_be_focused()
        page.get_by_label("我想问", exact=True).fill("护士核对这条签到记录了吗？")
        with page.expect_response("**/ask-plan") as asked:
            page.get_by_role("button", name="提问", exact=True).click()
        assert asked.value.json()["checkin_memory"]["id"] == record
        assert asked.value.request.post_data_json["report_context"] == record
        expect(draft).to_have_value("仍在写的另一条合成草稿。")


@pytest.mark.parametrize("ask_appointment", [False, True], ids=["history-only", "mixed-with-appointment"])
def test_returning_phone_keeps_verified_checkin_history_during_hospital_outage(browser, cadence, ask_appointment):
    _, move, scheduler = cadence
    first = move(0, 10).date()
    day = (first + timedelta(days=4)).isoformat()
    store = scheduler.store
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    online = True

    def hospital(*_args):
        return (200, hospital_bundle(day)) if online else (503, {})

    with stub_api(hospital) as upstream:
        reader = HospitalReader(upstream)
        authority = read_visit(reader, "TEST-A")
        for owner in (doctor_id, nurse_id):
            store.set_hospital_scope(owner, authority["namespace"], "TEST-A", "合成随访")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成随访", "instruction": "合成准备材料。",
            "provenance": "合成院内签署", "contact": "010-55550123", "appointment": day,
        }, uuid4().hex, authority, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        actor = store.login(invite, role="patient")
        store.detail(actor, visit)
        saved = "已提交的合成近况原文。"
        report_id = store.record_checkin(actor, visit, 1, "same", saved, uuid4().hex, separate=True)
        with (
            voice_browser_server(store.path, None, hospital=reader) as address,
            browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as device,
        ):
            page = device.new_page()
            page.clock.install()
            page.goto(address + "/preparation#invite=" + invite)
            expect(page.locator('[data-appointment="time"]')).to_have_text("09:40")
            draft = page.get_by_label("想告诉护士的变化", exact=True)
            draft.fill("另一条未发送的合成草稿。")
            question = "我上次报了什么？"
            if ask_appointment:
                question += "复诊几点到？"
            page.get_by_label("我想问", exact=True).fill(question)
            page.get_by_role("button", name="提问", exact=True).click()
            answer = page.locator("#personal-answer")
            history = answer.get_by_role("region", name="已提交近况", exact=True)
            expect(history).to_be_visible()
            expect(answer.locator("[data-hospital-appointment]")).to_have_count(int(ask_appointment))
            online = False
            page.clock.fast_forward(31000)
            page.locator("#guide-title").focus()
            with page.expect_response(lambda response: response.url.endswith("/api/visits/" + visit)) as refreshed:
                page.evaluate('document.dispatchEvent(new Event("visibilitychange"))')
            assert refreshed.value.json()["appointment_status"] == "unavailable"
            expect(page.locator("#appointment-verification-notice")).to_contain_text("现在无法核对医院预约")
            expect(answer.locator("[data-hospital-appointment]")).to_have_count(0)
            expect(history).to_be_visible()
            expect(draft).to_have_value("另一条未发送的合成草稿。")
            with page.expect_response(lambda response: response.url.endswith("/checkins?include=" + report_id)) as exact:
                history.get_by_role("button", name="查看这条近况", exact=True).click()
            assert exact.value.request.method == "GET"
            expect(page.locator("#checkin-" + report_id)).to_contain_text(saved)
            expect(page.locator("#checkin-" + report_id)).to_be_focused()


def test_today_first_action_is_grounded_in_private_live_state_and_continues_during_his_503(
    team_on_controlled_clock, cadence,
):
    patient, nurse, doctor, terminal, path, _, _, source = team_on_controlled_clock
    fields, move, _ = cadence
    first = move(0, 8).date().isoformat()
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    source["available"] = False
    reads = source["appointment_reads"]

    def ask(question="今天先做什么？", client=patient, revision="1"):
        return send(client, path + "/ask-plan", {"revision": revision, "question": question})

    pending = ask("所以我今天应该先干嘛？").json()
    assert pending["today_action"] and "09:00" in pending["answer"]
    assert pending["target"] == "#reminder-checkin-title"
    assert ask(client=nurse).status_code == 403
    assert ask(revision="2").status_code == 409
    assert ask("今天先做什么？我突然喘不上气。").json().keys() == {"notice"}
    assert ask("我今天提交了啥？").json()["checkin_day"] == first
    assert ask("我今天提交了啥？").json()["checkin_memory"] is None

    move(0, 10)
    shown = ask("我现在要先做什么？").json()
    assert shown["answer"] == "可以先完成今天的随访签到。"
    assert shown["source"] == "本次随访 · 医生签署的签到安排"
    compound = ask("今天先做什么，伤口比昨天更红。").json()["replies"]
    wound = RELEASE.get("wound-observation-recording")
    assert wound and compound[0]["today_action"] and compound[1]["source_url"] == wound.url
    tablets = ask("我今天提交了什么，停药怎么办？").json()["replies"]
    assert tablets[0]["checkin_day"] == first and "开药科室" in tablets[1]["answer"]
    assert "开药科室" in ask("我今天提交了什么停药怎么办？").json()["answer"]

    assert send(patient, path + "/action", change("ask", "合成的普通留言。")).is_success
    message = "这条合成留言已经核对。"
    assert send(nurse, path + "/action", {
        **change("answer", message, version="1"), **staff_assignment(nurse, path),
    }).is_success
    reply = ask()
    assert reply.json()["target"] == "#patient-question-reply-notice" and message not in reply.text
    assert send(patient, path + "/question-answer-open", {"revision": "1", "version": "2"}).is_success
    assert ask().json()["target"] == "#reminder-checkin-title"
    actor = nurse.get("/api/visits").json()["actor"]["id"]
    grant = {"account": actor, "subject": "TEST-A"}
    assert send(terminal, "/api/terminal/scope", {**grant, "label": ""}).is_success
    unstaffed = ask().json()
    assert "核对能否接收" in unstaffed["answer"] and unstaffed["target"] == "#followup-contact"
    assert send(terminal, "/api/terminal/scope", {**grant, "label": "合成签到患者"}).is_success

    note = "合成的 10:00 近况。"
    entry = report(patient, path, "same", note).json()["id"]
    saved = ask("今天我提交了什么近况？").json()
    assert saved["checkin_day"] == first and saved["checkin_memory"]["id"] == entry
    assert saved["checkin_memory"]["body"] == note
    recorded = ask().json()
    assert "已记录" in recorded["answer"] and recorded["target_label"] == "查看签到记录"
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": entry}).is_success
    reply_body = "签发的合成回复，只有打开时查看。"
    assert send(doctor, path + "/checkins/reply", {"checkin": entry, "body": reply_body}).is_success
    response = ask()
    unread = response.json()
    assert unread["target"] == "#patient-report-reply-notice" and reply_body not in response.text
    for question in ("我今天还要做什么？", "我今天还需要做什么？", "我今天还有什么要做？", "今天应该做些什么？"):
        assert ask(question).json() == unread
    for question in ("我今天还要吃药吗？", "今天要做哪些检查？", "今天几点复诊？", "今天护士还会回访吗？",
                     "我今天上报了什么近况？", "我今天要准备哪些复诊材料？", "伤口更红了该怎么办？"):
        assert not asks_next_action(question)
    assert status(patient, path)["next_action"] == {key: value for key, value in unread.items() if key != "today_action"}

    move(0, 11)
    second = report(patient, path, "better", "合成的第二条近况。").json()["id"]
    options = ask("今天我提交了什么近况？").json()["checkin_options"]
    assert {item["id"] for item in options} == {entry, second}
    move(1, 0, 10)
    assert ask("我今天提交了什么近况？").json()["checkin_memory"] is None
    assert len(ask("我昨天提交了什么近况？").json()["checkin_options"]) == 2
    assert source["appointment_reads"] == reads


def test_question_tracks_the_current_signed_checkin_while_patient_types(browser, cadence):
    fields, move, scheduler = cadence
    first = move(0, 8).date()
    _, _, invite, _, _, _ = team_case(scheduler.store, first, scheduler, fields)
    with (
        voice_browser_server(scheduler.store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        expect(page.get_by_role("heading", name="验收用随访")).to_be_visible()
        assistant = page.get_by_role("button", name="今天先做什么", exact=True)
        assistant.click()
        answer = page.locator("#personal-answer")
        expect(answer).to_contain_text("09:00（北京时间）")
        expect(answer.get_by_role("link", name="查看签到安排")).to_be_visible()
        question = page.get_by_label("我想问", exact=True)
        question.fill("合成手填文字，等签到开始仍保留。")
        question.focus()
        question.evaluate("""node => {
          window.agendaOriginalEditor = node;
          node.setSelectionRange(2, 6);
        }""")
        move(0, 10)
        expect(answer).to_contain_text("可以先完成今天的随访签到。", timeout=8500)
        expect(question).to_be_focused()
        assert question.evaluate("node => window.agendaOriginalEditor === node && node.selectionEnd === 6")
        expect(question).to_have_value("合成手填文字，等签到开始仍保留。")
        capture(page, "agenda-updates-without-displacing-the-patient-question-editor", full_page=False)
        answer.get_by_role("link", name="填写今天的签到").click()
        panel = page.get_by_role("region", name="出院计划签到")
        change_select = panel.get_by_label("选择今天的变化", exact=True)
        change_select.focus()
        change_select.select_option("same")
        expect(change_select).to_have_value("same")
        with page.expect_response("**/cadence/report", timeout=8500) as submitted:
            panel.get_by_role("button", name="确认签到", exact=True).click()
        assert submitted.value.ok, submitted.value.json()
        expect(panel.get_by_role("heading", name="今天已记录")).to_be_visible(timeout=8500)
        expect(answer).to_contain_text("今天的签到已记录。", timeout=8500)
        expect(answer.get_by_role("link", name="填写今天的签到")).to_have_count(0)
        expect(question).to_have_value("合成手填文字，等签到开始仍保留。")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        capture(page, "agenda-reflects-the-confirmed-signed-checkin", full_page=False)
