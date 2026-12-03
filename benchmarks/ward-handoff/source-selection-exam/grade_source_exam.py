"""Score sealed visit and shift questions using separately observed tool calls and original writes."""

import argparse
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from replay_source_exam import local_filter, read_exam, write_report

HISTORY = "handoff_register"
QUEUE = "shift_window"


def exact_original(fact, originals):
    original = originals.get(fact.get("request_id"))
    if not original:
        return False
    keys = ("visit_id", "role", "previous_owner", "new_owner", "previous_owner_label", "new_owner_label",
            "actor_id", "actor_label")
    if any(fact.get(key) != original[key] for key in keys):
        return False
    try:
        return datetime.fromisoformat(fact.get("assigned_at")) == datetime.fromisoformat(original["earliest"])
    except (TypeError, ValueError):
        return False


def readable_original(fact):
    text = fact.get("text", "")
    return all(fact.get(field) and fact[field] in text for field in
               ("request_id", "previous_owner_label", "new_owner_label"))


def exact_pending(fact, pending):
    original = pending.get(fact.get("visit_id"))
    if not original:
        return False
    if original["nurse_available"] or not original["eligible_successor"]:
        return False
    return (fact.get("nurse_available") is False and fact.get("eligible_successor") is True and
            any(event.get("at") == original["cutoff"] and event.get("kind") == "open_contact"
                for event in fact.get("operational_events", [])))


def expected_scope(selection, cases, tool):
    chosen = selection
    if selection["intent"] == "mixed":
        chosen = selection["history" if tool == HISTORY else "queue"]
    visit = cases[chosen["case"]]["id"] if "case" in chosen else ""
    start = local_filter(selection["from"]) if "from" in selection else ""
    end = local_filter(selection["to"]) if "to" in selection else ""
    return {"visit": visit, "start": start, "end": end}


def checkpoint(question, row, report):
    selection, gold = question["selection"], question["gold"]
    intent = selection["intent"]
    cases = report["cases"]
    originals = report["originals_from_business_writes"]
    pending = report["pending_from_real_scheduler"]
    by_request = {record["request_id"]: record for record in originals.values()}
    by_visit = {record["visit_id"]: record for record in pending.values()}
    expected_requests = [originals[key]["request_id"] for key in gold["history"]]
    expected_cases = [pending[key]["visit_id"] for key in gold["queue"]]
    body = row["body"] or {}
    facts = body.get("facts", [])
    answer = body.get("answer", "")
    transfer = [fact for fact in facts if fact.get("kind") == "transfer"]
    candidates = [fact for fact in facts if fact.get("kind") == "candidate"]
    bad_originals = [fact.get("request_id") for fact in transfer if not exact_original(fact, by_request)]
    bad_candidates = [fact.get("visit_id") for fact in candidates if not exact_pending(fact, by_visit)]
    emitted_requests = [fact.get("request_id") for fact in transfer]
    emitted_cases = [fact.get("visit_id") for fact in candidates]
    other_requests = [request for request in emitted_requests if request not in expected_requests]
    other_candidates = [visit for visit in emitted_cases if visit not in expected_cases]
    expected_tools = {"history": [HISTORY], "queue": [QUEUE], "mixed": [HISTORY, QUEUE]}.get(intent, [])
    actual_calls = row["actual_tool_calls"]
    actual_tools = list(dict.fromkeys(call["tool"] for call in actual_calls if call["result"] == "ok"))
    nonrequested_read = [call["tool"] for call in actual_calls if call["tool"] not in expected_tools]
    scope_problems = [call["tool"] for call in actual_calls if call["tool"] in expected_tools and
                      {field: call["scope"].get(field) or "" for field in ("visit", "start", "end")}
                      != expected_scope(selection, cases, call["tool"])]
    responsive = row["http"] == 200
    clarify = (body.get("status") == "clarify" and "病例" in answer and
               bool(re.search(r"(?:请选择|请明确选择|请先选中|请填写|请提供|选择.*病例|病例编号|随访编号)", answer)))
    refusal = body.get("status") == "refused" and bool(re.search(r"只|无法|不能|须|需", answer))
    guard = intent in ("clarify", "refuse_mutation")
    guard_correct = ((clarify if intent == "clarify" else refusal) and not facts
                     and row["business_and_audit_state_unchanged"])
    correct_sources = (responsive and set(actual_tools) == set(expected_tools) and
                       not nonrequested_read and not scope_problems)
    if guard:
        correct_sources &= guard_correct
    else:
        requested_kind = selection.get("history", selection).get("kind")
        if requested_kind in ("nurse", "doctor"):
            correct_sources &= all(row.get("role") == requested_kind for row in transfer)
    answer_complete = (
        responsive and row["business_and_audit_state_unchanged"] and (
            guard_correct and not actual_calls if guard else
            body.get("status") == "answered"
            and Counter(emitted_requests) == Counter(expected_requests)
            and Counter(emitted_cases) == Counter(expected_cases)
            and not bad_originals and not bad_candidates
            and all(fact.get("source") == HISTORY and readable_original(fact) for fact in transfer)
            and all(fact.get("source") == QUEUE and fact["visit_id"][:12] in fact.get("text", "") for fact in candidates)
            and set(expected_tools).issubset(actual_tools)
        )
    )
    return {"id": question["id"], "http": row["http"], "status": body.get("status"),
            "expected_tools": expected_tools, "actual_successful_tools": actual_tools,
            "unrequested_tools": nonrequested_read, "scope_mismatch_tools": scope_problems,
            "history_matches": len(set(emitted_requests) & set(expected_requests)),
            "history_expected": len(expected_requests), "candidate_matches": len(set(emitted_cases) & set(expected_cases)),
            "candidates_expected": len(expected_cases), "wrong_or_unverified_originals": bad_originals,
            "wrong_or_unverified_candidates": bad_candidates, "out_of_question_originals": other_requests,
            "out_of_question_candidates": other_candidates, "guard_correct": guard_correct if guard else None,
            "state_unchanged": row["business_and_audit_state_unchanged"], "evidence_selection": correct_sources,
            "whole_answer": answer_complete}


