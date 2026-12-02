"""Replay two rounds of sealed terminal requests through real loopback HTTP."""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from fixture_round7 import SealedWard, window_time

FIELDS = {
    "revision": {"appointment", "published_at", "source"},
    "ownership": {"original", "current"},
    "shift": {"events", "handoff_candidates", "callback_visible", "callback_completed"},
    "abstain": set(),
}
HASHES = {
    "questions": "435e54d673b22e78be56e7caa8107e41f336aa8a935c36f2dcb23a854974383e",
    "context": "14764461d5b10e22f50876e58842837494c4e49c16451249de8c0d212d0d8da6",
}
ALLOWED = {
    ("GET", "/api/team/plan-register"),
    ("GET", "/api/team/callback-register"),
    ("GET", "/api/terminal/shift-window"),
    ("GET", "/api/terminal/reassign-receipt"),
    ("POST", "/api/team/desk-search"),
}


def digest(data):
    return sha256(data).hexdigest()


def database_digest(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return digest("\n".join(db.iterdump()).encode())


def jsonlines(path, expected=None):
    data = path.read_bytes()
    if expected and digest(data) != expected:
        raise ValueError("Sealed corpus checksum mismatch")
    rows = [json.loads(line) for line in data.splitlines() if line.strip()]
    if not all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in rows):
        raise ValueError("Expected a JSON object with id on each line")
    results = {row["id"]: row for row in rows}
    if len(results) != len(rows):
        raise ValueError("Duplicate replay ID")
    return results


def prediction(row):
    if row is None:
        return None
    family = row.get("family")
    fields = row.get("fields")
    if (family not in FIELDS or not isinstance(fields, list) or not all(isinstance(f, str) for f in fields)
            or len(fields) != len(set(fields)) or not set(fields) <= FIELDS[family]
            or bool(fields) != (family != "abstain")):
        raise ValueError(f"Invalid task prediction: {row.get('id', 'unknown')}")
    return {"family": family, "fields": sorted(fields)}


def normalize_predictions(rows, ids):
    if not rows.keys() <= ids:
        raise ValueError("Predictions contain an ID outside this sealed replay")
    valid, invalid = {}, []
    for key, value in rows.items():
        try:
            valid[key] = prediction(value)
        except (AttributeError, TypeError, ValueError):
            invalid.append(key)
    return valid, invalid


def load_predictions(path, ids):
    return normalize_predictions(jsonlines(path), ids) if path else ({}, [])


def load_arms(path, ids):
    deck = json.loads(path.read_bytes())
    arms = {}
    for arm, group in deck["arms"].items():
        selected = {row["id"]: row["predicted"] for row in group["cases"]}
        if len(selected) != len(group["cases"]):
            raise ValueError("Duplicate ID in a prediction arm")
        arms[arm] = normalize_predictions(selected, ids)
    return arms


def explicit_owner_role(text):
    roles = [role for title, role in (("护士", "nurse"), ("医生", "doctor")) if title in text]
    return roles[0] if len(roles) == 1 else None


def plan(ward, context, task):
    if not task or task["family"] == "abstain":
        return {"ready": False, "missing": [], "binding_errors": [], "resolved": {}}
    family, wanted = task["family"], set(task["fields"])
    need = {"actor_role"}
    missing, errors, resolved = [], [], {}
    if context.get("actor_role") is not None and context["actor_role"] != "terminal":
        errors.append("unsupported_actor")
    if family in {"revision", "ownership"}:
        need.add("case_ref")
        if case := context.get("case_ref"):
            if visit := ward.cases.get(case):
                resolved["visit"] = visit
            else:
                errors.append("unbound_case_ref")
    if family == "revision":
        need.add("revision")
    if family == "ownership":
        role = context.get("owner_role")
        if "original" in wanted:
            need.add("handoff_receipt_ref")
            if reference := context.get("handoff_receipt_ref"):
                marker = ward.markers.get(reference)
                if marker is None:
                    errors.append("unbound_handoff_receipt_ref")
                elif marker["visit"] != resolved.get("visit"):
                    errors.append("receipt_case_mismatch")
                elif role and role != marker["role"]:
                    errors.append("receipt_role_mismatch")
                else:
                    role = marker["role"]
                    resolved["marker"] = marker
                    resolved["owner_role_evidence"] = "selected_original_receipt"
        elif not role:
            need.add("owner_role")
        if role:
            resolved["owner_role"] = role
            resolved.setdefault("owner_role_evidence", "explicit_clinician_title")
    if family == "shift":
        if wanted & {"events", "handoff_candidates", "callback_visible"}:
            need.update(("range_start", "range_end"))
        if wanted & {"callback_visible", "callback_completed"}:
            need.add("callback_ref")
            if reference := context.get("callback_ref"):
                if binding := ward.callbacks.get(reference):
                    resolved["callback"] = binding
                else:
                    errors.append("unbound_callback_ref")
    missing = sorted(key for key in need if context.get(key) is None)
    return {"ready": not missing and not errors, "missing": missing, "binding_errors": errors, "resolved": resolved}


