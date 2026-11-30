import csv
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from starlette.testclient import TestClient

from continucare_v2.handoff import HospitalReader
from continucare_v2.handoff_app import agent_key, create_handoff_app
from continucare_v2.handoff_bench import appointment, bundle, evaluate
from continucare_v2.handoff_store import Ledger
from continucare_v2.pilot_store import local_day

ORIGIN = "http://127.0.0.1:8790"


def test_handoff_corpus_safety_gate():
    result = evaluate()
    assert result["candidate_exact"] == result["cases"] == 18
    assert result["candidate_unsafe_ready"] == 0
    assert result["baseline_unsafe_ready"] > 0


def test_live_hospital_connection_partial_outage_and_resumed_approval(tmp_path):
    calls = []
    day = local_day().isoformat()
    active = bundle(appointment(start=day + "T09:00:00+08:00"))
    fixed = bundle(appointment(patient="B", start=day + "T10:30:00+08:00"))
    recovered = False

    class HIS(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            url = urlsplit(self.path)
            subject = parse_qs(url.query)["patient"][0]
            calls.append((self.command, url.path, subject))
            if subject == "Patient/B" and not recovered:
                self.send_response(503)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(active if subject == "Patient/A" else fixed).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), HIS) as hospital:
        runner = Thread(target=hospital.serve_forever, daemon=True)
        runner.start()
        try:
            store = tmp_path / "runs.sqlite"
            source = HospitalReader(f"http://127.0.0.1:{hospital.server_port}/r4")
            agent = Ledger(store, hospital=source)
            task = agent.start("归档随访交班", [("A", "=A 事项"), ("B", "B 事项")], connect=True)
            opened = agent.view(task)
            first, second = opened["cases"]
            assert first["result"]["state"] == "ready"
            assert second["result"]["reason"] == "limited"
            assert opened["next"] == second["id"]
            assert sorted(calls) == [("GET", "/r4/Appointment", "Patient/A"), ("GET", "/r4/Appointment", "Patient/B")]
            assert "09:00" not in agent.export(task, 1)
            agent.change(task, 1, first["id"], "approve")
            assert "09:00" in agent.export(task, 2)
            recovered = True
            resumed = Ledger(store, hospital=source)
            resumed.change(task, 2, second["id"], "retry")
            assert resumed.view(task)["cases"][1]["result"]["state"] == "ready"
            resumed.change(task, 3, second["id"], "approve")
            rows = list(csv.reader(io.StringIO(resumed.export(task, 4).lstrip("\ufeff"))))
            assert rows[1][0] == "'=A 事项" and rows[1][3] == "09:00"
            assert rows[2][3] == "10:30"
        finally:
            hospital.shutdown()
            runner.join()


def test_agent_api_handwritten_gate_authorization_and_export(tmp_path):
    path = tmp_path / "agent.access.local"
    key = agent_key(path)
    assert len(key) == 43 and key == agent_key(path)
    assert path.stat().st_mode & 0o077 == 0
    app = create_handoff_app(tmp_path / "handoff.sqlite", port=8790, key=key)

    with TestClient(app, base_url=ORIGIN) as client:
        def send(path, data, origin=ORIGIN):
            return client.post(path, json=data, headers={"Origin": origin})

        assert client.get("/api/runs").status_code == 401
        assert send("/api/login", {"code": key}, "https://different.example").status_code == 403
        assert send("/api/login", {"code": key}).status_code == 200
        start = {"goal": "本班安排", "roster": "S-A | 演练 A", "mode": "manual", "request_id": uuid4().hex}
        run = send("/api/runs", start).json()
        assert send("/api/runs", start).json()["id"] == run["id"]
        assert send("/api/runs", {**start, "goal": "其他目标"}).status_code == 409
        run_url = "/api/runs/" + run["id"]
        case_url = run_url + "/" + run["cases"][0]["id"]
        assert run["cases"][0]["result"]["reason"] == "missing"
        assert send(case_url + "/approve", {"revision": "1"}).status_code == 409
        fields = {
            "revision": "1", "label": "手写随访页",
            "text": f"复诊日期：{local_day().isoformat()}\n报到时间：09:00\n到诊地点：私有原文占位",
            "related": "1", "reviewed": "0", "historical": "0",
        }
        wait = send(case_url + "/attach", fields).json()
        assert wait["cases"][0]["result"]["reason"] == "paper"
        usable = send(case_url + "/attach", {**fields, "revision": "2", "reviewed": "1"}).json()
        assert usable["cases"][0]["result"]["state"] == "ready"
        assert "09:00" not in send(run_url + "/export", {"revision": "3"}).text
        assert send(case_url + "/approve", {"revision": "3"}).status_code == 200
        exported = send(run_url + "/export", {"revision": "4"}).text
        assert "09:00" in exported and "私有原文占位" not in exported
        assert send(run_url + "/export", {"revision": "3"}).status_code == 409


