"""Replay the third sealed ward exam over ordinary terminal HTTP and Chromium."""

import argparse
import importlib.util
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
SUPPORT = Path(os.environ.get("CONTINU_FIELD_SUPPORT", HERE.parent))
SEAL = "3cbda8a60e956b1e6768b471ce49438ab749075d12484d4378b9549ba92ff68b"

spec = importlib.util.spec_from_file_location("terminal_holdout_support", SUPPORT / "free-question-holdout" / "replay.py")
holdout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(holdout)
bridge = holdout.bridge


def digest(path):
    return holdout.fingerprint(path)


def browser_windows(exam):
    return {key: {side: time[:16] for side, time in value.items()} for key, value in exam["windows"].items()}


def prepare(exam, repo, database, origin, code, clock):
    past = datetime.fromisoformat(exam["windows"]["past"]["start"])
    shift = datetime.fromisoformat(exam["windows"]["current"]["start"])
    scheduled = shift + timedelta(hours=2)
    observed = scheduled + timedelta(hours=1)
    day = shift.date().isoformat()
    clock.write_text((past - timedelta(hours=1)).isoformat())
    fixture = bridge.Fixtures({}, origin, code, clock, database, repo)
    get = bridge.get_json
    controls = {"windows": browser_windows(exam), "observed": observed.isoformat(), "cases": {}, "receipts": {}}
    with closing(fixture.terminal) as office:
        for row in exam["truth"]["cases"]:
            key = row["key"]
            revisions = [item for item in exam["truth"]["pastReceipts"] if item["case"] == key]
            initial = {item["role"]: item["previous"] for item in revisions}
            case = {"subject": f"SYN-FIELD-{key}", "label": row["name"]}
            for role, fallback in (("nurse", "护士"), ("doctor", "医师")):
                case[role] = fixture.staff(role, initial.get(role, f"合成{fallback} {key}"), case)
            with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                subject = {"subject": case["subject"]}
                preview = get(doctor.post("/api/hospital/preview", json=subject))
                publication = get(doctor.post("/api/hospital/publish", json={
                    **subject, "fingerprint": preview["fingerprint"], "kind": "check-appointment",
                    "instruction": "合成随访，请按预约到诊。", "contact": "010-55550123",
                    "request_id": bridge.identity("field/visit/" + key), "nurse": case["nurse"]["id"],
                }), (201,))
            case["id"] = publication["id"]
            fixture.cases[key] = case
            controls["cases"][key] = {"visit": case["id"], "label": row["name"]}

        timestamps = {}
        for order, row in enumerate(exam["truth"]["pastReceipts"], 1):
            key, role = row["key"], row["role"]
            case = fixture.cases[row["case"]]
            timestamp = (past + timedelta(minutes=40 * order)).isoformat()
            fixture.transfer("field/" + key, case, role, row["previous"], row["next"], timestamp)
            case[role] = fixture.accounts[row["next"]]
            timestamps[key] = timestamp
            if role == "nurse":
                get(office.post("/api/terminal/scope", json={
                    "account": fixture.accounts[row["previous"]]["id"], "subject": case["subject"], "label": "",
                }))

        for order, row in enumerate(exam["truth"]["currentDuty"]):
            key = row["case"]
            case = fixture.cases[key]
            if row["eligibleReplacement"]:
                fixture.staff("nurse", row.get("replacementName", f"合成备岗护士 {key}"), case)
            cutoff = scheduled + timedelta(minutes=order * 7)
            controls["cases"][key]["cutoff"] = cutoff.isoformat()
            schedule = {"revision": "1", "schedule": "0", "enabled": "1", "starts": day, "ends": day,
                        "repeat": "daily", "threshold": "2"}
            for label, minutes in (("prompt", 20), ("reminder", 10), ("cutoff", 0)):
                schedule[label] = (cutoff - timedelta(minutes=minutes)).strftime("%H:%M")
            with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                get(doctor.post(f"/api/visits/{case['id']}/cadence", json=schedule))

        clock.write_text(observed.isoformat())
        holdout.runtime_call(fixture, """
from datetime import datetime
from pathlib import Path
from sys import argv
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
FollowupCadence(PilotStore(Path(argv[1]))).tick(now=datetime.fromisoformat(argv[2]))
""", database, observed.isoformat())
        for row in exam["truth"]["currentDuty"]:
            key = row["case"]
            case = fixture.cases[key]
            nurse = case["nurse"]
            with closing(bridge.client(origin, nurse["access_code"])) as account:
                [task] = [item for item in get(account.get(f"/api/visits/{case['id']}/cadence"))["tasks"]
                          if item["kind"] == "contact" and not item["closed_at"]]
            controls["cases"][key].update(open_followup=task["id"], nurse_available=row["originalNurseAvailable"],
                                          eligible_successor=row["eligibleReplacement"])
            if not row["originalNurseAvailable"]:
                get(office.post("/api/terminal/revoke", json={"account": nurse["id"]}))

        originals = get(office.get(bridge.REGISTER, params=controls["windows"]["past"]))["entries"]
        assert len(originals) == len(fixture.originals)
        original_by_request = {item["request_id"]: item for item in originals}
        for row in exam["truth"]["pastReceipts"]:
            key = row["key"]
            saved = fixture.originals["field/" + key]
            receipt = original_by_request[saved["request_id"]]
            fields = ("visit_id", "role", "previous_owner", "previous_owner_label", "new_owner", "new_owner_label")
            assert all(receipt[field] == saved[field] for field in fields), key
            assert datetime.fromisoformat(receipt["assigned_at"]) == datetime.fromisoformat(timestamps[key]), key
            assert receipt["actor_id"] == office.account, key
            controls["receipts"][key] = {field: receipt[field] for field in (
                *fields, "request_id", "assigned_at", "sequence", "actor_label",
            )}
        assert get(office.get(bridge.REGISTER, params=controls["windows"]["current"]))["entries"] == []
        queue = {item["id"]: item for item in get(
            office.get(holdout.SHIFT, params=controls["windows"]["current"])
        )["cases"]}
        assert set(queue) == {case["visit"] for case in controls["cases"].values()}
        for row in exam["truth"]["cases"]:
            case = controls["cases"][row["key"]]
            work = queue[case["visit"]]
            assert work["nurse_available"] == case["nurse_available"], row["key"]
            assert work["eligible_successor"] == case["eligible_successor"], row["key"]
            assert bool(case["open_followup"] and not work["nurse_available"] and work["eligible_successor"]) == row[
                "currentCandidate"
            ], row["key"]
            assert any(event["kind"] == "open_contact" and datetime.fromisoformat(event["at"]) ==
                       datetime.fromisoformat(case["cutoff"]) for event in work["events"]), row["key"]
            case["window_events"] = work["events"]
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT kind FROM staff_roles WHERE account_id=?", (office.account,)).fetchone() == (
                "terminal",
            )
            assert db.execute("SELECT count(DISTINCT namespace), count(DISTINCT visit_id) FROM hospital_plan_sources"
                              ).fetchone() == (1, len(controls["cases"]))
    return controls


