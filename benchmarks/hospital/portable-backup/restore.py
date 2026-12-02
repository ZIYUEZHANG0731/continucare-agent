"""Open a portable synthetic backup, verify exact HTTP receipts and optionally back it up again."""

import argparse
import hashlib
import json
import platform
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from datetime import timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

import uvicorn

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day


def digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def serve(path):
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(create_pilot_app(path, origin=origin), log_level="error", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(150):
                if server.started:
                    break
                if not thread.is_alive():
                    raise RuntimeError("Synthetic service failed during startup")
                time.sleep(.03)
            else:
                raise RuntimeError("Synthetic service startup timed out")
            yield origin
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


def client(origin):
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def call(path, values=None, status=200):
        data = json.dumps(values).encode() if values is not None else None
        req = Request(origin + path, data=data, headers={"Origin": origin, "Content-Type": "application/json"})
        try:
            response = opener.open(req, timeout=10)
        except HTTPError as exc:
            response = exc
        with response:
            assert response.status == status, (path.split("?")[0], response.status, status)
            return json.load(response)
    return call


def inspect_snapshot(work, original, relay):
    source = work / original["file"]
    assert source.parent.resolve() == work.resolve()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original["sha256"]
    row = {"stage": original["stage"], "digest_matched": True, "register_reads": 0, "historical_entries_matched": 0}
    next_copy = None
    with TemporaryDirectory(dir=work) as temp:
        restored = Path(temp) / "restored.sqlite"
        shutil.copyfile(source, restored)
        with closing(sqlite3.connect(restored)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            for table in ("account_sessions", "followup_push_devices", "patient_passkeys", "hospital_followup_scope"):
                assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        store = PilotStore(restored)
        _, desk_code = store.issue_staff("合成恢复终端", "terminal")
        with serve(restored) as origin:
            desk = client(origin)
            query = "/api/team/callback-register?"
            desk(query + urlencode({"visit": original["visit"], "day": original["lookups"][0]["day"]}), status=401)
            desk("/api/login", {"code": desk_code})
            for lookup in original["lookups"]:
                found = desk(query + urlencode({"visit": original["visit"], "day": lookup["day"]}))
                assert found["withdrawn"] and found["backup_stopped"]
                assert digest(found["entries"]) == lookup["entries"] and not found["next_before"]
                row["register_reads"] += 1
                row["historical_entries_matched"] += len(found["entries"])
            signed = desk("/api/team/plan-register?" + urlencode({"number": original["visit"], "revision": "1"}))
            assert signed["withdrawn"] and signed["backup_stopped"] and signed["entries"][0]["revision"] == 1
            if "new_visit" in original:
                result = desk("/api/team/plan-register?" + urlencode({"number": original["new_visit"], "revision": "1"}))
                assert result["backup_stopped"] and result["withdrawn"] and digest(result["entries"]) == original["new_plan"]
                row["new_plan_survived_return"] = True
            if relay:
                _, doctor_code = store.issue_staff("合成新签发医生", "doctor")
                nurse, _ = store.issue_staff("合成新计划护士", "nurse")
                doctor = client(origin)
                doctor("/api/login", {"code": doctor_code})
                plan = {"kind": "check-appointment", "instruction": "合成跨机核对", "contact": "合成科室",
                        "label": "合成恢复后病例", "provenance": "合成签发",
                        "appointment": (local_day() + timedelta(days=3)).isoformat(), "nurse": nurse, "request_id": uuid4().hex}
                new_id = doctor("/api/visits", plan, 201)["id"]
                assert doctor("/api/visits", plan, 201)["id"] == new_id
                receive = desk("/api/team/plan-register?" + urlencode({"number": new_id, "revision": "1"}))
                assert len(receive["entries"]) == 1 and not receive["withdrawn"]
                outgoing = work / ("return-" + source.name)
                subprocess.run([sys.executable, "-m", "continucare_v2", "--pilot", "--db", str(restored), "--backup-to", str(outgoing)],
                               capture_output=True, check=True)
                next_copy = {**original, "file": outgoing.name, "sha256": hashlib.sha256(outgoing.read_bytes()).hexdigest(),
                             "new_visit": new_id, "new_plan": digest(receive["entries"])}
                row["new_plan_replay_unique"] = True
        row.update(integrity=True, foreign_keys=True, prior_sessions_absent=True, stopped_history=True)
    return row, next_copy


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--relay", action="store_true")
    args = parser.parse_args()
    source = args.work / ("expected.json" if args.relay else "return-expected.json")
    originals = json.loads(source.read_text())
    assert [row["stage"] for row in originals] == ["before", "after"]
    checks, outgoing = [], []
    for original in originals:
        evidence, second_copy = inspect_snapshot(args.work, original, args.relay)
        checks.append(evidence)
        if second_copy:
            outgoing.append(second_copy)
    if outgoing:
        with (args.work / "return-expected.json").open("x") as stream:
            json.dump(outgoing, stream)
    result = {"platform": platform.system(), "architecture": platform.machine(), "python": platform.python_version(),
              "sqlite": sqlite3.sqlite_version, "direction": "outbound_restore" if args.relay else "return_restore",
              "checks": checks, "backups_reexported": len(outgoing)}
    with args.output.open("x") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
