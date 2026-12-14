"""Replay synthetic patient submissions through HTTP, then reconcile the immutable receipts."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from test_browser import voice_browser_server
from test_patient_plan_history import plan, staff

from continucare_v2 import migrate_checkin_receipts as ledger
from continucare_v2.pilot_store import PilotStore, local_day, utc_now
from continucare_v2.store import WorkflowError


def invite(store):
    _, nurse_id, doctor, nurse = staff(store)
    visit = store.publish(doctor, plan(3), uuid4().hex, nurse=nurse_id)["id"]
    assert visit
    code = store.release_invitation(nurse, visit, 1, uuid4().hex)
    assert code
    return visit, code


def test_snapshot_only_exports_committed_digests(tmp_path):
    store = PilotStore(tmp_path / "pilot.sqlite")
    visit, code = invite(store)
    patient = store.login(code)
    request = uuid4().hex
    report = store.record_checkin(patient, visit, 1, "same", "合成近况", request)
    store.checkin_receipt(patient, visit, uuid4().hex, finish=True)
    store.checkin_receipt(patient, visit, uuid4().hex)
    with store.tx(write=True) as db:
        db.execute("INSERT INTO followup_checkin_request_closures VALUES (?,?)", (visit, uuid4().hex))
        with (tmp_path / "digests").open("w+b") as output:
            signature = ledger.snapshot(store.path, output)
            output.seek(0)
            payload = output.read().decode("ascii")
            assert len(payload.splitlines()) == 2
            assert {line.split()[1] for line in payload.splitlines()} == {"recorded", "closed"}
            assert not any(s in payload for s in (visit, request, report, "合成近况", patient))
    committed = ledger.snapshot(store.path)
    assert signature != committed
    store.amend_checkin(patient, visit, report, "", "better", "合成更正", uuid4().hex)
    assert ledger.snapshot(store.path) == committed


def test_receipt_distinguishes_legacy_replay_without_submission_metadata(tmp_path):
    store = PilotStore(tmp_path / "legacy.sqlite")
    visit, code = invite(store)
    patient = store.login(code)
    request, report = uuid4().hex, uuid4().hex
    with store.tx(write=True) as db:
        actor = store._actor(db, patient, "patient")
        db.execute("INSERT INTO followup_checkins VALUES (?,?,?,?,?,?,?,?)",
                   (report, visit, 1, request, actor["id"], "same", "合成原文", utc_now()))

    args = (patient, visit, 1, "same", "合成原文", request)
    prepared = local_day().isoformat()
    assert store.record_checkin(*args, prepared_day=prepared) == report
    legacy = ledger.snapshot(store.path)
    with store.tx(write=True) as db:
        db.execute("INSERT INTO followup_checkin_submissions VALUES (?, 'ordinary', NULL, NULL)", (report,))
    with pytest.raises(WorkflowError) as changed:
        store.record_checkin(*args, prepared_day=prepared)
    assert changed.value.status == 409
    assert ledger.snapshot(store.path) != legacy


def test_live_source_change_never_reports_a_clean_audit(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "pilot.sqlite")
    visit, code = invite(store)
    patient = store.login(code)

    def change(*args, **kwargs):
        store.record_checkin(patient, visit, 1, "same", "合成提交", uuid4().hex)
        return subprocess.CompletedProcess(args, 0, '{"matching":0,"missing":0,"conflicts":0,"unexpected":0}')

    monkeypatch.setattr(ledger.subprocess, "run", change)
    assert ledger.reconcile(store.path, ["java"])["source_changed"]


@pytest.fixture
def pg(tmp_path):
    runtime = os.getenv("CONTINUCARE_TEST_RECEIPT_RUNTIME")
    if not runtime:
        pytest.skip("Set CONTINUCARE_TEST_RECEIPT_RUNTIME for the isolated Java/PostgreSQL trial")
    bin_dir = Path(runtime) / "pg" / "bin"
    driver = Path(runtime) / "postgresql-42.7.15.jar"
    subprocess.run(["javac", "--release", "11", "-d", tmp_path, "hospital-java/CheckinReceiptLedger.java"], check=True)
    data = f"--pgdata={tmp_path / 'pg'}"
    subprocess.run([bin_dir / "initdb", data, "--username=ledger", "--auth=trust", "--encoding=UTF8", "--no-locale"],
                   check=True, stdout=subprocess.DEVNULL)
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        number = str(port.getsockname()[1])
    ctl = [bin_dir / "pg_ctl", data, "--wait"]
    subprocess.run([*ctl, f"--log={tmp_path / 'postgres.log'}", f'--options=-h 127.0.0.1 -p {number} -k ""', "start"],
                   check=True)
    try:
        yield ["--classpath", str(tmp_path) + os.pathsep + str(driver), "--pg-port", number, "--user", "ledger"]
    finally:
        subprocess.run([*ctl, "stop"], check=True)


def test_java_reconciles_http_replays_and_detects_divergence(tmp_path, pg):
    store = PilotStore(tmp_path / "pilot.sqlite")
    visit, code = invite(store)
    route = "/api/visits/" + visit
    with store.tx() as db, closing(sqlite3.connect(tmp_path / "other.sqlite")) as branch:
        db.backup(branch)

    def run(source, status=0, copy=False):
        result = subprocess.run([sys.executable, "-m", "continucare_v2.migrate_checkin_receipts", source, *pg,
                                 *(["--copy-missing"] if copy else [])], check=False, capture_output=True, text=True)
        assert result.returncode == status, (result.stdout, result.stderr)
        return json.loads(result.stdout)

    with (voice_browser_server(store.path, None) as origin,
          httpx.Client(base_url=origin, headers={"Origin": origin}, trust_env=False) as patient):
        patient.post("/api/invite", json={"code": code}).raise_for_status()
        key = uuid4().hex
        payload = {"request_id": key, "revision": "1", "trend": "same", "body": "合成随访"}
        barrier = Barrier(6)

        def send(_):
            barrier.wait(timeout=5)
            return patient.post(route + "/checkins", json=payload).raise_for_status().json()["id"]

        with ThreadPoolExecutor(max_workers=6) as workers:
            identifiers = list(workers.map(send, range(6)))
        assert len(set(identifiers)) == 1
        assert patient.post(route + "/checkins", json={**payload, "body": "合成变更"}).status_code == 409
        receipt = patient.post(route + "/checkin-receipt", json={"request_id": key, "action": "lookup"})
        assert receipt.raise_for_status().json()["id"] == identifiers[0]
        first = run(store.path, 1)
        assert first["missing"] == 1 and first["inserted"] == 0
        assert run(store.path, copy=True)["inserted"] == 1
        closed = uuid4().hex
        assert patient.post(route + "/checkin-receipt", json={
            "request_id": closed, "action": "finish",
        }).raise_for_status().json()["state"] == "closed"
        assert patient.post(route + "/checkins", json={**payload, "request_id": closed}).status_code == 409

    assert run(store.path, 1)["missing"] == 1
    assert run(store.path, copy=True)["inserted"] == 1
    final = run(store.path, copy=True)
    assert final["closed"] == final["recorded"] == 1 and final["matching"] == 2 and final["inserted"] == 0
    other = PilotStore(tmp_path / "other.sqlite")
    other_patient = other.login(code)
    other.checkin_receipt(other_patient, visit, key, finish=True)
    other.checkin_receipt(other_patient, visit, uuid4().hex, finish=True)
    changed = run(other.path, 1, copy=True)
    assert changed["conflicts"] == changed["unexpected"] == changed["missing"] == 1
    assert changed["inserted"] == 0
    assert run(store.path)["matching"] == 2


def test_java_validates_batches_and_resumes_from_committed_rows(tmp_path, pg):
    store = PilotStore(tmp_path / "replay.sqlite")
    visit, code = invite(store)
    patient = store.login(code)
    for _ in range(259):
        store.checkin_receipt(patient, visit, uuid4().hex, finish=True)
    with BytesIO() as stream:
        ledger.snapshot(store.path, stream)
        rows = stream.getvalue().splitlines(keepends=True)

    java = ["java", "-cp", pg[1], "CheckinReceiptLedger", pg[3], "postgres", "ledger"]

    def replay(lines, count):
        return subprocess.run([*java, "copy", str(count)], input=b"".join(lines),
                              check=False, capture_output=True, timeout=20)

    # A cut stream or duplicate scope must fail before any permanent writes.
    assert replay(rows[:-1], len(rows)).returncode == 2
    assert replay(rows + [rows[0]], len(rows) + 1).returncode == 2
    assert ledger.reconcile(store.path, [*java, "check"])["missing"] == len(rows)
    first = replay(rows[:128], 128)
    assert first.returncode == 0 and json.loads(first.stdout)["inserted"] == 128
    audit = ledger.reconcile(store.path, [*java, "check"])
    assert audit["matching"] == 128 and audit["missing"] == 131
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: ledger.reconcile(store.path, [*java, "copy"]), range(2)))
    assert sum(row["inserted"] for row in results) == 131
    assert all(row["matching"] == 259 and row["conflicts"] == 0 for row in results)
    assert ledger.reconcile(store.path, [*java, "copy"])["inserted"] == 0


def test_concurrent_first_import_creates_one_ledger(tmp_path, pg):
    store = PilotStore(tmp_path / "new.sqlite")
    visit, code = invite(store)
    store.record_checkin(store.login(code), visit, 1, "same", "合成原文", uuid4().hex)
    barrier = Barrier(6)

    def copy(_):
        barrier.wait(timeout=5)
        return ledger.reconcile(store.path, ["java", "-cp", pg[1], "CheckinReceiptLedger", pg[3],
                                             "postgres", "ledger", "copy"])

    with ThreadPoolExecutor(max_workers=6) as workers:
        audits = list(workers.map(copy, range(6)))
    assert sum(row["inserted"] for row in audits) == 1
    assert all(row["matching"] == 1 and row["missing"] == 0 for row in audits)