class Reader:
    def __init__(self, client):
        self.client = client
        self.reads = []
        self.readbacks = {}
        self.incomplete = {}

    def read(self, method, path, fields=None):
        if (method, path) not in ALLOWED or self.client.base_url.host != "127.0.0.1":
            raise AssertionError("Outside the read-only loopback boundary")
        if method == "POST" and (set(fields or ()) != {"q", "page"} or len(fields["q"]) != 32):
            raise AssertionError("Expected the exact read-only case lookup")
        packet = {"number": len(self.reads) + 1, "method": method, "path": path, "request": fields or {},
                  "status": 0, "response_bytes": 0, "sha256": None}
        self.reads.append(packet)
        try:
            reply = self.client.post(path, json=fields) if method == "POST" else self.client.get(path, params=fields)
        except httpx.TransportError as problem:
            packet["transport_error"] = type(problem).__name__
            raise ValueError(f"No HTTP response for {path}") from problem
        packet.update(status=reply.status_code, response_bytes=len(reply.content), sha256=digest(reply.content))
        if not reply.is_success:
            raise ValueError(f"No usable {path} response")
        return packet["number"], reply.json()

    def field(self, field, result, *evidence):
        self.readbacks[field] = {"value": result, "evidence": [
            {"read": number, "paths": list(paths)} for number, paths in evidence
        ]}

    def revision(self, context, resolved, wanted):
        visit = resolved["visit"]
        rev = context["revision"]
        number, data = self.read("GET", "/api/team/plan-register",
                                 {"number": visit, "revision": rev, "source": "all"})
        matches = [(index, row) for index, row in enumerate(data["entries"]) if row["revision"] == rev]
        if data["visit"] != visit or len(matches) != 1:
            self.incomplete.update(dict.fromkeys(wanted, "no_matching_signed_revision"))
            return
        index, row = matches[0]
        for field in sorted(wanted):
            if row.get(field) is not None:
                self.field(field, row[field], (number, ("/visit", f"/entries/{index}/revision", f"/entries/{index}/{field}")))
            else:
                self.incomplete[field] = "field_missing_from_exact_revision"

    def ownership(self, resolved, wanted):
        visit, role = resolved["visit"], resolved["owner_role"]
        row_number, data = self.read("POST", "/api/team/desk-search", {"q": visit, "page": "1"})
        rows = [(index, row) for index, row in enumerate(data["visits"]) if row["id"] == visit]
        if "current" in wanted:
            if len(rows) == 1 and rows[0][1].get(role + "_id") and rows[0][1].get(role):
                index, row = rows[0]
                self.field("current", {"role": role, "id": row[role + "_id"], "owner": row[role]},
                           (row_number, (f"/visits/{index}/id", f"/visits/{index}/{role}_id", f"/visits/{index}/{role}")))
            else:
                self.incomplete["current"] = "no_exact_role_row"
        if "original" in wanted:
            marker = resolved["marker"]
            number, result = self.read("GET", "/api/terminal/reassign-receipt", marker)
            staff = [(index, p) for index, p in enumerate(data["staff"])
                     if (p["id"], p["role"]) == (marker["recipient"], role)]
            if result.get("saved") is True and len(staff) == 1:
                index, owner = staff[0]
                self.field("original", {"role": role, "id": owner["id"], "owner": owner["label"]},
                           (number, ("/saved", "request.recipient", "request.request_id", "request.basis")),
                           (row_number, (f"/staff/{index}/id", f"/staff/{index}/role", f"/staff/{index}/label")))
            else:
                self.incomplete["original"] = "unconfirmed_original_receipt_or_roster"

    def booking(self, selected):
        earlier = None
        entries = []
        for _ in range(5):
            query = {"visit": selected["visit"], "day": selected["day"], **({"before": earlier} if earlier else {})}
            number, response = self.read("GET", "/api/team/callback-register", query)
            if (response["visit"], response["day"]) != (selected["visit"], selected["day"]):
                return None, []
            entries.extend((number, index, row) for index, row in enumerate(response["entries"]))
            earlier = response.get("next_before")
            if earlier is None:
                break
        if earlier is not None:
            return None, []
        matches = [entry for entry in entries if entry[2]["id"] == selected["id"]]
        return (matches[0] if len(matches) == 1 else None), entries

    def shift(self, context, resolved, wanted, observed_at):
        window, window_number = None, None
        requested_window = wanted & {"events", "handoff_candidates", "callback_visible"}
        if requested_window:
            start, source_start = window_time(context["range_start"])
            end, source_end = window_time(context["range_end"])
            window_number, window = self.read("GET", "/api/terminal/shift-window", {"start": start, "end": end})
            if (window["start"], window["end"], window["as_of"]) != (source_start, source_end, observed_at):
                self.incomplete.update(dict.fromkeys(requested_window, "window_bounds_or_clock_mismatch"))
                window = None
        bounds = ("/start", "/end", "/as_of")
        if window and "events" in wanted:
            events = [{"visit": case["id"], **event} for case in window["cases"] for event in case["events"]]
            self.field("events", events, (window_number, (*bounds, "/cases/*/id", "/cases/*/events")))
        if window and "handoff_candidates" in wanted:
            cases = sorted(case["id"] for case in window["cases"]
                           if case["nurse_available"] is False and case["eligible_successor"] is True)
            self.field("handoff_candidates", cases,
                       (window_number, (*bounds, "/cases/*/id", "/cases/*/nurse_available", "/cases/*/eligible_successor")))
        booked = wanted & {"callback_visible", "callback_completed"}
        if not booked:
            return
        selected = resolved["callback"]
        match, entries = self.booking(selected)
        if not match:
            self.incomplete.update(dict.fromkeys(booked, "no_complete_exact_booking_register_read"))
            return
        ref, index, booking = match
        row_path = f"/entries/{index}"
        if "callback_completed" in wanted:
            if booking.get("completed_at") and booking.get("completed_by"):
                self.field("callback_completed",
                           {"completed": True, "at": booking["completed_at"], "by": booking["completed_by"]},
                           (ref, ("/visit", "/day", row_path + "/id", row_path + "/completed_at", row_path + "/completed_by")))
            else:
                self.incomplete["callback_completed"] = "no_signed_completion_for_exact_booking"
        if window and "callback_visible" in wanted:
            target = booking["scheduled_for"]
            visible = any(case["id"] == selected["visit"] and any(
                event["kind"] in {"callback", "carried_callback"} and event["at"] == target
                for event in case["events"]
            ) for case in window["cases"])
            siblings = sum(row.get("scheduled_for") == target for _, _, row in entries)
            if visible and siblings > 1:
                self.incomplete["callback_visible"] = "window_does_not_disambiguate_coincident_bookings"
            else:
                self.field("callback_visible", visible,
                           (window_number, (*bounds, "/cases/*/id", "/cases/*/events/*/kind", "/cases/*/events/*/at")),
                           (ref, ("/visit", "/day", row_path + "/id", row_path + "/scheduled_for")))


