"""Exercise mixed ContinuCare releases on one synthetic SQLite file."""

import argparse
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

TABLE = "orthopedic_prompt_shape_counts"
REVIEW = "/api/terminal/previsit-skill"
CORE = {"reason": "合成复诊安排", "changes": "与之前相同", "daily": "如常"}
TITLE = "合成纸面标题甲"
BUSINESS = ("visits", "plans", "orthopedic_rounds", "orthopedic_round_events",
            "orthopedic_prompt_decisions")


def digest(data):
    return sha256(data).hexdigest()


def cmd(tree, db, *args):
    return [sys.executable, "-m", "continucare_v2", "--pilot", "--db", str(db), *args]


def env(tree):
    return {k: v for k, v in os.environ.items() if not k.startswith("CONTINUCARE_") and k != "PYTHONPATH"} | {
        "PYTHONPATH": str(tree),
    }


def cli(tree, db, *args):
    result = subprocess.run(cmd(tree, db, *args), check=False, env=env(tree), cwd=tree, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, (args[0], result.returncode, result.stderr)
    return result.stdout


def staff(tree, db, role):
    fields = re.search(r"Account ID: (\w+)\nAccess code: (\S+)", cli(tree, db, "--issue-staff", role, "合成" + role))
    assert fields
    return fields.group(1), fields.group(2)


@contextmanager
def worker(tree, db, log, *options):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    with log.open("wb") as sink, subprocess.Popen(cmd(tree, db, "--port", str(port), *options),
                                                 env=env(tree), cwd=tree,
                                                 stdout=sink, stderr=sink) as process:
        try:
            deadline = time.monotonic() + 8
            with httpx.Client(base_url=origin, trust_env=False, timeout=1) as probe:
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        if probe.get("/preparation").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.04)
                else:
                    raise RuntimeError("Uvicorn did not start")
            yield origin
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=6)


def request(client, path, data=None, *, status=200):
    result = client.get(path) if data is None else client.post(path, json=data)
    assert result.status_code == status, (path, result.status_code, result.text[:200])
    return result.json()


def client(stack, origin, code=None, *, invitation=False, status=200):
    session = stack.enter_context(httpx.Client(base_url=origin, trust_env=False, timeout=5, headers={"Origin": origin}))
    if code:
        login = request(session, "/api/invite" if invitation else "/api/login", {"code": code}, status=status)
        if status == 200 and not invitation:
            session.headers["X-Continu-Actor"] = login["account"]
    return session


def command(client, route, op, fields, *, request_id=None):
    state = request(client, route)
    packet = {"revision": str(state["revision"]), "round": state["round"], "version": str(state["version"]),
              "request_id": request_id or uuid4().hex, **fields}
    return packet, request(client, route + "/" + op, packet)


def fixture(doctor, nurse, nurse_id):
    plan = {"kind": "check-appointment", "label": "合成病例", "contact": "合成科室",
            "appointment": (datetime.now(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=3)).isoformat(),
            "instruction": "合成复诊安排", "provenance": "合成资料", "nurse": nurse_id, "request_id": uuid4().hex}
    visit = request(doctor, "/api/visits", plan, status=201)["id"]
    path, route = "/api/visits/" + visit, "/api/visits/" + visit + "/previsit"
    assignment = request(doctor, path)["reply_draft_scope"]
    command(doctor, route, "start", {"assignment": assignment, "confirmed": "1"})
    invitation = request(nurse, path + "/deliver", {"revision": "1", "request_id": uuid4().hex})["access_code"]
    return visit, route, invitation


def probe(db, *, target=False):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        found = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()
        rows = conn.execute(f"SELECT prompt_enabled,shape,saves FROM {TABLE} ORDER BY prompt_enabled,shape").fetchall() if found else None
        by_table = {}
        for table in BUSINESS:
            # Backups deliberately change the visit withdrawal bit and reset credentials.
            query = "SELECT id,revision,label FROM visits" if table == "visits" else f"SELECT * FROM {table}"
            contents = sorted(conn.execute(query).fetchall())
            by_table[table] = {"count": len(contents), "digest": digest(json.dumps(contents, ensure_ascii=False).encode())}
        guard = conn.execute("""SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='followup_backup_snapshots'
                             AND lower(sql) LIKE '%orthopedic_prompt_shape_counts%'""").fetchone()
        sessions = conn.execute("SELECT count(*) FROM account_sessions").fetchone()[0]
        if target:
            assert sessions == 0
        return {"histogram": rows, "business": by_table, "sessions": sessions, "backup_guard": bool(guard)}


def report_profile(session):
    full = request(session, REVIEW)
    return full, full["profile"]["patterns"]


def payload_has_no_individual_fields(profile, visit, invitation):
    allowed = {"present", "enabled_saves", "disabled_saves"}
    encoded = json.dumps(profile, ensure_ascii=False)
    assert all(key not in encoded for key in (visit, invitation, TITLE, *CORE.values()))
    assert all(set(row) == allowed for row in profile["patterns"])


def backup(tree, source, target):
    text = cli(tree, source, "--backup-to", str(target))
    assert "Backup integrity check passed." in text
    return probe(target, target=True)


