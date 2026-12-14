import csv
import io
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.handoff import HospitalReader, today
from continucare_v2.handoff_app import create_handoff_app
from continucare_v2.handoff_bench import appointment, bundle, note
from continucare_v2.handoff_review import ReviewAgent
from continucare_v2.handoff_store import Ledger
from continucare_v2.store import WorkflowError

SECRET_TEXT = "PRIVATE-RAW-MATERIAL"
ORIGIN = "http://127.0.0.1:8798"
COUNT_SCENARIOS = [
    (0, 1, 0), (1, 1, 0), (0, 2, 0), (1, 1, 1), (0, 1, 2), (1, 0, 2), (2, 0, 0), (0, 0, 3),
]


def fixture_run(ledger, roster=(("LOCAL-A", "合成甲"), ("LOCAL-B", "合成乙")), *, connect=False):
    run = ledger.start("合成交班", list(roster), connect=connect)
    return run, [case["id"] for case in ledger.view(run)["cases"]]


def scheduled(patient="LOCAL-A", start="09:00"):
    return bundle(appointment("PRIVATE-HIS-ID", patient=patient,
                              start=(today() + timedelta(days=3)).isoformat() + f"T{start}:00+08:00"))


@contextmanager
def stub_api(service):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, payload):
            status, body = service(self.command, self.path, payload, self.headers)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def do_POST(self):
            self.respond(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

        def do_GET(self):
            self.respond(None)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        runner = Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            runner.join()


def completion(action):
    return {"choices": [{"message": {"content": json.dumps({"action": action})}}]}


@pytest.mark.parametrize(("approved", "pending", "blocked"), COUNT_SCENARIOS)
def test_approval_counts_and_preview_match_csv(tmp_path, approved, pending, blocked):
    ledger = Ledger(tmp_path / "bench.sqlite")
    run, ids = fixture_run(ledger, tuple((f"LOCAL-{i}", f"病例{i}") for i in range(approved + pending + blocked)))
    for index, case in enumerate(ids[:approved + pending]):
        ledger.change(run, ledger.view(run)["revision"], case, "import", scheduled(f"LOCAL-{index}"))
        if index < approved:
            ledger.change(run, ledger.view(run)["revision"], case, "approve")
    view = ledger.view(run)
    assert view["readiness"] == {"approved": approved, "awaiting_approval": pending, "source_issue": blocked}
    preview = ledger.preview(run, view["revision"])
    csv_rows = list(csv.reader(io.StringIO(ledger.export(run, view["revision"]).lstrip("\ufeff"))))
    assert [list(preview["columns"]), *preview["rows"]] == csv_rows
    assert sum(row[3] == "09:00" for row in preview["rows"]) == approved
    assert all(row[2:6] == ["", "", "", ""] for row in preview["rows"] if row[1] == "待核对")


def test_restart_replays_case_but_retrieves_current_evidence(tmp_path):
    path = tmp_path / "memory.sqlite"
    ledger = Ledger(path)
    run, (first, _) = fixture_run(ledger)
    ledger.change(run, 1, first, "import", scheduled())
    answer = ReviewAgent(ledger).ask(run, 2, uuid4().hex, "几号复诊？" + SECRET_TEXT, first)
    assert answer["answer"].startswith("复诊日期为 ") and answer["case_label"] == "合成甲"
    assert answer["citations"][0]["reference"] == "v2:Appointment/PRIVATE-HIS-ID"
    restarted = ReviewAgent(Ledger(path))
    question = "那报到时间呢？"
    explicit_id = uuid4().hex
    followup = restarted.ask(run, 2, explicit_id, question, "remember")
    assert "09:00" in followup["answer"] and followup["case"] == first
    assert followup == restarted.ask(run, 2, explicit_id, question, "remember")
    with pytest.raises(WorkflowError) as problem:
        restarted.ask(run, 2, explicit_id, "另一个问题", "remember")
    assert problem.value.status == 409

    other, _ = fixture_run(ledger)
    result = restarted.ask(other, 1, explicit_id, question, "remember")
    assert result["case"] is None and "09:00" not in result["answer"]
    with pytest.raises(WorkflowError) as problem:
        restarted.ask(other, 1, uuid4().hex, question, first)
    assert problem.value.status == 404

    ledger.change(run, 2, first, "import", scheduled(start="10:30"))
    revised = restarted.ask(run, 3, uuid4().hex, question, "remember")
    assert "10:30" in revised["answer"] and "09:00" not in revised["answer"]
    repeated = ReviewAgent(Ledger(path)).ask(run, 3, uuid4().hex, "再查一次。", "remember")
    assert repeated["intent"] == "报到时间" and "10:30" in repeated["answer"]

    assert restarted.history(run)[0]["current"] is False
    with sqlite3.connect(path) as db:
        saved = str(db.execute("SELECT metadata FROM handoff_review").fetchall())
    assert all(term not in saved for term in (SECRET_TEXT, question, "09:00", "合成甲", "PRIVATE-HIS-ID"))


@pytest.mark.parametrize("base_path", ["/v1", "/v1/chat/completions/"])
def test_loopback_react_changes_evidence_and_limits_payload(tmp_path, base_path):
    calls = []
    source = "inspect_local_source"

    def model(method, path, payload, headers):
        if (method, path) != ("POST", "/v1/chat/completions"):
            return 404, {}
        assert headers["Authorization"] == "Bearer fixture-key"
        assert payload["max_tokens"] == 96 and payload["stream"] is False
        observation = json.loads(payload["messages"][1]["content"])
        calls.append(observation)
        actions = observation["available_actions"]
        preferred = next((action for action in (source, "search_protocol") if action in actions), actions[0])
        return 200, completion(preferred)

    db = Ledger(tmp_path / "react.sqlite")
    run, (case, _) = fixture_run(db)
    db.change(run, 1, case, "import", scheduled())
    material = (today() + timedelta(days=3)).isoformat()
    db.change(run, 2, case, "attach", note(f"复诊日期：{material}\n报到时间：14:15\n内部备注：{SECRET_TEXT}"))
    assert db.view(run)["cases"][0]["result"]["reason"] == "conflict"
    with stub_api(model) as url:
        agent = ReviewAgent(db, CompatibleFocus(url + base_path, "test-model", "fixture-key"))
        first = agent.ask(run, 3, uuid4().hex, "为什么有冲突？" + SECRET_TEXT, case)
        source = "inspect_hospital_source"
        second = agent.ask(run, 3, uuid4().hex, "那冲突的依据呢？", "remember")
    assert first["mode"] == second["mode"] == "model"
    assert {entry["reference"] for entry in first["citations"]} == {"v3:local-source", "handoff:v1:conflict"}
    assert {entry["reference"] for entry in second["citations"]} == {
        "v3:Appointment/PRIVATE-HIS-ID", "handoff:v1:conflict",
    }
    assert calls[1]["observations"] == [{"tool": "retrieve_case", "status": "ok", "code": "conflict"}]
    assert calls[2]["observations"][-1]["tool"] == "inspect_local_source"
    assert len(calls) == 8
    sent = json.dumps(calls, ensure_ascii=False)
    assert all(term not in sent for term in (SECRET_TEXT, case, run, "合成甲", "PRIVATE-HIS-ID", material))
    assert db.view(run)["revision"] == 3


@pytest.mark.parametrize(("statuses", "expected_calls"), [([503, 503], 2), ([401], 1), ([302], 1), ([200], 1)])
def test_provider_error_is_bounded_and_cannot_execute_mutations(tmp_path, statuses, expected_calls):
    calls = []

    def bad_model(method, path, payload, headers):
        calls.append(path)
        return statuses[len(calls) - 1], completion("approve")

    db = Ledger(tmp_path / "fail.sqlite")
    run, (case, _) = fixture_run(db)
    db.change(run, 1, case, "import", scheduled())
    with stub_api(bad_model) as url:
        result = ReviewAgent(db, CompatibleFocus(url + "/v1", "test-model")).ask(
            run, 2, uuid4().hex, "几点报到？", case,
        )
    assert len(calls) == expected_calls
    assert result["mode"] == "fallback" and "09:00" in result["answer"]
    assert db.view(run)["approved"] == 0 and db.view(run)["revision"] == 2


@pytest.mark.parametrize(("finish_reason", "message_fields"), [
    ("length", {}),
    ("stop", {"tool_calls": [{"id": "synthetic-call"}]}),
    ("stop", {"function_call": {"name": "synthetic-action"}}),
])
def test_review_falls_back_on_incomplete_or_tool_call_response(tmp_path, finish_reason, message_fields):
    calls = []

    def model(method, path, payload, headers):
        current = json.loads(payload["messages"][1]["content"])
        calls.append(path)
        result = completion(current["available_actions"][0])
        choice = result["choices"][0]
        choice["finish_reason"] = finish_reason
        choice["message"].update(message_fields)
        return 200, result

    db = Ledger(tmp_path / "incomplete.sqlite")
    run, (case, _) = fixture_run(db)
    db.change(run, 1, case, "import", scheduled())
    with stub_api(model) as url:
        agent = ReviewAgent(db, CompatibleFocus(url + "/v1", "test-model"))
        result = agent.ask(run, 2, uuid4().hex, "几点报到？", case)

    assert result["mode"] == "fallback" and "09:00" in result["answer"]
    assert calls == ["/v1/chat/completions"]


def test_his_upstream_change_forces_retrieval_and_invalidates_live_answer(tmp_path):
    source = "09:00"
    calls = []

    def hospital(method, path, payload, headers):
        assert method == "GET" and "patient=Patient%2FLOCAL-A" in path
        return (503, {}) if source == "" else (200, scheduled(start=source))

    def model(method, path, payload, headers):
        current = json.loads(payload["messages"][1]["content"])
        calls.append(current)
        options = current["available_actions"]
        return 200, completion("search_protocol" if "search_protocol" in options else options[0])

    with stub_api(hospital) as his_url, stub_api(model) as api_url:
        db = Ledger(tmp_path / "his.sqlite", hospital=HospitalReader(his_url))
        run, (case,) = fixture_run(db, (("LOCAL-A", "合成甲"),), connect=True)
        agent = ReviewAgent(db, CompatibleFocus(api_url, "test-model"))
        live = agent.ask(run, 1, uuid4().hex, "哪天复诊？", case)
        assert "复诊日期为 " in live["answer"]
        source = "11:45"
        changed = agent.ask(run, 1, uuid4().hex, "那还是原来的吗？", "remember")
        assert "院内来源已变化" in changed["answer"]
        assert "11:45" not in changed["answer"] and "09:00" not in changed["answer"]
        assert [step["status"] for step in changed["trace"]] == [
            "ok", "superseded", "needs_review", "ok", "ok",
        ]
        assert calls[-2]["observations"][-1]["code"] == "changed"
        assert "search_protocol" in calls[-2]["available_actions"]
        assert agent.history(run)[0]["current"] is False
        source = ""
        assert "暂时无法读取" in agent.ask(run, 1, uuid4().hex, "最新安排呢？", case)["answer"]
    assert db.view(run)["revision"] == 1


def test_revision_change_during_model_call_rejects_partial_turn(tmp_path):
    db = Ledger(tmp_path / "race.sqlite")
    run, (case, _) = fixture_run(db)
    db.change(run, 1, case, "import", scheduled())

    class RacingPlanner:
        def complete_json(self, prompt, observations, *, timeout):
            if not observations["observations"]:
                db.change(run, 2, case, "approve")
            return {"action": observations["available_actions"][0]}

    agent = ReviewAgent(db, RacingPlanner())
    with pytest.raises(WorkflowError) as problem:
        agent.ask(run, 2, uuid4().hex, "为什么还没确认？", case)
    assert problem.value.status == 409 and agent.history(run) == []
    assert db.view(run)["approved"] == 1


def test_authorized_http_and_concurrent_retry(tmp_path):
    path = tmp_path / "api.sqlite"
    db = Ledger(path)
    run, (case, _) = fixture_run(db)
    calls = []

    class CountingPlanner:
        def complete_json(self, prompt, observations, *, timeout):
            calls.append(observations)
            return {"action": observations["available_actions"][0]}

    app = create_handoff_app(path, port=8798, key="X" * 43, planner=CountingPlanner())
    url = f"/api/runs/{run}/review"
    payload = {"revision": "1", "request_id": uuid4().hex, "question": "这条缺什么依据？", "scope": case}
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get(url).status_code == 401
        client.post("/api/login", json={"code": "X" * 43}, headers={"Origin": ORIGIN})
        assert client.post(url, json=payload, headers={"Origin": "https://example.test"}).status_code == 403
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: client.post(url, json=payload, headers={"Origin": ORIGIN}), range(2)))
        assert results[0].json() == results[1].json()
        assert "请补齐" in results[0].json()["answer"]
        assert len(client.get(url).json()) == 1 and len(calls) == 3
        policy = client.post(url, json={
            **payload, "request_id": uuid4().hex, "scope": "queue", "question": "审批后 HIS 更新了，原交接表还能导出吗？",
        }, headers={"Origin": ORIGIN}).json()
        assert "中止下载" in policy["answer"]
        assert policy["citations"][0]["reference"] == "handoff:v1:freshness"
