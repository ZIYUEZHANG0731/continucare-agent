"""Verify action-specific recovery, approval, feedback and pause on six synthetic HTTP visits."""

import argparse
import json
import os
import sqlite3
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import httpx

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.answer_resolution import ACTION_REVIEW, RELATION, VERDICTS
from continucare_v2.handoff_review import Planner
from continucare_v2.patient_timeline import PatientTimeline
from continucare_v2.pilot_store import PilotStore
from continucare_v2.preparation_semantics import INTENTS, INTERPRET
from continucare_v2.reply_recovery import NEXT
from continucare_v2.store import WorkflowError
from continucare_v2.tool_learning import ACTION_RULE

from .roster_burst import seed
from .timeline_live import REVIEW, MeteredPlanner, login, serve

# Each tuple is (document, requested operation, different operation on the recent page).
CASES = (
    ("身份证", "带", "上传"), ("转诊单", "上传", "携带"), ("出院小结", "打印", "交"),
    ("病历本", "带", "上传"), ("申请表", "打印", "携带"), ("医保卡", "带", "上传"),
)
TOPICS = ("identity", "referral", "discharge", "chart", "form", "insurance")
ACTIONS = {"带": "carry", "携带": "carry", "上传": "upload", "打印": "print", "交": "supply"}
STATES = ("observing", "candidate", "verified", "active", "paused", "paused")
PHASES = ("manual", "manual", "manual", "transfer", "counterexample", "after_pause")


class Failed(Exception):
    """Only static failure codes may be included in a report."""


def require(ok, code):
    if not ok:
        raise Failed(code)


class Reader:
    """Allow only the exact coded projection of this synthetic visit, independently of extraction."""

    def __init__(self, model: Planner):
        self.model = model
        self.index = 0
        self.calls: list[tuple[str, str]] = []
        self.rejected = 0

    def inputs(self) -> dict:
        subject = TOPICS[self.index]
        _, wanted, recent = CASES[self.index]
        words = [["visit", "mine", "still", "need", ACTIONS[wanted], subject, "question"]]
        replies = [
            [{"topics": [], "signals": [], "concepts": ["logistics"]}],
            [{"topics": [subject], "signals": ["bring"], "concepts": ["visit", "request", ACTIONS[recent], subject]}],
            [{"topics": [subject], "signals": ["bring", "current"],
              "concepts": ["current", "visit", "request", ACTIONS[wanted], subject]}],
        ]
        data = {"intent": "requirements", "document_match": "full", "requested": [subject], "question": words}
        return {"intent": {"documents": [subject], "clauses": words},
                "recent": {**data, "replies": replies[:2]}, "combined": {**data, "replies": replies}}

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        expected = self.inputs()
        if prompt == INTERPRET and observations == expected["intent"]:
            phase, key, allowed = "intent", "intent", INTENTS
        elif prompt == NEXT and observations == expected["recent"]:
            phase, key, allowed = "action", "action", ("earlier", "task", "document", "finish")
        elif prompt == ACTION_REVIEW and observations == {
            **expected["recent"], "requested_actions": [ACTIONS[CASES[self.index][1]]],
            "reply_actions": [[], [ACTIONS[CASES[self.index][2]]]],
        }:
            phase, key, allowed = "recent", "decision", VERDICTS
        elif prompt == RELATION and observations == expected["combined"]:
            phase, key, allowed = "combined", "decision", VERDICTS
        else:
            self.rejected += 1
            raise ValueError("unexpected synthetic model input")
        pos = len(self.calls)
        if pos >= 26:  # six first reads + three manual rereads + five joint reviews
            self.rejected += 1
            raise ValueError("synthetic review budget exhausted")
        self.calls.append((phase, "unavailable"))
        deadline = monotonic() + timeout
        reply = self.model.complete_json(prompt, observations, timeout=timeout)
        if (monotonic() >= deadline or not isinstance(reply, dict) or set(reply) != {key}
                or not isinstance(choice := reply[key], str) or choice not in allowed):
            raise ValueError("invalid model response")
        self.calls[pos] = (phase, choice)
        return reply


def originals(store, patient, visit, doctor, nurse, author, case):
    document, wanted, recent = case
    texts = [f"这次复诊请{wanted}{document}。", f"复诊前请{recent}{document}。", "一楼有饮水机。"]
    for text in texts:
        version = store.detail(patient, visit)["task"]["version"]
        store.advance(patient, visit, 1, version, uuid4().hex, "ask", "请核对复诊安排。")
        version = store.detail(nurse, visit)["task"]["version"]
        store.escalate(nurse, visit, 1, version)
        store.advance(doctor, visit, 1, version, uuid4().hex, "answer", text)
    _, page = PatientTimeline(store).read(patient, visit, 1, kinds=("question_reply",), current_only=True)
    events = page["events"]
    require([e["text"] for e in events] == texts[::-1] and len({e["id"] for e in events}) == 3
            and all(e["source"] == "医生 · " + author and e["status"] == "current" for e in events), "wrong_original")
    return events


def rule(operator):
    rules = operator.get(REVIEW).raise_for_status().json()["rules"]
    matches = [r for r in rules if (r["goal"], r["failed"], r["recovery"]) == ACTION_RULE]
    require(len(matches) <= 1, "duplicate_rule")
    return matches[0] if matches else {}