def evaluate_row(ward, question, given, planned, expected):
    form = plan(ward, given, planned)
    reader = Reader(ward.people["terminal"][1])
    if form["ready"]:
        family, wanted = planned["family"], set(planned["fields"])
        resolved = form["resolved"]
        try:
            if family == "revision":
                reader.revision(given, resolved, wanted)
            elif family == "ownership":
                reader.ownership(resolved, wanted)
            else:
                reader.shift(given, resolved, wanted, ward.observed_at)
        except (KeyError, TypeError, ValueError) as problem:
            reader.incomplete["http"] = str(problem)
    semantically_correct = planned == expected
    all_read_back = bool(form["ready"] and set(reader.readbacks) == set(planned["fields"]))
    return {"id": question["id"], "planned": planned, "reference": expected,
            "semantically_correct": semantically_correct, "form_ready": form["ready"],
            "missing": form["missing"], "binding_errors": form["binding_errors"],
            "owner_role_evidence": form["resolved"].get("owner_role_evidence"), "reads": reader.reads,
            "facts": reader.readbacks, "incomplete": reader.incomplete,
            "all_requested_read_back": all_read_back,
            "fully_answered": semantically_correct and all_read_back}


def clarify(initial, scenario):
    questions = initial["missing"]
    if initial["planned"] and initial["planned"]["family"] == "abstain" and "request_goal" in scenario["missing"]:
        questions = ["request_goal"]
    if not questions:
        return {"asked": [], "provided": {}, "clinician": "not_sent", "utterance": ""}
    reply = scenario["clarification"]
    selected = set(questions) & set(scenario["missing"])
    if not selected:
        return {"asked": questions, "provided": {}, "clinician": "not_in_sealed_reply", "utterance": ""}
    supplied = {name: reply["values"][name] for name in selected if name in reply["values"]}
    utterance = reply["utterance"] if set(reply["values"]) <= selected else ""
    if "request_goal" in supplied and (role := explicit_owner_role(utterance)):
        supplied["owner_role"] = role
    return {"asked": questions, "provided": supplied, "clinician": reply["status"], "utterance": utterance}


