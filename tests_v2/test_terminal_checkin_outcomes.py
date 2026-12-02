from datetime import timedelta
from uuid import uuid4

from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import stamp
from continucare_v2.pilot_shift import read_shift_window


def setup_cases(cadence, labels):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成签署医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成值班护士", "nurse")
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visits = {}
    for label in labels:
        created = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成姓名 " + label, "instruction": "合成签署说明。",
            "provenance": "合成计划", "contact": "010-55550123", "appointment": (day + timedelta(days=5)).isoformat(),
        }, uuid4().hex, nurse=nurse_id)
        visit = created["id"]
        scheduler.sign(doctor, visit, fields)
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        store.detail(patient, visit)
        schedule = scheduler.status(patient, visit)["schedule"]["id"]
        visits[label] = (visit, patient, schedule)
    return day.isoformat(), visits, doctor, nurse, terminal_key


def test_cutoff_outcomes_use_original_timing_and_later_linked_report_without_double_counting(cadence, monkeypatch):
    fields, move, scheduler = cadence
    store = scheduler.store
    day, visits, doctor, nurse, terminal_key = setup_cases(cadence, ("early", "late", "skipped", "untaken", "exact", "paused"))
    observed = move(0, 8)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(observed))
    task_id, patient, scheduled = visits["paused"]
    scheduler.patient_pause(patient, task_id, int(scheduled), day, uuid4().hex)
    move(0, 11)
    task_id, patient, scheduled = visits["skipped"]
    scheduler.skip(patient, task_id, int(scheduled), day)
    move(0, 16, 59)
    for label in ("early", "untaken"):
        case, patient, _ = visits[label]
        store.record_checkin(patient, case, 1, "same", "现已填写的合成情况。", uuid4().hex, separate=label == "untaken")
    observed = move(0, 16, 59, tick=False)
    observer = store.login(terminal_key)
    pre = read_shift_window(store, observer, day + "T16:00", day + "T20:00")
    assert pre["checkins"]["total"] == 0
    observed = move(0, 17, tick=False)
    pending = read_shift_window(store, observer, day + "T16:00", day + "T20:00")
    assert pending["checkins"] == {"total": 5, "on_time": 1, "late": 0, "skipped": 1, "unreported": 3}
    scheduler.tick()
    case, patient, _ = visits["exact"]
    store.record_checkin(patient, case, 1, "same", "截止时收到的合成情况。", uuid4().hex)
    case, patient, scheduled = visits["late"]
    opened = scheduler.status(nurse, case)["tasks"][0]
    scheduler.act(nurse, case, opened["id"], "contacted", uuid4().hex, "", opened["basis"])
    scheduler.sign(doctor, case, {**fields, "schedule": str(scheduled), "cutoff": "18:00"})
    move(0, 17, 30)
    store.record_checkin(patient, case, 1, "same", "改过时间后收到的合成情况。", uuid4().hex)
    observed = move(0, 18, 5)

    def totals(start, end):
        return terminal.get("/api/terminal/shift-window", params={"start": day + start, "end": day + end})

    app = create_pilot_app(store.path, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as terminal:
        assert send(terminal, "/api/login", {"code": terminal_key}).is_success
        with store.tx() as db:
            calls = db.execute("SELECT count(*) FROM access_events").fetchone()[0]
        first = totals("T16:00", "T18:00")
        assert first.is_success
        assert first.json()["checkins"] == {"total": 5, "on_time": 1, "late": 2, "skipped": 1, "unreported": 1}
        assert totals("T18:00", "T20:00").json()["checkins"] == {"total": 0, "on_time": 0, "late": 0, "skipped": 0, "unreported": 0}
        assert "合成情况" not in first.text and "合成姓名" not in first.text
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM access_events").fetchone()[0] == calls


def test_terminal_shows_elapsed_signoffs_and_open_cases_in_the_same_window(browser, cadence, monkeypatch):
    _, move, scheduler = cadence
    store = scheduler.store
    day, visits, _, nurse, terminal_key = setup_cases(cadence, ("on-time", "pending"))
    current = move(0, 10)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(current))
    visit, patient, _ = visits["on-time"]
    store.record_checkin(patient, visit, 1, "same", "这段合成说明仅供医护查看。", uuid4().hex)
    current = move(0, 17, 15)
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
    ):
        desk = device.new_page()
        desk.goto(origin + "/preparation")
        desk.get_by_label("访问码", exact=True).fill(terminal_key)
        desk.get_by_role("button", name="进入工作区", exact=True).click()
        desk.get_by_text("按时间看签到与回拨", exact=True).click()
        desk.get_by_label("开始时间", exact=True).fill(day + "T16:00")
        desk.get_by_label("结束时间", exact=True).fill(day + "T18:00")
        desk.get_by_role("button", name="查看交班事项", exact=True).click()
        output = desk.get_by_role("region", name="交班时段事项", exact=True)
        expect(output.get_by_role("heading", name="已到截止的签到 · 2 次")).to_be_visible(timeout=2_500)
        expect(output).to_contain_text("截止前已报 1")
        expect(output).to_contain_text("截止后仍未报 1")
        expect(output).to_contain_text("缺报已转入回访")
        expect(output).not_to_contain_text("这段合成说明")
        assert desk.evaluate("document.documentElement.scrollWidth === innerWidth")

        pending_visit = visits["pending"][0]
        pending = scheduler.status(nurse, pending_visit)["tasks"][0]
        scheduler.act(nurse, pending_visit, pending["id"], "no_answer", uuid4().hex, "", pending["basis"])
        pending = scheduler.status(nurse, pending_visit)["tasks"][0]
        scheduler.plan_callback(nurse, pending_visit, pending["id"], day + "T18:00", uuid4().hex, pending["basis"])
        current = move(0, 18, 5)
        desk.get_by_label("开始时间", exact=True).fill(day + "T19:00")
        desk.get_by_label("结束时间", exact=True).fill(day + "T20:00")
        desk.get_by_role("button", name="查看交班事项", exact=True).click()
        expect(output.get_by_text("原约回拨", exact=False)).to_have_count(1)
        expect(output).to_contain_text("18:00 原约回拨 · 已到时，尚无本次结果")
        expect(output).to_contain_text("当前负责护士 合成值班护士")