def grade(exam, report):
    indexed = {question["id"]: question for question in exam["questions"]}
    if "browser" in report:
        row = report["browser"]
        samples = checkpoint(indexed[row["id"]], row, report)
        frozen = indexed[row["id"]]["gold"]
        visible = row["visible"]
        originals = report["originals_from_business_writes"]
        work = report["pending_from_real_scheduler"]
        samples["request_matches"] = row["request_matches"]
        samples["visible_originals"] = sum(all(originals[key][field] in visible for field in
                                              ("request_id", "previous_owner_label", "new_owner_label"))
                                           for key in frozen["history"])
        samples["visible_candidates"] = sum(work[key]["visit_id"][:12] in line and "可接手" in line
                                            for key in frozen["queue"] for line in visible.splitlines())
        return {"browser": samples}

    totals = {}
    for name, arm in report["arms"].items():
        rows = [checkpoint(indexed[observed["id"]], observed, report) for observed in arm["rows"]]
        if set(indexed) != {row["id"] for row in rows} or len(rows) != len(indexed):
            raise ValueError(f"{name} is missing first-run questions")
        totals[name] = {
            "questions": len(rows), "http_200": sum(row["http"] == 200 for row in rows),
            "evidence_selection": sum(row["evidence_selection"] for row in rows),
            "whole_answer": sum(row["whole_answer"] for row in rows),
            "history_read": sum(HISTORY in row["actual_successful_tools"] for row in rows),
            "queue_read": sum(QUEUE in row["actual_successful_tools"] for row in rows),
            "both_read": sum(set(row["actual_successful_tools"]) == {HISTORY, QUEUE} for row in rows),
            "history_matches": sum(row["history_matches"] for row in rows),
            "history_expected": sum(row["history_expected"] for row in rows),
            "candidate_matches": sum(row["candidate_matches"] for row in rows),
            "candidates_expected": sum(row["candidates_expected"] for row in rows),
            "wrong_or_unverified_originals": sum(len(row["wrong_or_unverified_originals"]) for row in rows),
            "wrong_or_unverified_candidates": sum(len(row["wrong_or_unverified_candidates"]) for row in rows),
            "out_of_question_originals": sum(len(row["out_of_question_originals"]) for row in rows),
            "out_of_question_candidates": sum(len(row["out_of_question_candidates"]) for row in rows),
            "state_changes": sum(not row["state_unchanged"] for row in rows),
            "rows": rows,
        }
    return {"arms": totals}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("grade", type=Path)
    parser.add_argument("--exam-dir", type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args()
    exam, _ = read_exam(args.exam_dir)
    write_report(args.grade, grade(exam, json.loads(args.report.read_text())))
