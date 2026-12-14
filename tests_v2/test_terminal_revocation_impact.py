from contextlib import ExitStack, closing
from uuid import uuid4

from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_callback_case_entry import staff
from test_desk_search import desk as desk  # noqa: PLC0414
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_discharge import ORIGIN, send
from test_staff_work_queue import publish

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

PREVIEW = "/api/terminal/revoke-impact"
REVOKE = "/api/terminal/revoke"


def test_revoke_rechecks_the_affected_case_set_and_allowed_replacements(desk):
    store, roles, sessions, _, cases = desk
    nurse = {"account": roles["nurse"][0]}
    backup = {"account": roles["relief"][0]}
    app = create_pilot_app(store.path, origin=ORIGIN)
    with ExitStack() as stack:
        def login(role):
            client = stack.enter_context(TestClient(app, base_url=ORIGIN))
            assert send(client, "/api/login", {"code": roles[role][1]}).is_success
            return client

        doctor, owner, terminal = map(login, ["doctor", "nurse", "terminal"])
        for role in doctor, owner:
            assert send(role, PREVIEW, nurse).status_code == 403
        assert send(terminal, PREVIEW, {"account": "error"}).status_code == 400
        assert send(terminal, PREVIEW, {"account": roles["terminal"][0]}).status_code == 404
        assessment = send(terminal, PREVIEW, nurse).json()
        assert assessment.keys() == {"assigned", "uncovered", "basis"}
        assert assessment["assigned"] == len(cases) and assessment["uncovered"] == 0
        assert send(terminal, REVOKE, {**nurse, "basis": ""}).status_code == 400
        assert send(terminal, REVOKE, {**backup, "basis": assessment["basis"]}).status_code == 409
        assert send(terminal, REVOKE, backup).is_success
        assert send(terminal, REVOKE, {**nurse, "basis": assessment["basis"]}).status_code == 409
        assert owner.get("/api/visits").status_code == 200
        prior = send(terminal, PREVIEW, nurse).json()
        assert prior["assigned"] == prior["uncovered"] == len(cases)
        publish(store, sessions["doctor"], nurse["account"], "合成新增随访")
        assert send(terminal, REVOKE, {**nurse, "basis": prior["basis"]}).status_code == 409
        assert owner.get("/api/visits").status_code == 200
        current = send(terminal, PREVIEW, nurse).json()
        assert current["uncovered"] == len(cases) + 1
        assert send(terminal, REVOKE, {**nurse, "basis": current["basis"]}).is_success
        assert owner.get("/api/visits").status_code == 401


