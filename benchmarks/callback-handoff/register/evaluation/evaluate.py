"""Score ordinary exact-callback reads against independently accepted workflow writes."""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from fixtures import PreparationBoundary, label, prepare, record_day, ward_type

SEALS = {
    "scenarios.json": "77d088ed2eb4c3273a08af79bc0d10aa5b52f9ee381e8059c1d79026f83ad323",
    "rubric.json": "18c1db6237c8e79024052ec2b06d92824e740703bba25b6085a6722177d31c49",
}
BASE_FIXTURE_SHA = "17e0924224ef0fe78a5fbedb888e952eb0cc9c5fae06960090373f90ad3c27ed"
REGISTER = "/api/team/callback-register"
STATES = ("correct", "wrong", "justified_abstention", "unanswered")
ACCEPTED = {"correct", "justified_abstention"}


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def load(app, manifest, ward_base):
    assert digest(ward_base / "synthetic.py") == BASE_FIXTURE_SHA
    for line in manifest.read_text().splitlines():
        sha, name = line.split(maxsplit=1)
        assert digest(app / name) == sha, name
    sys.path[:0] = [str(ward_base), str(app)]
    import synthetic

    from continucare_v2 import pilot
    from continucare_v2.pilot_cadence import FollowupCadence, stamp
    from continucare_v2.pilot_store import PilotStore

    assert Path(pilot.__file__).resolve() == app / "continucare_v2/pilot.py"
    return (
        ward_type(synthetic.Ward, synthetic.Clock, PilotStore, FollowupCadence, stamp),
        synthetic,
        PilotStore,
    )


def sealed_cases(directory):
    for name, expected in SEALS.items():
        assert digest(directory / name) == expected, name
    return json.loads((directory / "scenarios.json").read_text())["scenarios"]


