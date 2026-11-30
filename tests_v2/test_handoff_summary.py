from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared clock
from test_pilot import ORIGIN, sign_in, write

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import FollowupCadence, stamp

ORIGINAL = "合成患者自报：下午散步时中途休息过。"
CORRECTION = "合成更正：在上午散步时中途休息过。"
SIGNED_REPLY = "合成医生原回复：请补充休息持续了多久。"
PRIVATE_STAFF_NOTE = "合成科室内部便笺，不进入小结打印。"


@pytest.fixture
def followup_summary(cadence, monkeypatch):
    fields, move, cadence = cadence
    store = cadence.store
    now = move(0, 8)
    monkeypatch.setattr("continucare_v2.pilot_summary.utc_now", lambda: stamp(now))
    doctor_id, doctor_key = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成回访护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "院外小结验收患者", "instruction": "携带合成材料。",
        "provenance": "合成签署复诊单 A", "contact": "从出院单上的科室电话联系。",
        "appointment": (now.date() + timedelta(days=6)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    patient_key = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(patient_key)
    yesterday = now.date()
    report_day = (yesterday + timedelta(days=1)).isoformat()
    callback_day = (yesterday + timedelta(days=2)).isoformat()
    store.record_checkin(patient, visit, 1, "same", "本期前的合成历史正文。", uuid4().hex)
    cadence.sign(doctor, visit, {**fields, "starts": report_day})
    now = move(1, 10)
    report = store.record_checkin(patient, visit, 1, "worse", ORIGINAL, uuid4().hex,
                                  separate=True, prepared_day=yesterday.isoformat())
    store.refer_checkin(nurse, visit, report)
    store.reply_checkin(doctor, visit, report, SIGNED_REPLY)
    now = move(1, 17, 3)
    task = cadence.status(nurse, visit)["tasks"][0]
    cadence.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"], staff_note=PRIVATE_STAFF_NOTE)
    callback = cadence.status(nurse, visit)["tasks"][0]
    cadence.plan_callback(nurse, visit, task["id"], callback_day + "T09:30", uuid4().hex, callback["basis"])

    def update_sources():
        nonlocal now
        now = move(2, 8)
        amendment = store.amend_checkin(patient, visit, report, "", "same", CORRECTION, uuid4().hex)
        callback = cadence.status(nurse, visit)["tasks"][0]
        cadence.plan_callback(nurse, visit, task["id"], callback_day + "T10:30", uuid4().hex, callback["basis"])
        return amendment

    return {
        "store": store, "doctor": doctor_key, "doctor_id": doctor_id, "nurse": nurse_key,
        "terminal": terminal_key, "patient": patient_key,
        "visit": visit, "day": report_day, "report": report, "update": update_sources,
    }


def test_summary_signing_checks_current_sources_and_preserves_the_signed_copy(followup_summary, monkeypatch):
    case = followup_summary
    store, visit, day = (case[name] for name in ("store", "visit", "day"))
    app = create_pilot_app(store.path, origin=ORIGIN)
    route = f"/api/visits/{visit}/summary"

    def no_external(*_args, **_kwargs):
        raise AssertionError("Local summaries may not request a model or a new hospital reading")

    monkeypatch.setattr("continucare_v2.pilot.HospitalReader.read", no_external)
    monkeypatch.setattr("continucare_v2.pilot.CareHarness.inquire", no_external)
    with (
        TestClient(app, base_url=ORIGIN) as doctor,
        TestClient(app, base_url=ORIGIN) as nurse,
        TestClient(app, base_url=ORIGIN) as patient,
        TestClient(app, base_url=ORIGIN) as terminal,
    ):
        for label, client in (("doctor", doctor), ("nurse", nurse), ("patient", patient), ("terminal", terminal)):
            sign_in(client, case[label])
        window = {"start": day, "end": day}
        for actor in (patient, terminal):
            assert actor.get(route, params=window).status_code == 403
        assert doctor.get(route, params={"start": day}).status_code == 400
        draft = doctor.get(route, params=window)
        assert draft.is_success and draft.headers["cache-control"] == "no-store"
        snapshot = draft.json()["snapshot"]
        assert snapshot["reports"][0]["original_body"] == ORIGINAL
        assert snapshot["reports"][0]["revision"] == 1 and snapshot["reports"][0]["observation_day"] < day
        assert [item["kind"] for item in snapshot["events"]] == ["original_reply", "no_answer", "booking"]
        assert PRIVATE_STAFF_NOTE not in draft.text
        assert not nurse.get(route, params=window).json()["can_sign"]
        note = "合成医生补充 <请核对>，原文可以保存。"
        request = {**window, "revision": "1", "basis": draft.json()["basis"], "note": note, "request_id": uuid4().hex}
        assert write(nurse, route, request).status_code == 403
        amended = case["update"]()
        assert write(doctor, route, request).status_code == 409
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_signed_summaries").fetchone()[0] == 0

        fresh = doctor.get(route, params=window).json()
        assert fresh["snapshot"]["reports"][0]["amendment_id"] == amended
        assert fresh["snapshot"]["events"][0]["version"] is None
        assert fresh["snapshot"]["open_tasks"][0]["next_callback"].endswith("02:30:00.000+00:00")
        request = {**request, "basis": fresh["basis"], "request_id": uuid4().hex}
        signed = write(doctor, route, request)
        assert signed.status_code == 201
        info = signed.json()
        replay_alias = {**request, "request_id": uuid4().hex}
        assert write(doctor, route, request).json() == write(doctor, route, replay_alias).json() == info
        assert write(doctor, route, {**request, "note": "合成另一版"}).status_code == 409
        printable = route + "/" + info["id"] + "/print"
        html = doctor.get(printable)
        assert html.headers["cache-control"] == "no-store"
        assert all(text in html.text for text in (ORIGINAL, CORRECTION, SIGNED_REPLY, "10:30", "09:30", "合成负责医生"))
        assert "本期记录的期后更正" in html.text and "原填写日期" in html.text and "原提交计划第 1 版" in html.text
        assert "原近况的医生回复" in html.text and "更正版本的医生回复" not in html.text
        assert "&lt;请核对&gt;" in html.text and "<请核对>" not in html.text
        assert PRIVATE_STAFF_NOTE not in html.text and "本期前的合成历史正文" not in html.text
        assert nurse.get(printable).status_code == 200
        assert doctor.head(printable).status_code == nurse.head(printable).status_code == 204
        assert patient.get(printable).status_code == terminal.get(printable).status_code == 403
        store.record_checkin(store.login(case["patient"]), visit, 1, "better", "签后新到的合成近况。", uuid4().hex)
        assert doctor.get(printable).text == html.text
        assert write(doctor, route, replay_alias).json() == info
        assert write(doctor, route, {**request, "request_id": uuid4().hex}).status_code == 409
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_signed_summaries").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM followup_summary_requests").fetchone()[0] == 2
        store.revoke(case["doctor_id"])
        assert doctor.get(printable).status_code == 401
        assert write(doctor, route, request).status_code == 401


