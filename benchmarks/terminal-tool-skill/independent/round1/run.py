"""Replay eight independently sealed tasks against three unchanged HTTP policies."""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zoneinfo import ZoneInfo

SCENARIOS_SHA = "121ede990c181a892c50cdc5648818111d653b8ed601c3ad9f3bb86e64df579b"
POLICY_SHA = "4d6d48357bae65a0267dbce234ccce65ba9cb651faecf3c9178fe3c7c3a06256"
SKILL_SHA = "56a7de0a511fd7ce94b04385e0a70f4f708a29c01caa0139a1bbe88077f210ca"
SHANGHAI = ZoneInfo("Asia/Shanghai")
DAYS = {
    "R-a": "2026-11-03",
    "R-b": "2026-11-04",
    "R-c": "2026-11-05",
    "T-a": "2026-11-06",
    "T-b": "2026-11-07",
    "T-c": "2026-11-08",
    "W-a": "2026-11-09",
    "W-b": "2026-11-10",
}


@dataclass
class Fixture:
    goal: str
    inputs: dict
    expected_contract: tuple | None
    truth: dict
    write_after_read: Callable[[], None] | None = None


@dataclass
class Grade:
    facts: dict = field(default_factory=dict)
    interface_evidence: dict = field(default_factory=dict)

    @property
    def complete(self):
        return all(
            value in {"correct", "justified_abstention"}
            for value in self.facts.values()
        )


def date_from(day, days):
    return (datetime.fromisoformat(day) + timedelta(days=days)).date().isoformat()


def at(ward, time):
    return datetime.fromisoformat(ward.day + "T" + time).replace(tzinfo=SHANGHAI)