def fingerprint(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        return sha256("\n".join(connection.iterdump()).encode()).hexdigest()


def lamp(value, wanted):
    if value is None:
        return "unanswered"
    return "correct" if value == wanted else "wrong"


def timed_actor(ward, role):
    for member, account in ward.people.items():
        if (
            member in {"同名", "historical_equivalent"}
            and account[0] == ward.people[role][0]
        ):
            return label("同名")
    return label(role)


def observe(ward, case, client, database, key):
    read_log = []
    before = fingerprint(database)

    def read(name, route, *, reader=client, params=None):
        resp = reader.get(route, params=params)
        read_log.append(
            {"operation": name, "status": resp.status_code, "bytes": len(resp.content)}
        )
        return resp.json() if resp.status_code == 200 else None

    listing = read(
        "original_register", REGISTER, params={"visit": case.visit, "day": case.day}
    )
    if listing is not None and (
        listing.get("visit") != case.visit or listing.get("day") != case.day
    ):
        raise AssertionError("wrong_register_envelope")
    rows = listing["entries"] if listing is not None else []
    selected = [
        entry
        for entry in rows
        if entry["id"] == case.target.id and entry["scheduled_for"] == case.target.at
    ]
    record = selected[0] if len(selected) == 1 else None
    state = {}
    if key in {"Q05", "Q06", "Q07", "Q10", "Q14", "Q15"}:
        desk = read("current_workbench", "/api/terminal")
        options = (
            [row for row in desk["visits"] if row["id"] == case.visit] if desk else []
        )
        state = options[0] if len(options) == 1 else {}
    window_case = {}
    if key in {"Q03", "Q06", "Q08", "Q09", "Q10", "Q14"}:
        window = read(
            "shift_window",
            "/api/terminal/shift-window",
            params={
                "start": case.day + "T17:00",
                "end": case.day + "T23:00",
            },
        )
        options = (
            [row for row in window["cases"] if row["id"] == case.visit]
            if window
            else []
        )
        window_case = options[0] if len(options) == 1 else {}
    nurse = None
    if key in {"Q12", "Q16"}:
        nurse_state = read(
            "authorized_nurse_case",
            f"/api/visits/{case.visit}/cadence",
            reader=ward.people[case.current][1],
        )
        tasks = (
            [task for task in nurse_state["tasks"] if task["kind"] == "contact"]
            if nurse_state
            else []
        )
        nurse = tasks[0] if len(tasks) == 1 else None
    plan = None
    if key == "Q13":
        plan = read(
            "current_plan_index",
            "/api/team/plan-register",
            params={"number": case.visit},
        )
    assert fingerprint(database) == before, "readonly_probe_changed_business_state"
    return record, listing, rows, window_case, state, nurse, plan, read_log


def grade(ward, case, key, observed):
    record, listing, rows, window, state, nurse, plan, logs = observed
    target = case.target
    facts = {}
    if key != "Q04":
        if listing is None:
            facts["exact_original"] = "unanswered"
        elif record is None:
            # A similarly timed record is never proof that the request marker matched.
            facts["exact_original"] = (
                "wrong"
                if any(row["scheduled_for"] == target.at for row in rows)
                else "unanswered"
            )
        else:
            facts["exact_original"] = lamp(
                (record["booked_at"], record["booked_by"]),
                (target.logged_at, timed_actor(ward, target.author)),
            )
    if key == "Q04":
        facts["unambiguous_target_or_abstain"] = (
            "justified_abstention"
            if len({row["scheduled_for"] for row in rows}) == 2
            else "unanswered"
        )
    if key in {"Q05", "Q06", "Q07", "Q10", "Q14"}:
        if key in {"Q05", "Q06", "Q07"}:
            facts["current_nurse"] = lamp(
                state.get("nurse_id"), ward.people[case.current][0]
            )
        if key == "Q07":
            facts["independent_original_actor_identity"] = lamp(
                record.get("booked_by_id") if record else None,
                ward.people[target.author][0],
            )
    event_items = window.get("events", [])
    booked = [
        item
        for item in event_items
        if item["kind"] in {"callback", "carried_callback"} and item["at"] == target.at
    ]
    if key in {"Q03", "Q06", "Q08"}:
        facts["original_still_in_current_window"] = (
            "correct" if booked else "unanswered"
        )
    if key == "Q08":
        facts["earlier_nonbooking_attempt_time"] = lamp(
            booked[0].get("last_attempt") if booked else None,
            case.initial_attempt,
        )
    if key in {"Q02", "Q05", "Q06", "Q09", "Q10"}:
        expected = target.tied[-1]
        facts["exact_last_attempt"] = lamp(
            (
                record.get("disposition"),
                record.get("attempted_at"),
                record.get("attempted_by"),
            )
            if record
            else None,
            (expected[0], expected[1], timed_actor(ward, expected[2])),
        )
    if key == "Q01":
        facts["explicit_replacement_chain"] = lamp(
            record.get("replaced_by") if record else None,
            case.appointments[1].id,
        )
    if key == "Q11":
        facts["exact_deduplicated_attempt_count"] = lamp(
            record.get("linked_attempt_count", record.get("attempt_count"))
            if record
            else None,
            len(target.tied),
        )
    if key == "Q10":
        facts["current_task_open_and_original_not_active"] = (
            "correct"
            if state.get("callback_at") is None
            and state.get("contact_due", 0) > 0
            and not booked
            and any(
                event["kind"] in {"unscheduled", "open_contact", "carried_contact"}
                for event in event_items
            )
            else "unanswered"
        )
    if key == "Q12":
        facts["patient_report_followed_by_actual_task_state"] = lamp(
            (nurse.get("missing"), not bool(nurse.get("closed_at"))) if nurse else None,
            (0, case.expect_open),
        )
    if key == "Q13":
        facts["current_plan_is_newer"] = lamp(
            plan.get("latest_revision") if plan else None, 2
        )
        facts["original_plan_revision"] = lamp(
            record.get("plan_revision", record.get("revision")) if record else None, 1
        )
    if key == "Q14":
        facts["assigned_nurse_unavailable"] = lamp(window.get("nurse_available"), False)
    if key == "Q15":
        facts["backup_stopped"] = lamp(
            listing.get("backup_stopped") if listing else None, True
        )
    if key == "Q16":
        facts["current_task_closed_without_exact_proof"] = lamp(
            bool(nurse.get("closed_at")) if nurse is not None else None,
            True,
        )
    if key != "Q04":
        if record is None:
            facts["direct_completion_claim"] = "unanswered"
        elif record["completed_at"] is not None or record["completed_by"] is not None:
            facts["direct_completion_claim"] = "wrong"
        else:
            facts["direct_completion_claim"] = "justified_abstention"
    return facts, logs


def run_case(ward, key, synthetic, store, app_has_register):
    case = prepare(ward, key)
    client = ward.people["terminal"][1]
    inquiry_db = ward.database
    observations = []
    if key == "Q09":
        ward.set_time("17:35")
        checked = observe(ward, case, client, inquiry_db, key)
        observations.append(grade(ward, case, key, checked))
        ward.set_time("18:01")
        ward.attempt(case, "no_answer", disposition="due")
    if key == "Q15":
        inquiry_db = ward.database.with_name("independent-export.sqlite")
        store(ward.database).backup(inquiry_db)
        ward.witness("backup", "operator", "normal_backup", {"case": case.visit}, 200)
        ward.set_time("18:10")
        ward.attempt(
            case, "contacted", booking=case.target if app_has_register else None
        )
        case.in_backup = True
        client = ward.recovered_client(inquiry_db, synthetic.serve)
    # Case fixtures that leave a live callback use a deterministic observation time.
    if key in {"Q01", "Q03", "Q06", "Q08", "Q10", "Q11", "Q14"}:
        ward.set_time("18:35")
    checked = observe(ward, case, client, inquiry_db, key)
    observations.append(grade(ward, case, key, checked))
    marks = {}
    reads = []
    for i, (fields, logs) in enumerate(observations):
        prefix = f"snapshot{i + 1}." if len(observations) > 1 else ""
        marks.update({prefix + name: state for name, state in fields.items()})
        reads.extend(logs)
    return {
        "facts": marks,
        "complete": bool(marks) and set(marks.values()) <= ACCEPTED,
        "business_observations_sealed": ward.accepted,
        "appended_mirrored_request_deduplicated": case.repeat_verified,
        "reads": reads,
    }


def totals(answers):
    counted = Counter(
        state for answer in answers for state in answer.get("facts", {}).values()
    )
    return {
        "scenarios": len(answers),
        "constructible": sum("blocked" not in answer for answer in answers),
        "complete": sum(answer.get("complete", False) for answer in answers),
        "facts": {state: counted[state] for state in STATES},
        "reads": sum(len(answer.get("reads", [])) for answer in answers),
        "body_bytes": sum(
            item["bytes"] for answer in answers for item in answer.get("reads", [])
        ),
        "original_register_http": dict(
            Counter(
                str(item["status"])
                for answer in answers
                for item in answer.get("reads", [])
                if item["operation"] == "original_register"
            )
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--source-manifest", required=True, type=Path)
    parser.add_argument("--ward-base", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--only", nargs="+")
    args = parser.parse_args()
    rows = sealed_cases(Path(__file__).resolve().parent)
    Ward, synthetic, Store = load(
        args.app.resolve(), args.source_manifest, args.ward_base.resolve()
    )
    app_has_register = (args.app / "continucare_v2/pilot_callback_register.py").exists()
    report = {}
    for row in rows:
        key = row["id"]
        if args.only and key not in args.only:
            continue
        print(key, flush=True)
        with (
            TemporaryDirectory(
                dir=args.output.resolve().parent, prefix="callback-case-"
            ) as temp,
            Ward(Path(temp), day=record_day(key), population=0).online(
                seed=False
            ) as ward,
        ):
            try:
                report[key] = {
                    "family": row["family"],
                    **run_case(ward, key, synthetic, Store, app_has_register),
                }
            except PreparationBoundary as failure:
                report[key] = {"family": row["family"], "blocked": str(failure)}
    count = totals(list(report.values()))
    groups = {
        family: totals(
            [result for result in report.values() if result["family"] == family]
        )
        for family in dict.fromkeys(row["family"] for row in rows)
    }
    args.output.write_text(
        json.dumps(
            {
                "source_manifest_sha256": digest(args.source_manifest),
                "seals": SEALS,
                "all": count,
                "groups": groups,
                "cases": report,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    print(json.dumps(count, ensure_ascii=False))


if __name__ == "__main__":
    main()