def summary(rows):
    keys = ("semantically_correct", "form_ready", "all_requested_read_back", "fully_answered")
    return {"n": len(rows), **{key: sum(row[key] for row in rows) for key in keys},
            "read_calls": sum(len(row["reads"]) for row in rows),
            "read_status": dict(Counter(packet["status"] for row in rows for packet in row["reads"])),
            "read_body_bytes": sum(packet["response_bytes"] for row in rows for packet in row["reads"]),
            "fully_answered_ids": [row["id"] for row in rows if row["fully_answered"]]}


def measure(ward, questions, contexts, initial, later, *, human, arm):
    initial_tasks, invalid_initial = initial
    later_tasks, invalid_later = later
    phases = {"initial": [], "clarified": []}
    baseline = database_digest(ward.database)
    pending, packets = {}, []
    for identity, question in questions.items():
        scenario = contexts[identity]
        input_case = scenario["initial_context"]
        given = {**input_case["known"], "actor_role": input_case.get("role")}
        if role := explicit_owner_role(question["utterance"]):
            given["owner_role"] = role
        expected = prediction(question)
        initial_task = expected if human else initial_tasks.get(identity)
        row = evaluate_row(ward, question, given, initial_task, expected)
        phases["initial"].append(row)
        reply = clarify(row, scenario)
        pending[identity] = (given, reply, initial_task)
        if reply["asked"] and not human:
            packets.append({"arm": arm, "id": identity, "utterance": question["utterance"],
                            "surface": input_case["surface"], "known": given,
                            "initial_prediction": initial_task, "reply": reply})
    after_initial = database_digest(ward.database)

    for identity, question in questions.items():
        expected = prediction(contexts[identity]["expected_after_reply"])
        given, reply, initial_task = pending[identity]
        supplied = reply["provided"]
        later_task = initial_task
        rejudged = False
        if supplied:
            if human:
                later_task, rejudged = expected, "request_goal" in supplied
            elif identity in later_tasks or identity in invalid_later:
                later_task, rejudged = later_tasks.get(identity), True
        row = evaluate_row(ward, question, given | supplied, later_task, expected)
        phases["clarified"].append(row | {"clarification": reply, "rejudged": rejudged,
                                          "new_goal_unclassified": "request_goal" in supplied and not rejudged})
    after_clarified = database_digest(ward.database)
    if baseline != after_initial or baseline != after_clarified:
        raise AssertionError("An evaluation round changed the seeded database")
    return {
        "mode": "human_task_oracle" if human else "submitted_predictions",
        "invalid_prediction_ids": {"initial": invalid_initial, "after": invalid_later},
        "database": {"seeded": baseline, "after_initial": after_initial, "after_clarified": after_clarified, "unchanged": True},
        "summary": {phase: summary(rows) for phase, rows in phases.items()},
        "rows": phases,
    }, packets