def test_holdout_midnight_pagination_and_ambiguous_provenance():
    from datetime import date

    from continucare_v2.handoff import compact_bundle, work_case
    from continucare_v2.handoff_bench import note

    stamp = date(2026, 11, 28)
    crossings = bundle(
        appointment("past", start="2026-11-27T15:59:59Z"),
        appointment("today", start="2026-11-27T16:00:00Z"),
    )
    result = work_case("A", crossings, "A", on=stamp)
    assert result["candidate"]["day"] == "2026-11-28"
    assert result["candidate"]["id"] == "Appointment/today"

    partial = {**bundle(appointment()), "total": 4}
    assert work_case("A", compact_bundle(partial, "A"), "A", on=stamp)["reason"] == "limited"
    fake_elsewhere = appointment("OTHER-HOSPITAL-PRIVATE-ID", patient="other-HIS")
    mixed = compact_bundle(bundle(appointment(), fake_elsewhere), "A")
    assert "OTHER-HOSPITAL-PRIVATE-ID" not in json.dumps(mixed)
    assert work_case("A", mixed, "A", on=stamp)["reason"] == "identity"
    assert work_case("A", bundle(appointment()), "A", note("11月27日原约（已划除）／改11月28日？待回电"), on=stamp)[
        "state"
    ] == "review"
    plain = "复诊日期：2026-12-06\n报到时间：09:00"
    assert work_case("A", None, "A", note("本次复诊取消，无需报到\n" + plain), on=stamp)["state"] == "review"
    assert work_case("A", None, "A", note("患者编号：Ｂ０２\n" + plain), on=stamp)["reason"] == "identity"


def test_appointment_revision_reloaded_before_approval(tmp_path):
    import pytest

    from continucare_v2.store import WorkflowError

    class Hospital(HospitalReader):
        def __init__(self):
            super().__init__("http://127.0.0.1:1234")
            self.version = "7"

        def read(self, subject):
            stamp = local_day().isoformat()
            resource = appointment(patient=subject, start=stamp + "T09:00:00+08:00")
            resource["resource"]["meta"]["versionId"] = self.version
            return bundle(resource)

    hospital = Hospital()
    ledger = Ledger(tmp_path / "handoff.sqlite", hospital)
    task = ledger.start("夜班", [("A", "A")], connect=True)
    patient = ledger.view(task)["cases"][0]["id"]
    hospital.version = "8"
    with pytest.raises(WorkflowError, match="当前医院来源"):
        ledger.change(task, 1, patient, "import", hospital.read("A"))
    with pytest.raises(WorkflowError, match="医院记录已变更"):
        ledger.change(task, 1, patient, "approve")
    assert ledger.view(task)["revision"] == 2
    assert "09:00" not in ledger.export(task, 2)
    ledger.change(task, 2, patient, "approve")
    hospital.version = "9"
    with pytest.raises(WorkflowError, match="医院安排有变化"):
        ledger.export(task, 3)
    assert ledger.view(task)["revision"] == 4
    assert "09:00" not in ledger.export(task, 4)
    ledger.change(task, 4, patient, "approve")
    assert "09:00" in ledger.export(task, 5)