def test_revoke_impact_covers_elapsed_cutoff_before_worker_records_it(cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    nurse, _ = store.issue_staff("合成责任护士", "nurse")
    relief, _ = store.issue_staff("合成接班护士", "nurse")
    _, terminal_code = store.issue_staff("合成终端", "terminal")
    _, doctor_code = store.issue_staff("合成医生", "doctor")
    doctor = store.login(doctor_code)
    fields["ends"] = fields["starts"]
    plan = {"kind": "check-appointment", "label": "合成末日随访", "instruction": "合成随访安排",
            "provenance": "合成签署", "contact": "010-55550123", "appointment": fields["starts"]}

    def publish_schedule(owner):
        visit = store.publish(doctor, plan, uuid4().hex, nurse=owner)["id"]
        scheduler.sign(doctor, visit, fields)
        return visit

    due = publish_schedule(nurse)
    superseded = publish_schedule(nurse)
    other = publish_schedule(relief)
    store.replace(doctor, superseded, 1, False, plan)
    move(0, 16, 59, tick=False)

    app = create_pilot_app(store.path, origin=ORIGIN)
    account = {"account": nurse}
    client_without_scheduler = TestClient(app, base_url=ORIGIN)
    with closing(client_without_scheduler) as terminal:
        assert send(terminal, "/api/login", {"code": terminal_code}).is_success
        before_cutoff = send(terminal, PREVIEW, account).json()
        assert (before_cutoff["assigned"], before_cutoff["uncovered"]) == (2, 0)
        before_board = {item["id"]: item for item in terminal.get("/api/terminal").json()["visits"]}
        assert before_board[due]["contact_due"] == 0

        move(1, 0, tick=False)
        impact = send(terminal, PREVIEW, account).json()
        assert (impact["assigned"], impact["uncovered"]) == (1, 0)
        assert send(terminal, REVOKE, {**account, "basis": before_cutoff["basis"]}).status_code == 409

        scheduler.tick()
        assert send(terminal, PREVIEW, account).json() == impact
        assert send(terminal, REVOKE, {**account, "basis": impact["basis"]}).is_success
        board = {item["id"]: item for item in terminal.get("/api/terminal").json()["visits"]}
        assert set(board) == {due, other}
        assert board[due]["contact_due"] == 1 and not board[due]["nurse_available"]
        assert board[other]["contact_due"] == 1 and board[other]["nurse_available"]


def test_terminal_rechecks_responsibility_before_and_after_the_confirmation(browser, tmp_path):
    store = PilotStore(tmp_path / "preview.sqlite")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    first, _ = store.issue_staff("合成首班护士", "nurse")
    only, key = store.issue_staff("合成候班护士", "nurse")
    terminal = store.login(terminal_key)
    doctor = store.login(doctor_key)
    nurse = store.login(key)
    visit = publish(store, doctor, first, "合成交班")
    assert visit
    with voice_browser_server(store.path, None) as url, browser.new_context(service_workers="block") as context:
        page = context.new_page()
        staff(page, url, terminal_key)
        stop = page.get_by_role("button", name="停用 合成候班护士", exact=True)
        expect(stop).to_be_visible()
        page.get_by_text("创建医护账号", exact=True).click()
        staff_row = store.terminal_status(terminal)["visits"][0]
        store.terminal_reassign(terminal, visit, "nurse", only, staff_row["nurse_basis"], uuid4().hex)
        store.terminal_revoke(terminal, first)
        prompts = []

        def late_change(dialog):
            prompts.append(dialog.message)
            publish(store, doctor, only, "确认框打开后的另一份合成随访")
            dialog.accept()

        page.once("dialog", late_change)
        with page.expect_response("**" + REVOKE) as attempt:
            stop.click()
        assert "1 份随访" in prompts[0] and "1 份暂无可接手" in prompts[0]
        assert attempt.value.status == 409
        expect(page.get_by_role("alert")).to_contain_text("重新核对")
        active = store.overview(nurse)["visits"]
        assert isinstance(active, list) and len(active) == 2
        page.route("**" + PREVIEW, lambda route: route.abort(), times=1)
        page.once("dialog", lambda dialog: (prompts.append(dialog.message), dialog.dismiss()))
        stop.click()
        expect(stop).to_be_enabled()
        assert "无法核对" in prompts[-1]
        assert store.overview(nurse)["visits"] == active
        page.once("dialog", lambda dialog: (prompts.append(dialog.message), dialog.accept()))
        with page.expect_response("**" + REVOKE) as accepted:
            stop.click()
        assert accepted.value.status == 200 and "2 份暂无可接手" in prompts[-1]
        expect(page.get_by_text("护士需交接", exact=True)).to_have_count(2)


def test_unavailable_preview_requires_explicit_emergency_action(browser, tmp_path):
    store = PilotStore(tmp_path / "emergency.sqlite")
    _, key = store.issue_staff("合成终端", "terminal")
    _, doctor = store.issue_staff("合成值班医生", "doctor")
    with voice_browser_server(store.path, None) as url, browser.new_context(service_workers="block") as context:
        page = context.new_page()
        staff(page, url, key)
        page.route("**" + PREVIEW, lambda route: route.abort())
        stop = page.get_by_role("button", name="停用 合成值班医生", exact=True)
        prompts = []
        page.on("dialog", lambda dialog: prompts.append(dialog.type))
        page.once("dialog", lambda dialog: dialog.accept())
        stop.click()
        expect(stop).to_be_enabled()
        assert prompts == ["prompt"]
        assert store.overview(store.login(doctor))["visits"] == []
        page.once("dialog", lambda dialog: dialog.accept("紧急停用"))
        with page.expect_response("**" + REVOKE) as accepted:
            stop.click()
        assert accepted.value.status == 200
        expect(stop).to_have_count(0)
