import json
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_ortho_previsit import planned_previsit as planned_previsit  # noqa: PLC0414
from test_ortho_previsit import start_previsit
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app


class Script:
    def __init__(self):
        self.calls = []
        self.choices = []

    def complete_json(self, prompt, observations, *, timeout):
        self.calls.append(observations)
        choice = self.choices.pop(0)
        if choice == "offline":
            raise OSError
        if isinstance(choice, str):
            message: dict[str, object] = {"tool": choice}
            return message
        return choice


@pytest.fixture
def timeline(planned_previsit):
    store, doctor, route, invite = planned_previsit
    model = Script()
    with TestClient(create_pilot_app(store.path, origin=ORIGIN, timeline_planner=model), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        yield patient, doctor, route.removesuffix("/previsit"), model


def report(patient, path, body="合成记录已散步"):
    result = send(patient, path + "/checkins", {
        "revision": "1", "trend": "same", "body": body, "request_id": uuid4().hex,
    })
    return result.raise_for_status().json()["id"]


def ask(patient, path, goal="followup"):
    return send(patient, path + "/timeline/ask", {"revision": "1", "goal": goal})


def test_timeline_model_changes_tools_and_gets_no_record_text(timeline):
    patient, doctor, path, model = timeline
    start_previsit(doctor, path + "/previsit")
    original = report(patient, path, "合成原话标志")
    send(patient, path + "/checkins/amend", {
        "checkin": original, "previous": "", "trend": "same", "body": "合成更正标志", "request_id": uuid4().hex,
    }).raise_for_status()
    model.choices = ["reports", "agenda", "replies", "finish"]
    result = ask(patient, path).raise_for_status().json()
    assert result["mode"] == "model"
    assert [r["tool"] for r in result["steps"]] == ["reports", "agenda", "replies"]
    assert "合成更正标志" in str(result) and "合成原话标志" not in str(result)
    assert "预问诊" in str(result)
    assert model.calls[1]["results"][0]["tool"] == "reports"
    assert model.calls[1]["results"][0]["state"] == "corrected"
    assert "previous" not in model.calls[0]["available"]
    raw = json.dumps(model.calls, ensure_ascii=False)
    assert all(s not in raw for s in ("合成", "标志", original, path.split("/")[-1], "预问诊", "snapshot"))
    model.choices = ["agenda", "previous", "finish"]
    visit = ask(patient, path, "visit").raise_for_status().json()
    assert visit["mode"] == "model"
    assert [r["tool"] for r in visit["steps"]] == ["agenda", "previous"]
    assert "合成更正标志" not in str(visit)


@pytest.mark.parametrize("invalid", ["previous", "finish", "offline", {"tool": "reports", "argument": "submit"}, []])
def test_bad_or_unavailable_planner_falls_back_to_read_only_tools(timeline, invalid):
    patient, _, path, model = timeline
    report(patient, path)
    model.choices = [invalid]
    answer = ask(patient, path).raise_for_status().json()
    assert answer["mode"] == "fallback"
    assert [r["tool"] for r in answer["steps"]] == ["reports", "replies"]
    assert "合成记录已散步" in str(answer)
    assert len(model.calls) == 1


def test_timeline_bookmark_compare_and_set_and_role_boundary(timeline):
    patient, doctor, path, model = timeline
    route = path + "/timeline"
    get = route + "?revision=1"
    first = patient.get(get).raise_for_status().json()
    assert first["bookmark"] == ""
    body = {"revision": "1", "previous": "", "snapshot": first["snapshot"]}
    for _ in range(2):
        assert send(patient, route + "/bookmark", body).json()["bookmark"] == first["snapshot"]
    assert patient.get(get).json()["bookmark"] == first["snapshot"]
    assert doctor.get(get).status_code == 403
    assert send(doctor, route + "/bookmark", body).status_code == 403
    assert ask(doctor, path).status_code == 403
    assert ask(patient, path, "submit").status_code == 400
    assert not model.calls
    report(patient, path)
    second = patient.get(get).json()
    assert second["snapshot"] != first["snapshot"] == second["bookmark"]
    assert send(patient, route + "/bookmark", body).status_code == 409
    current = {**body, "snapshot": second["snapshot"]}
    assert send(patient, route + "/bookmark", current).status_code == 409
    assert send(patient, route + "/bookmark", {**current, "previous": "bad"}).status_code == 400
    send(patient, route + "/bookmark", {**current, "previous": second["bookmark"]}).raise_for_status()
    assert patient.get(get).json()["bookmark"] == second["snapshot"]


def test_timeline_panel_bookmark_and_local_plan_on_mobile(browser, planned_previsit):
    store, _, _, invite = planned_previsit
    with voice_browser_server(store.path, None) as origin, browser.new_context(viewport={"width": 320, "height": 780}) as ctx:
        page = ctx.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        panel = page.locator("#patient-timeline")
        panel.locator("summary").click()
        expect(panel.locator("ol.timeline-events > li").first).to_be_visible()
        panel.get_by_role("button", name="记住看到这里").click()
        expect(panel).to_contain_text("已记住当前进度")
        page.reload()
        panel.locator("summary").click()
        expect(panel).to_contain_text("已记住当前进度")
        panel.get_by_role("button", name="核对近况和回复").click()
        expect(panel).to_contain_text("最近的近况")
        expect(panel).to_contain_text("医护回复")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_lost_consent_during_model_selection_drops_entire_brief(timeline, monkeypatch):
    patient, _, path, model = timeline
    previous = {"text": "合成曾同意的事项", "author": "合成医生", "appointment": "2026-12-12",
                "at": "2026-12-12T06:00:00+00:00", "specialty_label": "骨科"}
    monkeypatch.setattr("continucare_v2.previsit.Previsit.recall",
                        lambda *_: previous if len(model.calls) < 2 else None)
    model.choices = ["previous", "agenda", "finish"]
    result = ask(patient, path, "visit")
    assert result.status_code == 409
    assert previous["text"] not in result.text and previous["text"] not in str(model.calls)


def test_model_replans_from_the_result_of_the_first_real_read(timeline, monkeypatch):
    patient, _, path, model = timeline

    def pick(prompt, observations, *, timeout):
        if observations["required"]:
            return {"tool": observations["required"][0]}
        findings = {r["tool"]: r["state"] for r in observations["results"]}
        return {"tool": "agenda" if findings["reports"] == "empty" else "finish"}

    monkeypatch.setattr(model, "complete_json", pick)
    before = ask(patient, path).raise_for_status().json()
    report(patient, path)
    after = ask(patient, path).raise_for_status().json()
    assert before["mode"] == after["mode"] == "model"
    assert [step["tool"] for step in before["steps"]] == ["reports", "replies", "agenda"]
    assert [step["tool"] for step in after["steps"]] == ["reports", "replies"]


def test_unavailable_bookmark_backend_keeps_read_only_actions(planned_previsit, monkeypatch):
    store, _, route, invite = planned_previsit
    from continucare_v2.store import WorkflowError

    def unavailable(*_):
        raise WorkflowError(503, "合成服务离线")

    monkeypatch.setattr("continucare_v2.timeline_progress.TimelineProgress._post", unavailable)
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_progress_url="http://127.0.0.1:1234/timeline-progress")
    with TestClient(app, base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        path = route.removesuffix("/previsit")
        data = patient.get(path + "/timeline?revision=1").raise_for_status().json()
        assert data["bookmark"] is None and data["events"]
        assert ask(patient, path).json()["mode"] == "local"
        failed = send(patient, path + "/timeline/bookmark", {
            "revision": "1", "snapshot": data["snapshot"], "previous": "",
        })
        assert failed.status_code == 503
    with store.tx() as db:
        assert not db.execute("SELECT 1 FROM timeline_progress").fetchone()


def test_timeline_compatible_model_repeated_tool_falls_back_without_text(planned_previsit):
    from test_handoff_review import stub_api

    from continucare_v2.alignment import CompatibleFocus

    store, _, route, invite = planned_previsit
    calls = []

    def model(method, url, payload, headers):
        calls.append((method, url, payload))
        return 200, {"choices": [{"message": {"content": '{"tool":"replies"}'}, "finish_reason": "stop"}]}

    with stub_api(model) as url, TestClient(create_pilot_app(
        store.path, origin=ORIGIN, timeline_planner=CompatibleFocus(url, "synthetic"),
    ), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        path = route.removesuffix("/previsit")
        record = report(patient, path, "合成模型不可见标记")
        reply = ask(patient, path).raise_for_status().json()
        assert reply["mode"] == "fallback"
        assert [step["tool"] for step in reply["steps"]] == ["replies", "reports"]
        assert "合成模型不可见标记" in str(reply)
    assert len(calls) == 2
    assert all(method == "POST" and url.endswith("/chat/completions") for method, url, _ in calls)
    assert all(value not in str(calls) for value in ["合成模型不可见标记", record, path.split("/")[-1]])
    second = json.loads(calls[1][2]["messages"][1]["content"])
    assert second["results"] == [{"tool": "replies", "state": "empty"}]
    assert "replies" not in second["available"]


def test_legacy_coordinator_timeline_has_no_clinical_recall_and_keeps_attribution(tmp_path):
    from test_patient_plan_history import plan
    from test_patient_question_history import ask as question

    from continucare_v2.pilot_store import PilotStore

    store = PilotStore(tmp_path / "local.sqlite")
    _, code = store.coordinator("合成协调员")
    owner = store.login(code)
    arrangement = plan(4)
    saved = store.publish(owner, arrangement, uuid4().hex)
    visit, access = saved["id"], saved["access_code"]
    assert visit and access
    path = "/api/visits/" + visit
    question(store, store.login(access), visit, "合成时间核对。")
    task = store.detail(owner, visit)["task"]
    assert isinstance(task, dict) and isinstance(task["version"], int)
    store.advance(owner, visit, 1, task["version"], uuid4().hex, "answer", "合成协调员确认。")
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": access}).raise_for_status()
        brief = ask(patient, path, "visit").raise_for_status().json()
        assert [step["tool"] for step in brief["steps"]] == ["agenda"]
        assert arrangement["appointment"] in str(brief)
        assert "医护签发" not in str(brief)
        events = patient.get(path + "/timeline?revision=1").json()["events"]
        reply = next(event for event in events if event["kind"] == "question_reply")
        assert reply["source"] == "协调员 · 合成协调员" and reply["text"] == "合成协调员确认。"
        assert reply in ask(patient, path).json()["steps"][1]["items"]


def test_open_timeline_is_cleared_when_staff_replaces_plan(browser, tmp_path):
    from test_patient_plan_history import plan
    from test_patient_question_history import publish

    from continucare_v2.pilot_store import PilotStore

    store = PilotStore(tmp_path / "changed.sqlite")
    visit, invite, doctor, *_ = publish(store)
    assert visit and invite
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        page = context.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        timeline = page.locator("#patient-timeline")
        timeline.locator("summary").click()
        expect(timeline).to_contain_text("合成准备事项。")
        timeline.get_by_role("button", name="刷新记录").focus()
        store.replace(doctor, visit, 1, False, plan(6, instruction="合成新的准备事项。"))
        expect(page.locator("#checkin-reception-status")).to_contain_text("随访安排有更新", timeout=13000)
        expect(timeline).to_be_hidden(timeout=2000)
        expect(timeline).not_to_contain_text("合成准备事项。")
        quick = page.get_by_role("button", name="一键整理复诊要点")
        expect(quick).to_be_hidden(timeout=1000)
        page.locator("#reload-followup-plan").click()
        expect(quick).to_be_visible()
        timeline.locator("summary").click()
        expect(timeline).to_contain_text("合成新的准备事项。")
        expect(timeline).not_to_contain_text("合成准备事项。")


def test_timeline_rechecks_authority_after_external_bookmark_read(tmp_path, monkeypatch):
    from test_patient_plan_history import plan
    from test_patient_question_history import publish

    from continucare_v2.pilot_store import PilotStore

    store = PilotStore(tmp_path / "stale.sqlite")
    visit, invite, doctor, *_ = publish(store)
    assert visit and invite

    def revised_while_waiting(self, scope):
        store.replace(doctor, visit, 1, False, plan(6, instruction="合成替换后的计划"))
        return ""

    monkeypatch.setattr("continucare_v2.timeline_progress.TimelineProgress._post", revised_while_waiting)
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_progress_url="http://127.0.0.1:1234/timeline-progress")
    with TestClient(app, base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        stale = patient.get(f"/api/visits/{visit}/timeline?revision=1")
        assert stale.status_code == 409
        assert "合成准备事项。" not in stale.text
