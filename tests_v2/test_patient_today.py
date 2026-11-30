from datetime import date

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared scenario clock
from test_followup_cadence import report, send, status
from test_followup_cadence import team as team  # noqa: PLC0414 — required by the controlled-clock team
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import change, nurse_checkin_action, staff_assignment
from test_patient_entry import team_case

from continucare_v2.knowledge import RELEASE
from continucare_v2.patient_assist import (
    asks_next_action,
    report_question,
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
