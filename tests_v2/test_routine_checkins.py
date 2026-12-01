from contextlib import ExitStack
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import live_url
from test_followup_cadence import amend, respond
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.pilot_summary import HandoffSummaries


@pytest.mark.parametrize("signed_policy", [False, True], ids=["manual-control", "signed-routine"])
def test_same_synthetic_cohort_keeps_all_real_work_and_the_original_records(cadence, signed_policy):
    schedule, move, scheduler = cadence
    store = scheduler.store
    first = move(0, 8, tick=False).date()
    _, doctor_code = store.issue_staff("合成随访医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成随访护士", "nurse")
    _, terminal_code = store.issue_staff("合成医院终端", "terminal")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    cohort = {
        "same": ("same", ""), "better": ("better", ""), "note": ("same", "合成说明"),
        "worse": ("worse", ""), "unsure": ("unsure", ""), "help": ("same", ""),
        "late": ("same", ""), "separate": ("same", "另报近况"),
        "ordinary": ("same", "这一条普通提交已匹配签到"), "corrected": ("same", ""),
    }
    cases = {}
    app = create_pilot_app(store.path, origin=ORIGIN, enable_routine_checkins=True)
    with ExitStack() as resources:
        def enter(code, route="login"):
            client = resources.enter_context(TestClient(app, base_url=ORIGIN))
            assert send(client, "/api/" + route, {"code": code}).is_success
            return client

        physician = enter(doctor_code)
        nursing = enter(nurse_code)
        operations = enter(terminal_code)
        for kind in cohort:
            visit = store.publish(doctor, {
                "kind": "check-appointment", "label": "合成例行比较 " + kind, "instruction": "合成随访计划",
                "provenance": "合成签发", "appointment": (first + timedelta(days=5)).isoformat(),
                "contact": "专线 010-55550123",
            }, uuid4().hex, nurse=nurse_id)["id"]
            path = "/api/visits/" + visit
            settings = {**schedule, **({"routine": "1"} if signed_policy else {})}
            assert send(nursing, path + "/cadence", settings).status_code == 403
            assert send(physician, path + "/cadence", settings).is_success
            invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
            patient = enter(invitation, "invite")
            assert patient.get(path).is_success
            cases[kind] = visit, path, patient

        move(0, 10)
        reports = {}
        for kind, (trend, body) in cohort.items():
            visit, path, patient = cases[kind]
            if kind == "help":
                session = patient.cookies["continucare_pilot"]
                store.advance(session, visit, 1, 0, uuid4().hex, "ask", "请随访护士核对合成问题。")
            if kind == "late":
                continue
            if kind in {"separate", "ordinary"}:
                result = send(patient, path + "/checkins", {
                    "revision": "1", "trend": trend, "body": body, "request_id": uuid4().hex,
                    **({"separate": "1"} if kind == "separate" else {}),
                })
            else:
                state = patient.get(path + "/cadence").json()
                request = uuid4().hex
                result = respond(patient, path, state, trend, body, request)
                if kind == "same":
                    replay = respond(patient, path, state, trend, body, request)
                    assert replay.status_code == 201 and replay.json() == result.json()
            assert result.status_code == 201, result.text
            reports[kind] = result.json()["id"]

        _, path, corrected = cases["corrected"]
        assert amend(corrected, path, reports["corrected"], "same", "合成更正，仍需护士核对。").is_success
        move(0, 17)
        _, path, patient = cases["late"]
        late = respond(patient, path, patient.get(path + "/cadence").json(), "same")
        assert late.status_code == 201, late.text
        reports["late"] = late.json()["id"]

        nursing_rows = {item["id"]: item for item in nursing.get("/api/visits").json()["visits"]}
        terminal_rows = {item["id"]: item for item in operations.get("/api/terminal").json()["visits"]}
        expected_routine = {"same", "better"} if signed_policy else set()
        for kind, (visit, path, patient) in cases.items():
            expected_manual = kind not in expected_routine
            assert nursing_rows[visit]["unread_checkins"] == terminal_rows[visit]["unread_checkins"] == expected_manual
            assert nursing_rows[visit]["routine_checkins"] == (not expected_manual)
            assert len(nursing_rows[visit].get("unread_checkin_versions", [])) == expected_manual
            for role in (patient, nursing, physician):
                entries = role.get(path + "/checkins").json()["entries"]
                assert len(entries) == 1 and entries[0]["id"] == reports[kind]
                assert entries[0]["routine"] == (not expected_manual)
                assert entries[0]["reviewed_at"] is None
            summary = HandoffSummaries(store).preview(doctor, visit, first.isoformat(), first.isoformat())["snapshot"]
            assert len(summary["reports"]) == 1 and len(summary["open_reports"]) == expected_manual
            assert bool(summary["reports"][0].get("routine_unreviewed")) == (not expected_manual)
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins").fetchone()[0] == len(cohort)
            assert db.execute("SELECT count(*) FROM followup_checkin_reviews").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM followup_routine_checkins").fetchone()[0] == (3 if signed_policy else 0)
        assert sum(row["unread_checkins"] for row in terminal_rows.values()) == len(cohort) - len(expected_routine)