def exercise(patient, path, question, events, reader, counts):
    phase = PHASES[reader.index]
    ticket = ""
    for attempt in range(2 if phase == "manual" else 1):
        fields = {"revision": "1", "question": question}
        if ticket:
            fields["preparation_retry"] = ticket
        start = len(reader.calls)
        plan = patient.post(path + "/ask-plan", json=fields).raise_for_status().json().get("preparation", {})
        calls = reader.calls[start:]
        require(plan.get("intent") == "requirements", "wrong_intent")
        require(plan.get("mode") == ("manual" if ticket else "model"), "wrong_mode")
        steps = {step["tool"]: step for step in plan["steps"]}
        require(len(steps) == len(plan["steps"]), "duplicate_tool")
        offer_only = not attempt and phase in ("manual", "after_pause")
        expected = ["recent"] if ticket else ["intent", "recent", "action"]
        if not offer_only:
            expected.append("combined")
        require([name for name, _ in calls] == expected, "wrong_review_sequence")
        choices = dict(calls)
        if not ticket:
            require(choices["intent"] == "requirements" and choices["action"] == "earlier", "wrong_choice")
        recent = steps["replies"]
        require(recent["state"] == "found" and recent["items"] == events[:2], "wrong_recent_page")
        verdict = recent["resolution"]
        require(verdict["mode"] == "model" and verdict["status"] in ("unsupported", "uncertain"), "false_support")
        counts["recent_final_" + verdict["status"]] += 1
        if choices["recent"] == "supported":
            counts["recent_false_support_blocked"] += 1
        offers = [o for o in plan["offers"] if o["tool"] == "earlier"]
        if offer_only:
            require("earlier" not in steps and not plan.get("feedback"), "unapproved_execution")
            require(len(offers) == 1 and offers[0]["failed"] == ACTION_RULE[1] and offers[0]["retry"], "missing_offer")
            counts["manual_offers"] += 1
            ticket = offers[0]["retry"]
            continue
        extra = steps.get("earlier", {})
        require(not offers and extra.get("state") == "found" and extra["items"] == events[2:], "wrong_earlier_page")
        require(choices["combined"] == "supported" and extra["resolution"]["mode"] == "model"
                and extra["resolution"]["status"] == "supported" and plan.get("feedback"), "unsupported_recovery")
        helpful = phase != "counterexample"
        vote = patient.post(path + "/timeline/feedback", json={
            "revision": "1", "question": question, "basis": plan["feedback"], "result": "yes" if helpful else "no",
        }).raise_for_status().json()
        require(vote["helpful"] is helpful, "wrong_vote")
        counts["yes" if helpful else "no"] += 1
        counts["manual" if ticket else "automatic"] += 1


def advance(operator, index, previous):
    current = rule(operator)
    require(current.get("state") == STATES[index], "wrong_state")
    if index < 4:
        require(current["positive"] == current["helpful"] == current["subjects"] == index + 1
                and current["operations"] == min(index + 1, 3) and current["can_approve"] is (index == 2)
                and current["pending"] == current["unhelpful"] == current["negative"] == 0, "wrong_credit")
    if index == 2:
        fields = {key: current[key] for key in ("goal", "failed", "recovery", "basis")}
        operator.post(REVIEW, json={**fields, "operation": "approve"}).raise_for_status()
        require(rule(operator)["state"] == "active", "approval_failed")
    if index == 4:
        require(current["last_decision"] == "counterexample" and current["helpful"] == 4
                and current["unhelpful"] == 1 and current["positive"] == current["pending"] == 0, "wrong_pause")
    if index == 5:
        require(previous == current, "pause_changed")


def run(model: CompatibleFocus) -> dict:
    planner = MeteredPlanner(model, len(CASES) * 5)
    reader = Reader(model.for_classification())
    counts: Counter[str] = Counter()
    states = []
    error = ""
    try:
        with TemporaryDirectory(prefix="synthetic-action-") as folder, ExitStack() as stack:
            db = Path(folder) / "pilot.sqlite"
            store = PilotStore(db)
            groups, assignments, _ = seed(store, {"patient": len(CASES), "doctor": 1, "nurse": 1, "terminal": 1})
            doctor, nurse = (store.login(groups[role][0][1]) for role in ("doctor", "nurse"))
            origin = stack.enter_context(serve(db, planner, reader, interpreter=reader))
            operator = login(stack, origin, "terminal", groups["terminal"][0][1])
            require(not rule(operator), "nonempty_baseline")
            for i, (account, code, _) in enumerate(groups["patient"]):
                visit, = assignments[account]
                reader.index = i
                case = CASES[i]
                events = originals(store, store.login(code, role="patient"), visit,
                                   doctor, nurse, groups["doctor"][0][2], case)
                client = login(stack, origin, "patient", code)
                previous = rule(operator)
                exercise(client, "/api/visits/" + visit, f"复诊我还要{case[1]}{case[0]}吗？", events, reader, counts)
                advance(operator, i, previous)
                states.append(STATES[i])
        stats = planner.report()
        require(len(reader.calls) == 26 and 0 < stats["valid"] == stats["sent"] and not stats["unfinished"] and not stats["input_rejected"]
                and not stats["budget_exhausted"] and not reader.rejected, "model_incomplete")
    except Failed as exc:
        error = exc.args[0]
    except (httpx.HTTPError, OSError, LookupError, RuntimeError, WorkflowError, sqlite3.Error, TypeError, ValueError):
        error = "incomplete_run"
    counts.update(f"{stage}_raw_{choice}" for stage, choice in reader.calls)
    return {"passed": not error and len(states) == len(CASES), "error": error, "states": states,
            "recent_raw_all_correct": counts["recent_raw_unsupported"] == 9,
            "counts": dict(counts), "input_rejected": reader.rejected, "planner": planner.report()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true", help="Allow up to 56 synthetic model calls.")
    parser.parse_args()
    try:
        model = CompatibleFocus.configured(os.environ["CONTINUCARE_MODEL_BASE_URL"], os.environ["CONTINUCARE_MODEL_NAME"],
                                           os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
    except (KeyError, ValueError):
        parser.error("missing or invalid model configuration")
    result = run(model)
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(not result["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
