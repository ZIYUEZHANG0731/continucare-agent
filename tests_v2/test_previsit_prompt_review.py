"""The hospital reviews the bundled paper prompt; the patient sees only the current next step."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import interrupt_report, voice_browser_server

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_previsit_review import PaperPromptReview
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.previsit_rehearsal import ORIGIN, _command
from continucare_v2.previsit_skill import PAPER_PROMPTS, RELEASED_SKILL
from continucare_v2.store import WorkflowError

URL = "/api/terminal/previsit-skill"


def client(path, **options):
    return TestClient(create_pilot_app(path, origin=ORIGIN, **options), base_url=ORIGIN, headers={"Origin": ORIGIN})


def login(session, key):
    session.post("/api/login", json={"code": key}).raise_for_status()


def command(state, operation):
    return {"operation": operation, "basis": state["basis"], "attempt": uuid4().hex}


def test_review_controls_real_patient_prompt_across_workers_and_restart(tmp_path):
    path = tmp_path / "pilot.sqlite"
    store = PilotStore(path)
    _, terminal = store.issue_staff("合成终端", "terminal")
    _, doctor = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse = store.issue_staff("合成护士", "nurse")
    day = (local_day() + timedelta(days=1)).isoformat()
    visit = store.publish(store.login(doctor), {"kind": "check-appointment", "label": "合成患者", "contact": "合成科室",
                          "appointment": day, "instruction": "核对预约", "provenance": "合成"}, uuid4().hex, nurse=nurse_id)["id"]
    path_to_visit = "/api/visits/" + visit
    route = path_to_visit + "/previsit"
    with client(path) as desk, client(path) as patient:
        assert desk.get(URL).status_code == 401
        login(desk, doctor)
        assert desk.get(URL).status_code == 403
        assignment = desk.get(path_to_visit).json()["reply_draft_scope"]
        _command(desk, route, "start", desk.get(route).json(), {"assignment": assignment, "confirmed": "1"}).raise_for_status()
        invitation = store.release_invitation(store.login(nurse), visit, 1, uuid4().hex)
        patient.post("/api/invite", json={"code": invitation}).raise_for_status()
        assert patient.get(URL).status_code == 403
        with client(path) as nurse_session:
            login(nurse_session, nurse)
            assert nurse_session.get(URL).status_code == 403
        values = {"reason": "核对复诊", "changes": "与之前相同", "daily": "如常", "paper_text": "合成纸面摘录"}
        _command(patient, route, "save", patient.get(route).json(), values).raise_for_status()
        baseline = patient.get(route).json()
        assert baseline["agent"]["next_action"] == "paper_title" and "evaluation" not in baseline["agent"]
        login(desk, terminal)
        review = desk.get(URL).json()
        assert review["state"] == "deployed" and not review["history"]
        assert review["evaluation"] == {"discovery_cases": 5, "premature_confirmations": 3,
                                        "total": 7, "baseline_passed": 3, "candidate_passed": 7}
        pause = command(review, "pause")
        assert patient.post(URL, json=pause).status_code == 403
        assert desk.post(URL, json={**pause, "rule": "other"}).status_code == 400
        assert desk.post(URL, json=pause).json() == {"revision": 1}
        after = patient.get(route).json()
        assert after["agent"]["next_action"] == "confirm_submission" and "paper_prompts" not in after["agent"]
        assert (after["intake"], after["round"], after["version"]) == (baseline["intake"], baseline["round"], baseline["version"])
        assert _command(patient, route, "submit", after, values).status_code == 400
        with client(path) as restarted:
            login(restarted, terminal)
            paused = restarted.get(URL).json()
            assert paused["state"] == "paused" and paused["history"][0]["author"] == "合成终端"
            assert "合成纸面摘录" not in json.dumps(paused, ensure_ascii=False)
            assert restarted.post(URL, json=command(paused, "resume")).json() == {"revision": 2}
            assert restarted.post(URL, json=pause).json() == {"revision": 1}
        assert patient.get(route).json()["agent"]["next_action"] == "paper_title"
        with store.tx(write=True) as db, pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM orthopedic_prompt_decisions")


def test_two_simultaneous_decisions_backup_and_deployment_context(tmp_path):
    path = tmp_path / "live.sqlite"
    store = PilotStore(path)
    first_id, first = store.issue_staff("合成一号终端", "terminal")
    other_id, other = store.issue_staff("合成二号终端", "terminal")
    with client(path) as a, client(path) as b:
        login(a, first)
        login(b, other)
        original = a.get(URL).json()
        contenders = [(desk, command(original, "pause")) for desk in (a, b)]
        ready = Barrier(2)

        def write(item):
            desk, payload = item
            ready.wait(timeout=5)
            return desk.post(URL, json=payload).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(write, contenders))
        assert sorted(statuses) == [200, 409]
        winner = statuses.index(200)
        accepted = contenders[winner][1]
        assert contenders[1 - winner][0].post(URL, json=accepted).status_code == 409
        assert contenders[winner][0].post(URL, json=accepted).json() == {"revision": 1}
        assert a.post(URL, json=command(a.get(URL).json(), "resume")).is_success
        source = a.get(URL).json()
        backup = tmp_path / "copy.sqlite"
        store.backup(backup)
        recovered = PilotStore(backup)
        # Restore the same operator identity so snapshot isolation alone rejects their original receipt.
        new_terminal = recovered.rotate_coordinator(first_id if winner == 0 else other_id)
        with client(backup) as restored:
            login(restored, new_terminal)
            pending = restored.get(URL).json()
            assert pending["history"] == source["history"] and pending["state"] == "needs_review"
            assert pending["basis"] != source["basis"]
            assert restored.post(URL, json=command(source, "resume")).status_code == 409
            assert restored.post(URL, json=accepted).status_code == 409
            assert restored.post(URL, json=command(pending, "resume")).json() == {"revision": 3}
        assert a.get(URL).json() == source
        for fields in ((), tuple(PAPER_PROMPTS)):
            with client(path, previsit_skill=fields) as override:
                login(override, first)
                assert not override.get("/api/visits").json()["previsit_skill_review"]
                assert override.get(URL).status_code == 404
                assert override.post(URL, json=accepted).status_code == 404
        # A worker running a different bundle cannot replay the original decision.
        different = json.loads(RELEASED_SKILL.read_bytes())
        different["comparison_digest"] = "f" * 64
        review = PaperPromptReview(store, different)
        session = store.login(first if winner == 0 else other)
        assert review.read(session)["state"] == "needs_review"
        with pytest.raises(WorkflowError) as refused:
            review.change(session, accepted["operation"], accepted["basis"], accepted["attempt"])
        assert refused.value.status == 409


def test_hospital_panel_handles_a_stale_tab_and_a_lost_receipt(tmp_path, browser):
    store = PilotStore(tmp_path / "desk.sqlite")
    _, key = store.issue_staff("合成值班终端", "terminal")
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        first = context.new_page()
        first.goto(origin + "/preparation")
        first.get_by_label("访问码", exact=True).fill(key)
        first.get_by_role("button", name="进入工作区", exact=True).click()
        second = context.new_page()
        second.goto(origin + "/preparation")
        panels = [tab.locator("#terminal-previsit-skill") for tab in (first, second)]
        for panel in panels:
            panel.locator("summary").first.click()
            expect(panel.get_by_text("随当前版本启用", exact=False)).to_be_visible()
        panels[0].get_by_role("button", name="停用补问提示").click()
        expect(panels[0].get_by_text("医院终端已停用", exact=False)).to_be_visible()
        panels[1].get_by_role("button", name="停用补问提示").click()
        expect(panels[1].get_by_text("诊前提示版本已变化", exact=False)).to_be_visible()
        expect(panels[1].get_by_role("button", name="启用补问提示")).to_be_enabled()

        interrupt_report(second, URL, lose_receipt=True)
        panels[1].get_by_role("button", name="启用补问提示").click()
        retry = panels[1].get_by_role("button", name="核对上次操作")
        expect(retry).to_be_visible()
        retry.click()
        expect(panels[1].get_by_text("医院终端已启用", exact=False)).to_be_visible()
        panels[1].get_by_text("最近操作（最多十条）", exact=True).click()
        expect(panels[1].locator("ul li")).to_have_count(2)