def test_deployment_permission_is_required_for_signing_and_subsequent_reports(cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    first = move(0, 8, tick=False).date()
    _, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成部署开关", "instruction": "合成计划", "provenance": "合成签发",
        "appointment": (first + timedelta(days=4)).isoformat(), "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    path = "/api/visits/" + visit
    settings = {**fields, "routine": "1"}
    default_app = create_pilot_app(store.path, origin=ORIGIN)
    enabled_app = create_pilot_app(store.path, origin=ORIGIN, enable_routine_checkins=True)
    with TestClient(default_app, base_url=ORIGIN) as ordinary, TestClient(enabled_app, base_url=ORIGIN) as authorized:
        for client in (ordinary, authorized):
            assert send(client, "/api/login", {"code": doctor_code}).is_success
        assert not ordinary.get("/api/visits").json()["routine_checkins"]
        assert authorized.get("/api/visits").json()["routine_checkins"]
        assert send(ordinary, path + "/cadence", settings).status_code == 409
        assert send(authorized, path + "/cadence", settings).is_success

    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    move(0, 10)
    active = scheduler.status(patient, visit)
    original = (active["schedule"]["id"], active["today"]["day"])
    candidate = PilotStore(store.path, enable_routine_checkins=True)
    first_report = candidate.record_checkin(patient, visit, 1, "same", "", uuid4().hex, original)
    move(1, 10)
    active = scheduler.status(patient, visit)
    later = (active["schedule"]["id"], active["today"]["day"])
    second_report = store.record_checkin(patient, visit, 1, "same", "", uuid4().hex, later)
    statuses = {item["id"]: item["routine"] for item in store.checkins(nurse, visit)["entries"]}
    assert statuses == {first_report: 1, second_report: 0}


def test_browser_nurse_opens_manual_work_and_can_still_read_the_routine_record(browser, cadence):
    fields, move, scheduler = cadence
    store = PilotStore(scheduler.store.path, enable_routine_checkins=True)
    first = move(0, 8, tick=False).date()
    _, doctor_code = store.issue_staff("合成签署医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成患者负责护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成队列分流演练", "instruction": "合成随访安排",
        "provenance": "合成签发", "appointment": (first + timedelta(days=4)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    type(scheduler)(store).sign(doctor, visit, {**fields, "routine": "1"}, now=move(0, 8, tick=False))
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    move(0, 10)
    schedule = scheduler.status(patient, visit)["schedule"]["id"]
    manual = store.record_checkin(patient, visit, 1, "same", "有合成附言", uuid4().hex, separate=True)
    move(0, 10, 1)
    routine = store.record_checkin(patient, visit, 1, "better", "", uuid4().hex, (schedule, first.isoformat()))

    with live_url(store.path, "--pilot", "--pilot-routine-checkins") as origin:
        for code, role in ((doctor_code, "doctor"), (nurse_code, "nurse")):
            with browser.new_context(viewport={"width": 390, "height": 780}) as device:
                page = device.new_page()
                page.goto(origin + "/preparation")
                page.get_by_label("访问码", exact=True).fill(code)
                page.get_by_role("button", name="进入工作区", exact=True).click()
                case = page.get_by_role("button", name="合成队列分流演练", exact=False)
                if role == "nurse":
                    expect(case).to_contain_text("1 条待核对")
                    expect(case).to_contain_text("1 条近期例行签到")
                case.click()
                manual_row, routine_row = (page.locator("#checkin-" + key) for key in (manual, routine))
                expect(manual_row).to_contain_text("有合成附言")
                expect(routine_row).to_contain_text("例行签到已记录 · 尚未人工核对")
                if role == "nurse":
                    expect(manual_row).to_be_focused()
                    expect(manual_row.get_by_role("button", name="核对并打开下一条", exact=True)).to_have_count(0)
                else:
                    page.get_by_text("调整签到安排", exact=True).click()
                    expect(page.get_by_label("按时且无附言的稳定签到")).to_have_value("1")