def test_hospital_bound_summary_is_local_and_checks_current_grant_and_assignment(cadence):
    from test_followup_team import staffing
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader

    _, move, scheduler = cadence
    store = scheduler.store
    today = move(0, 10).date()
    day = today.isoformat()
    appointment = (today + timedelta(days=4)).isoformat()
    doctor, doctor_key = store.issue_staff("合成原医生", "doctor")
    successor, successor_key = store.issue_staff("合成接班医生", "doctor")
    nurse, _ = store.issue_staff("合成护士", "nurse")
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    read_count = 0
    online = True

    def source(*_args):
        nonlocal read_count
        read_count += 1
        return (200, hospital_bundle(appointment)) if online else (503, {})

    with stub_api(source) as upstream:
        reader = HospitalReader(upstream)
        namespace = hospital_namespace(upstream)
        for staff in (doctor, nurse, successor):
            store.set_hospital_scope(staff, namespace, "TEST-A", "合成院内患者")
        binding = read_visit(reader, "TEST-A")
        visit = store.publish(store.login(doctor_key), {
            "kind": "check-appointment", "label": "合成院内患者", "instruction": "合成医护确认。",
            "provenance": "合成院内预约核对", "contact": "门诊科室", "appointment": appointment,
        }, uuid4().hex, binding, nurse=nurse)["id"]
        route = f"/api/visits/{visit}/summary"
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=reader)
        online, reads_before = False, read_count
        with (
            TestClient(app, base_url=ORIGIN) as original,
            TestClient(app, base_url=ORIGIN) as incoming,
            TestClient(app, base_url=ORIGIN) as terminal,
        ):
            for client, key in ((original, doctor_key), (incoming, successor_key), (terminal, terminal_key)):
                sign_in(client, key)
            preview = original.get(route, params={"start": day, "end": day}).json()
            assert preview["snapshot"]["plan"]["hospital_appointment"] == binding["reference"]
            fields = {"start": day, "end": day, "revision": "1", "request_id": uuid4().hex,
                      "note": "", "basis": preview["basis"]}
            store.set_hospital_scope(doctor, namespace, "TEST-A", "")
            assert original.get(route).status_code == 404
            store.set_hospital_scope(doctor, namespace, "TEST-A", "合成院内患者")
            assert write(original, route, fields).status_code == 409
            fields["basis"] = original.get(route, params={"start": day, "end": day}).json()["basis"]
            saved = write(original, route, fields)
            assert saved.status_code == 201
            printable = route + "/" + saved.json()["id"] + "/print"
            assert incoming.get(printable).status_code == 404
            owner = staffing(terminal, visit)
            assert write(terminal, "/api/terminal/reassign-doctor", {
                "visit": visit, "doctor": successor, "basis": owner["doctor_basis"], "request_id": uuid4().hex,
            }).is_success
            assert original.get(printable).status_code == 404
            assert write(original, route, fields).status_code == 404
            assert "合成原医生" in incoming.get(printable).text
            assert read_count == reads_before


