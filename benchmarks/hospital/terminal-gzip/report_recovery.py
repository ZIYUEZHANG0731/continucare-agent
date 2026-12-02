"""Verify a normal patient report's original-request recovery beside terminal gzip."""

import json
import socket
import sqlite3
import struct
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from uuid import uuid4

import httpx
from loopback_link import PROFILES
from replay import PATH, served

from continucare_v2.pilot_store import PilotStore, local_day


def reset_after_request(command, headers):
    observed = {}

    def discard():
        with listener.accept()[0] as stream:
            stream.settimeout(5)
            from_client = stream.makefile("rb")
            first = from_client.readline().decode("ascii").split()
            header = {}
            while (line := from_client.readline()) != b"\r\n":
                name, value = line.decode("ascii").rstrip().split(":", 1)
                header[name.lower()] = value.strip()
            raw = from_client.read(int(header["content-length"]))
            observed["complete_post"] = first[0] == "POST" and json.loads(raw) == command
            observed["body_bytes"] = len(raw)
            stream.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            from_client.close()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        worker = Thread(target=discard, daemon=True)
        worker.start()
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        try:
            httpx.post(origin + "/unforwarded", headers=headers, json=command, trust_env=False, timeout=6)
        except httpx.TransportError as error:
            observed["client_error"] = type(error).__name__
            observed["response"] = None
        finally:
            worker.join(6)
        assert not worker.is_alive()
    assert observed["complete_post"] and observed["response"] is None
    return observed


def run(database):
    store = PilotStore(database)
    _, doctor_credentials = store.issue_staff("合成医生", "doctor")
    nurse, nurse_credentials = store.issue_staff("合成护士", "nurse")
    terminal, operator = store.issue_staff("合成终端", "terminal")
    appointment = (local_day() + timedelta(days=3)).isoformat()
    case = store.publish(store.login(doctor_credentials), {
        "kind": "check-appointment", "appointment": appointment, "label": "合成回执核对",
        "instruction": "合成安排。", "provenance": "合成签署", "contact": "合成科室",
    }, uuid4().hex, nurse=nurse)["id"]
    invite = store.release_invitation(store.login(nurse_credentials), case, 1, uuid4().hex)
    patient_token = store.login(invite, role="patient")
    terminal_token = store.login(operator)
    record = f"/api/visits/{case}/checkins"
    lookup = f"/api/visits/{case}/checkin-receipt"
    command = {"revision": "1", "trend": "same", "body": "合成回执恢复核对。", "request_id": uuid4().hex}

    with served(database, PROFILES[0], 1) as (origin, observed, _):
        patient = {"Origin": origin, "Cookie": f"continucare_pilot={patient_token}"}
        terminal_headers = {"Cookie": f"continucare_pilot={terminal_token}", "X-Continu-Actor": terminal}
        with httpx.Client(base_url=origin, trust_env=False) as client:
            board = client.get(PATH, headers=terminal_headers)
            assert board.status_code == 200 and board.headers.get("content-encoding") == "gzip"
            cut = reset_after_request(command, patient)
            request = {"request_id": command["request_id"], "action": "lookup"}
            before = client.post(lookup, headers=patient, json=request)
            assert before.status_code == 200 and before.json() == {"state": "unknown"}
            with sqlite3.connect(database) as db:
                assert not db.execute("SELECT 1 FROM followup_checkins WHERE request_id=?",
                                      (command["request_id"],)).fetchone()
            saved = client.post(record, headers=patient, json=command)
            repeat = client.post(record, headers=patient, json=command)
            assert saved.status_code == repeat.status_code == 201 and saved.json() == repeat.json()
            after = client.post(lookup, headers=patient, json=request)
            assert after.status_code == 200 and after.json()["state"] == "recorded"
            assert after.json()["id"] == saved.json()["id"]
            assert all(not event["coding"] for event in observed.http if event["path"] != PATH)
    with sqlite3.connect(database) as db:
        count = db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (case,)).fetchone()[0]
    assert count == 1
    return {"scope": "induced separate loopback connection cut before forwarding", "cut": cut,
            "terminal_encoding": "gzip", "status": [before.status_code, saved.status_code, repeat.status_code, after.status_code],
            "lookup_state": [before.json()["state"], after.json()["state"]], "durable_rows": count, "report_content_encoding": "identity"}


if __name__ == "__main__":
    with TemporaryDirectory(prefix="terminal-gzip-receipt-repro-") as directory:
        print(json.dumps(run(Path(directory) / "fixture.sqlite"), indent=2))