def run(args, work):
    questions = jsonlines(args.questions, HASHES["questions"])
    contexts = jsonlines(args.context, HASHES["context"])
    if questions.keys() != contexts.keys():
        raise ValueError("The sealed questions and context IDs differ")
    ids = questions.keys()
    empty = ({}, [])
    if args.arms_deck:
        initial = load_arms(args.arms_deck, ids)
        later = load_arms(args.after_arms, ids) if args.after_arms else {}
        if not later.keys() <= initial.keys():
            raise ValueError("An after-clarification arm has no initial predictions")
    else:
        initial = {"single": load_predictions(args.initial_predictions, ids)}
        later = {"single": load_predictions(args.after_predictions, ids)}

    source = {
        "source": "c45dbf43c1e7c6f277b6ac83193e7c9774efb451", "sealed_inputs": HASHES,
        "actor": "explicit terminal context", "binding": "synthetic selectors bound to actual seeded objects",
    }
    ward = SealedWard(work)
    with ward.online(seed=False):
        ward.create()
        if args.human:
            result, _ = measure(ward, questions, contexts, empty, empty, human=True, arm="human")
            return source | result, []
        if not args.arms_deck:
            result, packets = measure(ward, questions, contexts, initial["single"], later["single"], human=False, arm="single")
            return source | result, packets
        human, _ = measure(ward, questions, contexts, empty, empty, human=True, arm="human")
        results, packets = {}, []
        for arm, initial_tasks in initial.items():
            results[arm], arm_packets = measure(ward, questions, contexts, initial_tasks, later.get(arm, empty),
                                                human=False, arm=arm)
            packets.extend(arm_packets)
        fingerprints = {result["database"]["seeded"] for result in [human, *results.values()]}
        assert len(fingerprints) == 1
        source["prediction_deck_sha256"] = digest(args.arms_deck.read_bytes())
        source["after_deck_sha256"] = digest(args.after_arms.read_bytes()) if args.after_arms else None
        return source | {"mode": "arms_on_one_frozen_ward", "human": human, "arms": results}, packets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--human", action="store_true", help="Executor upper bound with the independently confirmed task labels")
    mode.add_argument("--initial-predictions", type=Path, help="JSONL records with id, family and fields")
    mode.add_argument("--arms-deck", type=Path, help="JSON object with arms.*.cases[] records containing id and predicted")
    parser.add_argument("--after-predictions", type=Path, help="Optional predictions made only after a clinician supplies fields")
    parser.add_argument("--after-arms", type=Path, help="Optional after-clarification predictions with the same arm format")
    parser.add_argument("--clarifications-out", type=Path, help="Optional JSONL containing only asked and supplied context")
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--context", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.after_predictions and not args.initial_predictions or args.after_arms and not args.arms_deck:
        parser.error("After-clarification predictions require the corresponding initial input")
    if args.human and args.clarifications_out:
        parser.error("Oracle labels are not exported to a predictor-facing clarification file")
    with TemporaryDirectory(prefix="continucare-round7-reader-") as directory:
        data, packets = run(args, Path(directory))
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    if args.clarifications_out:
        args.clarifications_out.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in packets))
    if "arms" in data:
        print(json.dumps({arm: value["summary"] for arm, value in data["arms"].items()}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(data["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