@pytest.mark.parametrize("closed_elsewhere", [False, True], ids=["still-open", "closed-in-another-workspace"])
def test_nurse_can_open_the_exact_current_callback_from_the_summary(followup_summary, browser, closed_elsewhere):
    case = followup_summary
    store, visit, day = (case[name] for name in ("store", "visit", "day"))
    nurse = store.login(case["nurse"])
    cadence = FollowupCadence(store)
    task = cadence.status(nurse, visit)["tasks"][0]
    assert not task["closed_at"]
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 760}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        page.goto(origin + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(case["nurse"])
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_text("院外随访小结", exact=True).click()
        panel = page.locator(".staff-handoff-summary")
        start = panel.get_by_label("起始日期（上海时间）")
        start.fill(day)
        panel.get_by_label("截止日期（含当天）").fill(day)
        panel.get_by_role("button", name="整理小结", exact=True).click()
        expect(panel.get_by_role("status")).to_contain_text("小结已整理")
        if closed_elsewhere:
            cadence.act(nurse, visit, task["id"], "contacted", uuid4().hex, "", task["basis"])
        before = cadence.status(nurse, visit)["tasks"][0]
        writes = []
        page.on("request", lambda request: writes.append(request.url) if request.method == "POST" else None)
        panel.get_by_role("button", name="打开这条回访", exact=True).click(timeout=2_500)
        callback = page.locator("#cadence-work-" + task["id"])
        if closed_elsewhere:
            expect(panel.get_by_role("status")).to_contain_text("这条回访已结束或已经交接")
            expect(callback).not_to_be_focused()
        else:
            expect(callback).to_be_focused()
            expect(callback).to_contain_text("请电话核对近况")
        expect(panel).to_have_js_property("open", True)
        expect(start).to_have_value(day)
        assert not writes
        assert cadence.status(nurse, visit)["tasks"][0]["attempt_count"] == before["attempt_count"]


def test_clinician_can_recheck_sign_and_open_printable_summary_on_a_phone(followup_summary, browser):
    case = followup_summary
    store, visit, day = (case[name] for name in ("store", "visit", "day"))
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 320, "height": 844}, has_touch=True, locale="zh-CN",
    ) as phone:
        page = phone.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(case["doctor"])
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_text("院外随访小结", exact=True).click()
        panel = page.locator(".staff-handoff-summary")
        panel.get_by_label("起始日期（上海时间）").fill(day)
        panel.get_by_label("截止日期（含当天）").fill(day)
        organize = panel.get_by_role("button", name="整理小结", exact=True)
        organize.click()
        expect(panel.get_by_role("status")).to_contain_text("小结已整理")
        expect(panel.get_by_role("region", name="当前未结随访")).to_contain_text("09:30")
        note = panel.get_by_label("医生补充（可选）", exact=True)
        plain = "合成补充：同一次近况的跟进由医生核对。"
        note.fill(plain)
        case["update"]()
        panel.get_by_role("button", name="签署小结", exact=True).click()
        expect(panel.get_by_role("status")).to_contain_text("随访依据有变化")
        expect(panel.get_by_role("link", name="打开已签小结", exact=False)).to_have_count(0)
        organize.click()
        expect(note).to_have_value(plain)
        expect(panel.get_by_role("region", name="当前未结随访")).to_contain_text("10:30")
        panel.get_by_text("患者提交 · 1", exact=True).click()
        expect(panel.get_by_text(CORRECTION, exact=True)).to_be_visible()
        panel.get_by_role("link", name="核对原近况", exact=True).click()
        expect(page.locator("#checkin-" + case["report"])).to_be_focused()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        capture(page, "doctor-rechecks-amended-summary-on-a-phone", full_page=False)

        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            const response = await fetchNow(url, options);
            if (!url.endsWith("/summary") || options?.method !== "POST") return response;
            window.fetch = fetchNow;
            if (response.ok) return new Promise((_resolve, reject) => {
              window.dropSyntheticSummaryReceipt = () => reject(new TypeError("synthetic lost receipt after signing"));
            });
            return response;
          };
        }""")
        with page.expect_response("**/summary") as accepted:
            panel.get_by_role("button", name="签署小结", exact=True).click()
        assert accepted.value.status == 201
        expect(panel.get_by_label("起始日期（上海时间）")).to_be_disabled()
        assert note.get_attribute("readonly") is not None
        page.wait_for_function("!!window.dropSyntheticSummaryReceipt")
        page.evaluate("window.dropSyntheticSummaryReceipt()")
        expect(panel.get_by_role("status")).to_contain_text("签署结果暂未确认")
        expect(note).to_have_value(plain)
        assert note.get_attribute("readonly") is not None
        with page.expect_response("**/summary") as retried:
            panel.get_by_role("button", name="核对本次签署", exact=True).click()
        assert retried.value.request.post_data_json == accepted.value.request.post_data_json
        assert retried.value.status == 201
        with store.tx() as db:
            receipt = db.execute("SELECT id FROM followup_signed_summaries").fetchone()[0]
        archive_link = panel.get_by_role("link", name="打开已签小结", exact=False)
        expect(archive_link).to_have_attribute("href", f"/api/visits/{visit}/summary/{receipt}/print")
        with page.expect_popup() as opened:
            archive_link.click()
        printable = opened.value
        printable.set_viewport_size({"width": 1180, "height": 900})
        expect(printable.get_by_role("heading", name="院外随访小结", exact=True)).to_be_visible()
        expect(printable.get_by_text(plain, exact=True)).to_be_visible()
        signature = printable.locator("section").filter(has=printable.get_by_role("heading", name="签署", exact=True))
        expect(signature.get_by_text("合成负责医生", exact=False)).to_be_visible()
        capture(printable, "signed-handoff-summary-archive-view", full_page=False)
        printable.emulate_media(media="print")
        expect(printable.get_by_text("请在随访小结页面核对权限后打印。", exact=True)).to_be_visible()
        expect(printable.get_by_text(plain, exact=True)).to_be_hidden()
        printable.emulate_media(media="screen")
        printable.evaluate("""() => {
          window.print = () => { document.body.dataset.syntheticPrintInvoked = "true"; };
        }""")
        printable.get_by_role("button", name="打印或另存 PDF", exact=True).click()
        expect(printable.locator("body")).to_have_attribute("data-synthetic-print-invoked", "true")
        printable.emulate_media(media="print")
        expect(printable.get_by_text(plain, exact=True)).to_be_visible()
        expect(printable.get_by_role("button", name="打印或另存 PDF", exact=True)).to_have_count(0)
        printable.evaluate("window.dispatchEvent(new Event('afterprint'))")
        expect(printable.get_by_text(plain, exact=True)).to_be_hidden()
        printable.emulate_media(media="screen")
        page.goto(address + "/preparation#invite=" + case["patient"])
        expect(page.get_by_role("heading", name="院外小结验收患者", exact=True)).to_be_visible()
        expect(printable.get_by_role("heading", name="请从当前随访工作台重新打开小结")).to_be_visible()
        expect(printable.get_by_text(plain, exact=True)).to_have_count(0)
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_signed_summaries").fetchone()[0] == 1