def change_review(desk, operation):
    state = request(desk, REVIEW)
    packet = {"operation": operation, "basis": state["basis"], "attempt": uuid4().hex}
    applied = request(desk, REVIEW, packet)
    assert request(desk, REVIEW, packet) == applied
    return applied["revision"]


def race_request(first, second, route, packet):
    with ThreadPoolExecutor(max_workers=2) as pool:
        sends = [pool.submit(request, session, route + "/save", packet) for session in (first, second)]
        return [send.result(timeout=8) for send in sends]


def register_shape(patterns, keys):
    return next((row["enabled_saves"], row["disabled_saves"]) for row in patterns if row["present"] == keys)


def exercise(old, new, temp, *, guarded, restore_with):
    database = temp / "long.sqlite"
    roles = {role: staff(old, database, role) for role in ("terminal", "doctor", "nurse")}
    clean = temp / "cold-new.sqlite"
    _, clean_terminal = staff(new, clean, "terminal")
    cold = probe(clean)
    assert cold["histogram"] == [] and cold["backup_guard"] == guarded
    evidence = {"cold_new_install": {"initialized": True, "backup_guard": cold["backup_guard"]}}
    with ExitStack() as stack:
        fresh = stack.enter_context(worker(new, clean, temp / "cold-new.log"))
        terminal = client(stack, fresh, clean_terminal)
        cold_review, cold_profile = report_profile(terminal)
        assert cold_review["state"] == "deployed" and cold_profile == []
        evidence["cold_new_install"]["profile"] = cold_profile
    with ExitStack() as stack:
        older = stack.enter_context(worker(old, database, temp / "old-worker.log"))
        old_desk = client(stack, older, roles["terminal"][1])
        old_doctor = client(stack, older, roles["doctor"][1])
        old_nurse = client(stack, older, roles["nurse"][1])
        visit, route, invitation = fixture(old_doctor, old_nurse, roles["nurse"][0])
        old_patient = client(stack, older, invitation, invitation=True)
        old_packet, old_saved = command(old_patient, route, "save", {**CORE, "paper_title": TITLE})
        assert request(old_patient, route + "/save", old_packet) == old_saved
        old_state = request(old_patient, route)
        assert old_state["intake"]["paper_title"] == TITLE
        evidence["old_only"] = probe(database)
        assert evidence["old_only"]["histogram"] is None and "profile" not in request(old_desk, REVIEW)

        newer = stack.enter_context(worker(new, database, temp / "new-worker.log"))
        new_desk = client(stack, newer, roles["terminal"][1])
        new_patient = client(stack, newer, invitation, invitation=True)
        retained = request(new_patient, route)
        assert (retained["round"], retained["version"], retained["intake"]) == (
            old_state["round"], old_state["version"], old_state["intake"],
        )
        deployed, empty = report_profile(new_desk)
        assert empty == [] and deployed["state"] == "deployed"
        evidence["new_start"] = probe(database)
        assert evidence["new_start"]["business"] == evidence["old_only"]["business"]
        assert evidence["new_start"]["backup_guard"] == guarded
        assert new_patient.get(REVIEW).status_code == 403
        assert "profile" not in request(old_desk, REVIEW)

        only_title = {**CORE, "paper_title": "合成改标题不改字段"}
        _, second = command(new_patient, route, "save", only_title)
        assert second["version"] == old_saved["version"] + 1 and report_profile(new_desk)[1] == []
        evidence["same_shape_after_old"] = {"extra_business_save": True, "observations": 0}
        only_date = {**CORE, "paper_date": "2026-01-23"}
        new_packet, enabled = command(new_patient, route, "save", only_date)
        for endpoint in (old_patient, new_patient):
            assert request(endpoint, route + "/save", new_packet) == enabled
        assert register_shape(report_profile(new_desk)[1], ["paper_date"]) == (1, 0)

        evidence["pause_revision"] = change_review(new_desk, "pause")
        assert request(old_desk, REVIEW)["state"] == "paused"
        both = {**only_title, "paper_date": "2026-01-23"}
        old_late_packet, late = command(old_patient, route, "save", both)
        assert request(new_patient, route + "/save", old_late_packet) == late
        assert report_profile(new_desk)[1] == [{"present": ["paper_date"], "enabled_saves": 1, "disabled_saves": 0}]
        assert request(new_patient, route)["intake"]["paper_title"] == only_title["paper_title"]
        _, paused = command(new_patient, route, "save", only_title)
        assert paused["version"] == late["version"] + 1
        evidence["after_paused_change"] = report_profile(new_desk)[1]
        assert register_shape(evidence["after_paused_change"], ["paper_title"]) == (0, 1)

        state = request(new_patient, route)
        race = {"revision": str(state["revision"]), "round": state["round"], "version": str(state["version"]),
                "request_id": uuid4().hex, **both}
        same = race_request(old_patient, new_patient, route, race)
        assert same[0] == same[1] and same[0]["version"] == paused["version"] + 1
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
            event_count = conn.execute("SELECT count(*) FROM orthopedic_round_events WHERE request_id=?", (race["request_id"],)).fetchone()[0]
        assert event_count == 1
        later_patterns = report_profile(new_desk)[1]
        race_count = sum(row["disabled_saves"] for row in later_patterns if row["present"] == ["paper_title", "paper_date"])
        assert race_count in (0, 1)
        evidence["cross_worker_duplicate"] = {"matching_receipts": True, "stored_events": event_count, "new_count_either_zero_or_one": race_count}
        evidence["resume_revision"] = change_review(new_desk, "resume")
        state_from_old = request(old_patient, route)
        state_from_new = request(new_patient, route)
        assert (state_from_old["version"], state_from_old["intake"]) == (state_from_new["version"], state_from_new["intake"])

        final_review, final_patterns = report_profile(new_desk)
        payload_has_no_individual_fields(final_review["profile"], visit, invitation)
        evidence["mixed_live"] = probe(database)
        old_copy, new_copy = temp / "made-old.sqlite", temp / "made-new.sqlite"
        evidence["backup_cli_0841af0"] = backup(old, database, old_copy)
        evidence["backup_cli_candidate"] = backup(new, database, new_copy)
        assert evidence["backup_cli_candidate"]["histogram"] == []
        legacy_expected = [] if guarded else evidence["mixed_live"]["histogram"]
        assert evidence["mixed_live"]["histogram"] != []
        assert evidence["backup_cli_0841af0"]["histogram"] == legacy_expected
        for label in ("backup_cli_0841af0", "backup_cli_candidate"):
            assert evidence[label]["business"] == evidence["mixed_live"]["business"]
        assert report_profile(new_desk)[1] == final_patterns
        evidence["confirmed_source_unchanged_after_both_exports"] = probe(database) == evidence["mixed_live"]
        assert evidence["confirmed_source_unchanged_after_both_exports"]
        expected_histories = (final_review["history"], [] if guarded else final_patterns)

    evidence["restores"] = {}
    for label, exported, expected in (("old_cli_copy", old_copy, expected_histories[1]), ("new_cli_copy", new_copy, [])):
        restored = temp / (label + "-restored.sqlite")
        shutil.copyfile(exported, restored)
        _, terminal = staff(old, restored, "terminal")
        with ExitStack() as stack:
            origin = stack.enter_context(worker(restore_with, restored, temp / (label + ".log")))
            client(stack, origin, roles["terminal"][1], status=401)
            desk = client(stack, origin, terminal)
            review, patterns = report_profile(desk)
            assert review["history"] == expected_histories[0] and review["state"] == "needs_review"
            assert patterns == expected
            register = request(desk, "/api/team/plan-register?number=" + visit)
            assert register["visit"] == visit and register["withdrawn"] and len(register["entries"]) == 1
            assert request(desk, REVIEW)["profile"]["patterns"] == patterns
            persisted = probe(restored)
            if persisted["backup_guard"]:
                projected_on_old_op = temp / (label + "-on-old-operator.sqlite")
                cleared = backup(old, restored, projected_on_old_op)
                assert cleared["histogram"] == [] and probe(restored) == persisted
            else:
                cleared = None
            evidence["restores"][label] = {"deployed_candidate": True, "restored_old_credential_status": 401,
                                           "backup_guard": persisted["backup_guard"],
                                           "future_old_operator_export_count": len(cleared["histogram"]) if cleared else None,
                                           "existing_case_revision": register["entries"][0]["revision"],
                                           "review": review["state"], "histogram": patterns}
    # A sanitized reprojection of the legacy artifact must not carry its retained bucket counts.
    projected = temp / "old-copy-reprojected-with-new.sqlite"
    evidence["old_copy_reprojected_with_new_cli"] = backup(restore_with, old_copy, projected)
    assert evidence["old_copy_reprojected_with_new_cli"]["histogram"] == []
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("old", "new", "output"):
        parser.add_argument("--" + option, type=Path, required=True)
    parser.add_argument("--guarded", action="store_true", help="Require both official operators to exclude histogram rows")
    parser.add_argument("--restore-with", type=Path, help="Candidate source used to open previously exported artifacts")
    args = parser.parse_args()
    restore_with = args.restore_with or args.new
    with TemporaryDirectory(prefix="continucare-profile-replay-") as directory:
        evidence = exercise(args.old.resolve(), args.new.resolve(), Path(directory),
                            guarded=args.guarded, restore_with=restore_with.resolve())
    result = {"environment": {"sqlite": sqlite3.sqlite_version, "python": sys.version.split()[0],
                              "old": "0841af09fb4321488e80dd9d01bac437bf6a9099",
                              "mode": "loopback Uvicorn processes plus existing operator CLI",
                              "guarded_export_expected": args.guarded,
                              "alternate_restore_build": args.restore_with is not None}, **evidence}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"old_cli_buckets": len(evidence["backup_cli_0841af0"]["histogram"]),
                      "new_cli_buckets": len(evidence["backup_cli_candidate"]["histogram"]),
                      "race_new_count": evidence["cross_worker_duplicate"]["new_count_either_zero_or_one"]}))


if __name__ == "__main__":
    main()
