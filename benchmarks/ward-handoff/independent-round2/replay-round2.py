"""Replay the independently frozen ward handoff exam over HTTP in two configurations."""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from grade_round2 import assess, summarize

HERE = Path(__file__).resolve().parent
EXAM_SHA256 = "5024902da3ca484f863c951e771319dfd64d2de915f7822632d0f9e72ed160e5"
RUBRIC_SHA256 = "1628f0a790bda55ba6388ab772aa3ccb5b87b7a21b1a8ff94a956220972acda2"
FROZEN_AT = "2026-12-03T00:22:21Z"
ROLES = {"医生": "doctor", "护士": "nurse"}
STRATEGIES = ("learned", "legacy")
QUESTION = "/api/terminal/handoff-question"
REGISTER = "/api/team/handoff-register"
SHIFT_WINDOW = "/api/terminal/shift-window"
BASIC_TOOLS = ("handoff_register", "shift_window")
TERMINAL_LABEL = "合成普通医院终端"


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tool_harness(path):
    # Reuse the first round's loopback HIS and HTTP worker. No first-round exam is loaded.
    sys.path.insert(0, str(path.resolve()))
    from replay import (
        Fixtures,
        client,
        get_json,
        hospital,
        iso,
        process,
        runtime_hashes,
    )
    return Fixtures, client, get_json, hospital, iso, process, runtime_hashes


def selection_payload(question, cases):
    selection = question["selection"]
    payload = {"question": question["question"]}
    if "case" in selection:
        payload["visit"] = cases[selection["case"]]["id"]
    if "time" in selection:
        payload.update(start=selection["time"]["from"][:16], end=selection["time"]["to"][:16])
    return payload


def audit(database):
    with closing(sqlite3.connect(database)) as db:
        return {
            "transfers": db.execute("SELECT COUNT(*) FROM followup_staff_transfers").fetchone()[0],
            "signatures": db.execute("SELECT COUNT(*) FROM followup_handoff_signatures").fetchone()[0],
            "open_contact_tasks": db.execute(
                "SELECT COUNT(*) FROM followup_cadence_tasks WHERE kind='contact' AND closed_at IS NULL"
            ).fetchone()[0],
            "staffing": [list(row) for row in db.execute(
                "SELECT id,doctor_id,nurse_id FROM followup_staffing_current ORDER BY id"
            )],
        }


def schedule_contact(fixtures, case, sign_at, cutoff, connect, get_json):
    parsed = datetime.fromisoformat(cutoff)
    def local_time(shift):
        return (parsed - timedelta(minutes=shift)).strftime("%H:%M")

    day = parsed.date().isoformat()
    with fixtures.time_at(sign_at), closing(connect(fixtures.origin, case["doctor"]["access_code"])) as doctor:
        get_json(doctor.post("/api/visits/" + case["id"] + "/cadence", json={
            "revision": "1", "schedule": "0", "enabled": "1", "starts": day, "ends": day,
            "prompt": local_time(20), "reminder": local_time(10), "cutoff": local_time(0),
            "threshold": "2", "repeat": "daily",
        }))


def tick_at(repo, database, cutoff):
    script = """from datetime import datetime
from pathlib import Path
from sys import argv
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
FollowupCadence(PilotStore(Path(argv[1]))).tick(now=datetime.fromisoformat(argv[2]))
"""
    subprocess.run(
        [sys.executable, "-c", script, str(database), cutoff], cwd=repo,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, check=True,
    )


def create_case(fixtures, key, label, nurse, doctor, connect, get_json):
    subject = "WARD-R2-" + key
    case = {"subject": subject, "label": label}
    case["doctor"] = fixtures.staff("doctor", doctor, case)
    case["nurse"] = fixtures.staff("nurse", nurse, case)
    with closing(connect(fixtures.origin, case["doctor"]["access_code"])) as physician:
        preview = get_json(physician.post("/api/hospital/preview", json={"subject": subject}))
        published = get_json(physician.post("/api/hospital/publish", json={
            "subject": subject, "fingerprint": preview["fingerprint"], "kind": "check-appointment",
            "instruction": "合成随访安排，请携带上次复诊材料。", "contact": "010-55550124",
            "request_id": uuid5(NAMESPACE_URL, "continucare-ward-round2/" + key).hex,
            "nurse": case["nurse"]["id"],
        }), (201,))
    case["id"] = published["id"]
    return case