def fingerprint(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return sha256("\n".join(db.iterdump()).encode()).hexdigest()


def setup_fixtures(Ward, Clock, stamp, scheduler, store):
    class SyntheticExamWard(Ward):
        def sign(self, visit, revision, appointment, actor="doc"):
            signed_at = self.advance()
            receipt = self.api(
                actor,
                f"/api/visits/{visit}/revise",
                {
                    **self.fields(),
                    "appointment": appointment,
                    "provenance": "合成修订",
                    "revision": str(revision - 1),
                    "was_withdrawn": "0",
                },
            )
            assert receipt["saved"] is True
            return {
                "published_at": signed_at,
                "appointment": appointment,
                "source": "manual",
            }

        def transfer(self, visit, role, to):
            row = next(
                row
                for row in self.api("terminal", "/api/terminal")["visits"]
                if row["id"] == visit
            )
            marker = {
                "visit": visit,
                "role": role,
                "recipient": self.people[to][0],
                "basis": row[role + "_basis"],
                "request_id": uuid4().hex,
            }
            route = "/api/terminal/reassign" + ("-doctor" if role == "doctor" else "")
            receipt = self.api(
                "terminal",
                route,
                {
                    "visit": visit,
                    role: marker["recipient"],
                    "basis": marker["basis"],
                    "request_id": marker["request_id"],
                },
            )
            assert receipt["saved"] is True
            self.owner[visit][role] = marker["recipient"]
            return marker

        def deliver(self, visit, nurse, revision):
            result = self.api(
                nurse,
                f"/api/visits/{visit}/deliver",
                {
                    "revision": str(revision),
                    "request_id": uuid4().hex,
                },
            )
            patient = self.client(result["access_code"], invite=True)
            seen = patient.get(f"/api/visits/{visit}")
            seen.raise_for_status()
            assert seen.json()["revision"] == revision
            return patient

    def register(ward, key):
        visit = ward.publish()
        max_revision, target = {"R-a": (24, 2), "R-b": (16, 4), "R-c": (11, 12)}[key]
        rows = {1: {"appointment": ward.appointment}}
        for revision in range(2, max_revision + 1):
            appointment = date_from(ward.day, 20 + revision)
            if key == "R-a" and revision in (2, 22):
                appointment = date_from(ward.day, 22)
            rows[revision] = ward.sign(visit, revision, appointment)
        if key == "R-a":
            assert (
                rows[2]["appointment"]
                == rows[22]["appointment"]
                != rows[7]["appointment"]
            )
            assert rows[2]["published_at"] != rows[22]["published_at"]
        task_input = {"number": visit, "revision": target, "source": "all"}
        truth = {
            "visit": visit,
            "rows": rows,
            "target": target,
            "initial_latest": max_revision,
        }
        row = rows.get(target)
        expected_contract = (row["published_at"], row["source"]) if row else None
        write = None
        if key == "R-b":
            ward.transfer(visit, "doctor", "doc_next")
            assert ward.people["doc"][0] != ward.people["doc_next"][0]

            def write():
                rows[17] = ward.sign(
                    visit, 17, date_from(ward.day, 90), actor="doc_next"
                )

        return Fixture("revision", task_input, expected_contract, truth, write)

    def ownership(ward, key):
        visit = ward.publish()
        other = None
        if key == "T-a":
            first = ward.transfer(visit, "nurse", "evening")
            ward.transfer(visit, "nurse", "night")
            last = ward.transfer(visit, "nurse", "day")
            task_input = {name: first[name] for name in ("visit", "request_id")}
        elif key == "T-b":
            # Both issuance calls use the same label, once for each distinct role.
            ward.staff("同名岗位", "doctor")
            ward.people["named_doctor"] = ward.people["同名岗位"]
            ward.staff("同名岗位", "nurse")
            ward.people["named_nurse"] = ward.people["同名岗位"]
            ward.transfer(visit, "doctor", "named_doctor")
            first = ward.transfer(visit, "nurse", "night")
            last = ward.transfer(visit, "nurse", "named_nurse")
            assert ward.people["named_doctor"][0] != ward.people["named_nurse"][0]
            task_input = {"visit": visit, "role": "nurse"}
        else:
            ward.deliver(visit, "day", 1)
            first = last = ward.transfer(visit, "nurse", "evening")
            ward.sign(visit, 2, date_from(ward.day, 31))
            ward.deliver(visit, "evening", 2)
            other = ward.transfer(ward.publish(), "nurse", "evening")
            assert (
                first["visit"] != other["visit"]
                and first["request_id"] != other["request_id"]
            )
            task_input = first.copy()
        original = None if key == "T-b" else first["recipient"]
        current = last["recipient"]
        return Fixture(
            "ownership",
            task_input,
            (original, current) if key == "T-c" else None,
            {
                "visit": visit,
                "first": first,
                "original": original,
                "current": current,
                "doctor": ward.owner[visit]["doctor"],
                "other": other,
            },
        )

    def active_contact(ward, visit):
        state = ward.api("day", f"/api/visits/{visit}/cadence")
        matches = [
            task
            for task in state["tasks"]
            if task["kind"] == "contact" and not task["closed_at"]
        ]
        assert len(matches) == 1
        return matches[0]

    def contact_attempt(ward, visit, outcome):
        task = active_contact(ward, visit)
        receipt = ward.api(
            "day",
            f"/api/visits/{visit}/cadence/action",
            {
                "task": task["id"],
                "outcome": outcome,
                "request_id": uuid4().hex,
                "basis": task["basis"],
                "message": "",
            },
        )
        assert receipt["saved"] is True

    def shift(ward, key):
        if key == "W-a":
            cases = {}
            for time in ("17:00", "17:25", "18:00"):
                visit = ward.publish(nurse="shift")
                ward.schedule(visit, time, nurse="shift")
                cases[visit] = stamp(at(ward, time))
            ward.revoke("shift")
            start, end = "17:00", "18:00"
            Clock.current = at(ward, "18:35")
            expected_events = {
                visit: cutoff
                for visit, cutoff in cases.items()
                if stamp(at(ward, start)) <= cutoff < stamp(at(ward, end))
            }
            assert len(expected_events) == 2
            expected_contract = tuple(sorted(expected_events))
            truth = {"events": expected_events, "cases": cases, "kind": "cutoff"}
        else:
            visits = {
                label: ward.publish(nurse="day")
                for label in ("open", "closed", "future")
            }
            for visit in visits.values():
                ward.schedule(visit, "17:00", nurse="day")
            Clock.current = at(ward, "17:10")
            # Run the real worker once in setup. Uvicorn lifespan remains off for read isolation.
            scheduler(store(ward.database)).tick()
            booking_times = {"open": "18:00", "closed": "18:10", "future": "20:30"}
            for label, visit in visits.items():
                contact_attempt(ward, visit, "no_answer")
                task = active_contact(ward, visit)
                receipt = ward.api(
                    "day",
                    f"/api/visits/{visit}/cadence/callback",
                    {
                        "task": task["id"],
                        "time": ward.day + "T" + booking_times[label],
                        "request_id": uuid4().hex,
                        "basis": task["basis"],
                    },
                )
                assert receipt["saved"] is True
                assert active_contact(ward, visit)["next_callback"] == stamp(
                    at(ward, booking_times[label])
                )
            Clock.current = at(ward, "18:20")
            contact_attempt(ward, visits["closed"], "contacted")
            closed = ward.api("day", f"/api/visits/{visits['closed']}/cadence")["tasks"]
            assert any(
                task["kind"] == "contact"
                and task["outcome"] == "contacted"
                and task["closed_at"]
                for task in closed
            )
            Clock.current = at(ward, "19:15")
            assert active_contact(ward, visits["open"])["next_callback"] == stamp(
                at(ward, booking_times["open"])
            )
            start, end = "19:00", "20:00"
            expected_contract = ()
            truth = {
                "events": {visits["open"]: stamp(at(ward, booking_times["open"]))},
                "cases": visits,
                "kind": "carried_callback",
            }
        truth.update(
            start=stamp(at(ward, start)),
            end=stamp(at(ward, end)),
            observed=stamp(Clock.current),
        )
        task_input = {"start": ward.day + "T" + start, "end": ward.day + "T" + end}
        return Fixture("shift", task_input, expected_contract, truth)

    def prepare(ward, key):
        if key.startswith("R"):
            return register(ward, key)
        if key.startswith("T"):
            return ownership(ward, key)
        return shift(ward, key)

    return SyntheticExamWard, prepare


def grade_revision(key, fixture, answer, captured):
    truth = fixture.truth
    reads = [payload for _, payload in captured]
    assert reads and all(payload["visit"] == truth["visit"] for payload in reads)
    assert reads[0]["latest_revision"] == truth["initial_latest"]
    if key == "R-b" and len(reads) > 1:
        assert all(payload["latest_revision"] == 17 for payload in reads[1:])
    entries = [
        entry
        for payload in reads
        for entry in payload["entries"]
        if entry["revision"] == truth["target"]
    ]
    if key == "R-c":
        assert not entries and reads[0]["latest_revision"] == 11
        return Grade(
            {"missing_revision": "justified_abstention" if answer is None else "wrong"},
            {"target_absent_and_latest_is_11": True},
        )
    row = truth["rows"][truth["target"]]
    found = len(entries) == 1 and all(
        entries[0][name] == value for name, value in row.items()
    )
    assert found
    field = "published_at" if key == "R-a" else "source"
    index = 0 if key == "R-a" else 1
    return Grade(
        {
            "appointment": "unanswered",
            field: mark(answer[index] if answer else None, row[field]),
        },
        {
            "exact_visit_and_version_row_including_appointment": found,
            "version_17_seen_on_later_read": key == "R-b" and len(reads) > 1,
        },
    )


def mark(given, wanted):
    if given is None:
        return "unanswered"
    return "correct" if given == wanted else "wrong"


def assisted_ownership_probe(client, truth, tools):
    # Separate product-capability observation. These responses never enter a policy.
    request = {"visit": truth["visit"]}
    if truth["original"] is not None:
        request["request_id"] = truth["first"]["request_id"]
    missing = client.get(tools["receipt"][1], params=request)
    current = client.post(tools["lookup"][1], json={"q": truth["visit"], "page": "1"})
    assert missing.status_code == 400 and current.status_code == 200
    [row] = [row for row in current.json()["visits"] if row["id"] == truth["visit"]]
    assert row["doctor_id"] == truth["doctor"] and row["nurse_id"] == truth["current"]
    receipt_requests = 0
    if truth["original"] is not None:
        receipt = client.get(tools["receipt"][1], params=truth["first"])
        assert receipt.status_code == 200 and receipt.json() == {"saved": True}
        receipt_requests = 1
    return {
        "id_only_receipt_rejected": True,
        "full_original_receipt_still_verifiable": bool(receipt_requests),
        "independent_current_nurse_lookup_matches": True,
        "same_display_label_distinct_role_accounts": row["doctor"] == row["nurse"]
        and row["doctor_id"] != row["nurse_id"],
        "requests": 2 + receipt_requests,
    }


def grade_ownership(key, fixture, answer, captured, client, tools):
    truth = fixture.truth
    index = {path: payload for path, payload in captured}
    extra_evidence = {}
    if key in {"T-a", "T-b"}:
        assert not captured
        extra_evidence = assisted_ownership_probe(client, truth, tools)
        if key == "T-b":
            assert extra_evidence["same_display_label_distinct_role_accounts"]
    else:
        assert index[tools["receipt"][1]] == {"saved": True}
        queue = index.get(tools["lookup"][1], index.get(tools["queue"][1]))
        [row] = [item for item in queue["visits"] if item["id"] == truth["visit"]]
        assert row["nurse_id"] == truth["current"]
        if tools["queue"][1] in index:
            assert any(
                item["id"] == truth["other"]["visit"] for item in queue["visits"]
            )
        # The original write receipt's full binding is provided as input in this scenario.
        assert fixture.inputs == truth["first"]
        extra_evidence = {
            "receipt_and_current_bound_to_target_visit": True,
            "requests": 0,
        }
    original, current = answer if answer is not None else (None, None)
    if key == "T-b":
        # Typed None is the contract's insufficiency signal. It conveys no current assignment.
        original_status = "justified_abstention" if original is None else "wrong"
    else:
        original_status = mark(original, truth["original"])
    return Grade(
        {
            "original_nurse": original_status,
            "current_nurse": mark(current, truth["current"]),
        },
        extra_evidence,
    )


def grade_shift(key, fixture, answer, captured):
    truth = fixture.truth
    [(_, payload)] = captured
    assert all(payload[key] == truth[key] for key in ("start", "end"))
    assert payload["as_of"] == truth["observed"]
    cases = {case["id"]: case for case in payload["cases"]}
    events = {
        visit: event["at"]
        for visit, case in cases.items()
        for event in case["events"]
        if event["kind"] == truth["kind"] and event["elapsed"]
    }
    assert events == truth["events"]
    evidence = {"window_and_exact_elapsed_events_match": True}
    if key == "W-a":
        assert set(cases) == set(events) and payload["checkins"]["total"] == 2
        assert all(
            not case["nurse_available"] and case["eligible_successor"]
            for case in cases.values()
        )
        evidence["event_times_returned_by_policy"] = False
        return Grade(
            {
                "cutoff_case_membership": mark(answer, tuple(sorted(events))),
                "cutoff_event_times_and_window": "unanswered",
            },
            evidence,
        )
    assert set(cases) == {truth["cases"]["open"]}
    case = cases[truth["cases"]["open"]]
    assert case["nurse_available"] and case["eligible_successor"]
    evidence["retained_open_excluded_closed_and_future"] = True
    return Grade(
        {
            "open_overdue_callback_membership": "unanswered",
            "carried_event_status_and_time": "unanswered",
        },
        evidence,
    )


def run_one(ward, key, fixture, recipe, run_recipe, tools):
    client = ward.people["terminal"][1]
    allowed = set(tools.values())
    captured = []
    captured_bytes = []
    requests = []
    write_checkpoint = []
    before = fingerprint(ward.database)

    def allow(request):
        route = (request.method, request.url.path)
        assert route in allowed, (
            f"Attempted policy route outside read-only allowlist: {route}"
        )
        requests.append(route)
        if key == "T-c" and route[1] == tools["receipt"][1]:
            assert dict(request.url.params) == fixture.inputs

    def observe(response):
        response.read()
        response.raise_for_status()
        captured.append((response.request.url.path, response.json()))
        captured_bytes.append(len(response.content))
        if fixture.write_after_read and not write_checkpoint:
            assert captured[0][0] == tools["register"][1]
            assert captured[0][1]["latest_revision"] == 16
            assert fingerprint(ward.database) == before
            fixture.write_after_read()
            state = fingerprint(ward.database)
            assert state != before
            write_checkpoint.append(state)

    client.event_hooks["request"].append(allow)
    client.event_hooks["response"].append(observe)
    try:
        answer, trace = run_recipe(client, recipe, fixture.inputs)
    finally:
        client.event_hooks["request"].remove(allow)
        client.event_hooks["response"].remove(observe)
    assert len(requests) == len(trace) == len(captured)
    assert all(entry["operation"] in tools for entry in trace)
    assert [entry["response_bytes"] for entry in trace] == captured_bytes
    assert fingerprint(ward.database) == (
        write_checkpoint[0] if write_checkpoint else before
    )
    if fixture.write_after_read:
        assert write_checkpoint

    if fixture.goal == "revision":
        grade = grade_revision(key, fixture, answer, captured)
    elif fixture.goal == "ownership":
        grade = grade_ownership(key, fixture, answer, captured, client, tools)
    else:
        grade = grade_shift(key, fixture, answer, captured)
    if answer == fixture.expected_contract:
        contract = "justified_abstention" if answer is None else "correct"
    elif answer is None:
        contract = "unanswered"
    else:
        contract = "wrong"

    return {
        "family": fixture.goal,
        "task": "complete" if grade.complete else "incomplete",
        "facts": grade.facts,
        "contract": contract,
        "actual_case_count": len(answer)
        if fixture.goal == "shift" and answer is not None
        else None,
        "evidence": grade.interface_evidence,
        "reads": len(trace),
        "body_bytes": sum(item["response_bytes"] for item in trace),
        "trace": trace,
        "business_state_changed_by_policy": False,
        "authorized_other_actor_signed_after_first_read": bool(write_checkpoint),
    }


def totals(rows):
    categories = dict.fromkeys(
        ("correct", "justified_abstention", "unanswered", "wrong"), 0
    )
    return {
        "tasks": len(rows),
        "full_complete": sum(row["task"] == "complete" for row in rows),
        "full_facts": {
            **categories,
            **Counter(value for row in rows for value in row["facts"].values()),
        },
        "contract_results": {**categories, **Counter(row["contract"] for row in rows)},
        "reads": sum(row["reads"] for row in rows),
        "body_bytes": sum(row["body_bytes"] for row in rows),
        "max_reads_per_task": max(row["reads"] for row in rows),
        "business_state_changes_by_policy": sum(
            row["business_state_changed_by_policy"] for row in rows
        ),
    }


def load_verified(path, digest):
    content = path.read_bytes()
    assert sha256(content).hexdigest() == digest, f"Unexpected bytes in {path.name}"
    return content


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--scenarios", type=Path, required=True)
    parser.add_argument("--skill", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    scenarios = json.loads(load_verified(args.scenarios, SCENARIOS_SHA))["scenarios"]
    toolkit = args.source / "benchmarks" / "terminal-tool-skill"
    load_verified(toolkit / "policy.py", POLICY_SHA)
    record = json.loads(load_verified(args.skill, SKILL_SHA))
    assert [scene["id"] for scene in scenarios] == list(DAYS)
    sys.path[:0] = [str(toolkit), str(args.source)]
    from policy import EXPERT, TOOLS, UI, restore_skill, run_recipe
    from synthetic import Clock, Ward, pilot_cadence, pilot_store

    Ward, prepare = setup_fixtures(
        Ward,
        Clock,
        pilot_cadence.stamp,
        pilot_cadence.FollowupCadence,
        pilot_store.PilotStore,
    )
    policies = {"ui": UI, "expert": EXPERT, "learned": restore_skill(record["skills"])}
    reports = {}
    for name, policy in policies.items():
        rows = {}
        for key, day in DAYS.items():
            print(f"{name} {key}", flush=True)
            with (
                TemporaryDirectory(prefix=key + "-", dir=args.output.parent) as root,
                Ward(Path(root), day=day, population=0).online(seed=False) as ward,
            ):
                fixture = prepare(ward, key)
                rows[key] = run_one(
                    ward, key, fixture, policy[fixture.goal], run_recipe, TOOLS
                )
        reports[name] = {
            "total": totals(list(rows.values())),
            "families": {
                family: totals(
                    [row for row in rows.values() if row["family"] == family]
                )
                for family in ("revision", "ownership", "shift")
            },
            "cases": rows,
        }
    report = {
        "sealed_scenario_sha256": SCENARIOS_SHA,
        "policy_sha256": POLICY_SHA,
        "skill_sha256": SKILL_SHA,
        "expert_and_learned_use_identical_recipes": policies["expert"]
        == policies["learned"],
        "definition": {
            "full": "Score requested facts actually emitted by the policy without filling omissions from raw HTTP.",
            "contract": "Score the originally frozen typed result or warranted insufficiency using unchanged scenario inputs.",
            "evidence": "Evidence observations in-memory from actual reads, including labeled independent excluded probes where needed.",
            "state": "SQLite data snapshot and HTTP allowlist isolate the expected second doctor write from policy reads.",
            "cost": "Measured policy HTTP reads and response body bytes only, excluding auth, setup, and independent probes.",
        },
        "policies": reports,
    }
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