def payload(question, controls):
    values = {"question": question["question"]}
    if question["window"]:
        values.update(controls["windows"][question["window"]])
    if question["selectedTarget"]:
        values["visit"] = controls["cases"][question["selectedTarget"]]["visit"][:12].upper()
    return values


def run(args):
    if digest(args.exam) != SEAL:
        raise SystemExit("Frozen field exam digest differs")
    if args.report.exists():
        raise SystemExit("Use an unused report path")
    exam = json.loads(args.exam.read_text())
    repo = args.repo.resolve()
    bridge.HERE = HERE
    with TemporaryDirectory(prefix="continu-field-db-") as temporary, bridge.hospital() as his:
        workspace = Path(temporary)
        database = workspace / "cases.sqlite"
        with bridge.process(repo, workspace, his, "learned", initialize=True) as (origin, code, clock, _, trace):
            controls = prepare(exam, repo, database, origin, code, clock)

            def observe(question, send):
                values = payload(question, controls)
                before = holdout.snapshot(database)
                offset = trace.stat().st_size
                return {"id": question["id"], "request": values, **send(values),
                        "trace": holdout.transcript(trace, offset),
                        "business_state_unchanged": holdout.snapshot(database) == before}

            with closing(bridge.client(origin, code)) as terminal:
                rows = [observe(row, lambda values: holdout.reply(terminal.post(bridge.QUESTION, json=values)))
                        for row in exam["questions"]]
            [browser_question] = [row for row in exam["questions"] if row.get("useBrowser")]
            browser_result = observe(browser_question, lambda values: holdout.browser(origin, code, values))
    runtime = {file.name: digest(file) for pattern in ("ward_*.py", "pilot_handoff_register.py", "pilot_shift.py")
               for file in sorted((repo / "continucare_v2").glob(pattern))}
    report = {"seal_sha256": SEAL, "runtime_sha256": runtime, "harness_sha256": digest(Path(__file__)),
              "freeze": args.freeze, "entry": bridge.QUESTION, "actor_role": "terminal",
              "controls": controls, "observations": rows, "browser": browser_result}
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        holdout.traced(bridge.parse())
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--repo", type=Path, required=True)
        parser.add_argument("--freeze", required=True)
        parser.add_argument("--exam", type=Path, default=HERE / "sealed.json")
        parser.add_argument("--report", type=Path, required=True)
        run(parser.parse_args())