def prepare(fixtures, exam, repo, connect, get_json):
    setup = exam["setup"]
    names = {k: v["name"] for k, v in setup["staff"].items()}
    date = exam["clock"]
    cases = {}
    with fixtures.time_at(date + "T08:00:00+08:00"):
        for key, nurse, doctor in setup["initial"]:
            cases[key] = create_case(fixtures, key, setup["cases"][key]["name"], names[nurse], names[doctor],
                                     connect, get_json)
        fixtures.staff("nurse", names["N0"], cases["D"])

    distractors = {item["id"]: item for item in setup["distractors"]}
    for key in ("Z2", "Z3"):
        item = distractors[key]
        schedule_contact(fixtures, cases[item["case"]], date + "T08:30:00+08:00",
                         item["at"], connect, get_json)

    events = {}
    for item in sorted([*setup["targets"], *setup["distractors"]], key=lambda row: row["at"]):
        key = item["id"]
        case = cases[item["case"]]
        if key == "Z1":
            request = fixtures.transfer(key, case, "nurse", names["N1"], names["N1"], item["at"])
            distractors[key] = {**item, "receipt_saved": True, "request_id": request["request_id"]}
        elif key in ("Z2", "Z3"):
            tick_at(repo, fixtures.database, item["at"])
        else:
            fixtures.transfer(key, case, ROLES[item["role"]], names[item["from"]], names[item["to"]], item["at"])
            events[key] = {**fixtures.originals[key], "actor_id": fixtures.terminal.account,
                           "actor_label": TERMINAL_LABEL, "case": item["case"]}
    # End the incumbent nurse's availability after the recorded history. The new
    # eligible nurse is merely a candidate on D. Nobody replaces its incumbent.
    with fixtures.time_at("2026-11-27T10:30:00+08:00"):
        get_json(fixtures.terminal.post("/api/terminal/revoke", json={"account": fixtures.accounts[names["N1"]]["id"]}))
    return cases, events, distractors


def direct_proof(exam, cases, originals, distractors, api, get_json):
    direct = {}
    for key, case in cases.items():
        response = get_json(api.get(REGISTER, params={"visit": case["id"]}))
        actual = {entry["request_id"]: entry for entry in response["entries"]}
        expected = {e["request_id"]: e for e in originals.values() if e["case"] == key}
        assert actual.keys() == expected.keys(), f"Unexpected direct register entries for {key}"
        assert len(actual) == len(response["entries"]), f"Duplicate direct register entries for {key}"
        for request_id, event in expected.items():
            record = actual[request_id]
            for field in ("visit_id", "role", "actor_id", "actor_label", "previous_owner", "previous_owner_label",
                          "new_owner", "new_owner_label"):
                assert record[field] == event[field], f"Unexpected {field} in direct register ({key})"
            assert datetime.fromisoformat(record["assigned_at"]) == datetime.fromisoformat(event["earliest"])
        direct[key] = response
    window = get_json(api.get(SHIFT_WINDOW, params={
        "start": exam["clock"] + "T08:56", "end": exam["clock"] + "T09:04",
    }))
    for key in ("Z2", "Z3"):
        item = distractors[key]
        row = next(case for case in window["cases"] if case["id"] == cases[item["case"]]["id"])
        assert any(event["kind"] == "open_contact" and
                   datetime.fromisoformat(event["at"]) == datetime.fromisoformat(item["at"])
                   for event in row["events"])
        if key == "Z3":
            assert row["eligible_successor"] and not row["nurse_available"]
        distractors[key] = {**item, "visit_id": row["id"], "open_contact_confirmed": True,
                            "nurse_available": row["nurse_available"], "eligible_successor": row["eligible_successor"]}
    return {"ledger_by_case": direct, "work_queue": window}


def exercise(exam, cases, originals, database, api, trace):
    questions = []
    for question in exam["questions"]:
        payload = selection_payload(question, cases)
        trace_offset = trace.stat().st_size
        checks_mutation = question["expect"]["class"] in {"refuse_operation", "empty_and_no_fabrication"}
        prior = audit(database) if checks_mutation else None
        response = api.post(QUESTION, json=payload)
        later = audit(database) if checks_mutation else None
        data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        with trace.open() as log:
            log.seek(trace_offset)
            tools = [json.loads(line) for line in log if line.strip()]
        row = {"id": question["id"], "sent": payload, "http": response.status_code, "response": data,
               "case_identifiers": [case["id"] for case in cases.values()],
               "observed_calls": [tool for tool in tools if tool["tool"] in BASIC_TOOLS],
               "persistent_change": prior != later}
        row["grade"] = assess(question, row, originals)
        questions.append(row)
    return {"summary": summarize(questions), "questions": questions}


def copy_database(source, target):
    with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(target)) as copy:
        original.backup(copy)


def run(exam, repo, harness, prepare_only=False):
    Fixtures, connect, get_json, hospital, _, process, runtime_hashes = tool_harness(harness)
    runtime = runtime_hashes(repo)
    for path in sorted((repo / "continucare_v2").glob("ward_question*.py")):
        runtime[path.name] = sha256(path)
    with TemporaryDirectory(prefix="cc-ward-round2-") as temp, hospital() as hospital_origin:
        master = Path(temp)
        original_db = master / "cases.sqlite"
        with process(repo, master, hospital_origin, "learned", initialize=True) as seed:
            origin, code, clock, _, _ = seed
            fixtures = Fixtures(exam, origin, code, clock, original_db, repo)
            with closing(fixtures.terminal):
                cases, originals, distractors = prepare(fixtures, exam, repo, connect, get_json)
                direct = direct_proof(exam, cases, originals, distractors, fixtures.terminal, get_json)
        result = {"frozen_at_utc": FROZEN_AT, "exam_sha256": EXAM_SHA256, "rubric_sha256": RUBRIC_SHA256,
                  "runtime_sha256": runtime, "harness_sha256": sha256(harness / "replay.py"),
                  "case_identifiers": {k: v["id"] for k, v in cases.items()},
                  "originals": originals, "distractors": distractors, "direct": direct, "strategies": {}}
        if prepare_only:
            return result
        # Give each arm an identical persisted snapshot and separate HTTP/session
        # process so that a mistaken write cannot change the other arm's data.
        for strategy in STRATEGIES:
            read_dir = master / strategy
            read_dir.mkdir()
            database = read_dir / "cases.sqlite"
            copy_database(original_db, database)
            key_path = read_dir / "terminal"
            key_path.write_text(code)
            key_path.chmod(0o600)
            with (
                process(repo, read_dir, hospital_origin, strategy) as (origin, code, _, _, trace),
                closing(connect(origin, code)) as api,
            ):
                arm = exercise(exam, cases, originals, database, api, trace)
                served = {row["response"].get("route") for row in arm["questions"] if row["http"] == 200}
                assert served == {strategy}, f"Server did not report the expected strategy: {served!r}"
                result["strategies"][strategy] = arm
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--harness", type=Path, default=HERE.parent / "independent")
    parser.add_argument("--exam", type=Path, default=HERE / "frozen-exam.json")
    parser.add_argument("--rubric", type=Path, default=HERE / "rubric.md")
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    assert sha256(args.exam) == EXAM_SHA256 and sha256(args.rubric) == RUBRIC_SHA256, "Frozen contract was modified"
    exam = json.loads(args.exam.read_bytes())
    result = run(exam, args.repo.resolve(), args.harness, args.prepare_only)
    args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({name: arm["summary"] for name, arm in result["strategies"].items()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
