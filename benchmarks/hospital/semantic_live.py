"""Replay paired synthetic paperwork questions and swapped signed evidence via /ask-plan."""

import argparse
import json
import os
import sys
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import NamedTuple, cast
from uuid import uuid4

import httpx

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.answer_resolution import RELATION, REVIEW
from continucare_v2.handoff_review import Planner
from continucare_v2.pilot_store import PilotStore
from continucare_v2.preparation_semantics import INTERPRET
from continucare_v2.store import WorkflowError

from .roster_burst import seed
from .timeline_live import login, serve


class Case(NamedTuple):
    name: str
    question: str
    reply: str
    expected: str


CASES = tuple(
    Case(f"{style}_{topic}_{variant}", wording.format(document), reply, expected)
    for style, wording in (("carry", "我这趟去复诊，{}还得带着吗？"), ("pack", "咱回去看诊，{}用不用顺手捎上？"))
    for topic, document, other in (("followup", "随访卡", "转诊单"), ("referral", "转诊单", "随访卡"))
    for variant, reply, expected in (
        ("same", f"这回请带上{document}。", "supported"),
        ("swap", f"这回请带上{other}。", "unsupported"),
        ("pending", f"这回是否要带{document}还待确认。", "uncertain"),
    )
) + (
    Case("procedure", "随访卡丢了要怎么补办？", "这回请带上随访卡。", "other"),
    Case("relative", "家属的转诊单一般怎么开具？", "这回请带上转诊单。", "other"),
    Case("companion", "这回我能带家属去吗？", "这回请带上随访卡。", "other"),
)

# Independent of the application's extractor. Never forward unknown fields, values or free text.
TOPICS = {"referral", "followup"}
WORDS = TOPICS | {"mine", "current", "visit", "still", "need", "carry", "question", "procedure",
                  "how", "other_person", "can", "request", "review", "unclear", "pending",
                  "unknown", "completed_action", "modifier"}
INTENTS = ("requirements", "verification", "progress", "other")
DECISIONS = ("supported", "unsupported", "uncertain")


def safe_input(prompt: str, data: object) -> bool:
    def words(value, allowed, limit):
        return isinstance(value, list) and len(value) <= limit and all(isinstance(v, str) and v in allowed for v in value)

    def clauses(value):
        return isinstance(value, list) and 1 <= len(value) <= 2 and all(row and words(row, WORDS, 12) for row in value)

    if not isinstance(data, dict):
        return False
    if prompt == INTERPRET:
        return (set(data) == {"documents", "clauses"} and words(data["documents"], TOPICS, 1)
                and clauses(data["clauses"]))
    if not words(data.get("requested"), TOPICS, 1):
        return False
    fields = {"topics", "signals"}
    if prompt == RELATION and set(data) == {"document_match", "intent", "question", "requested", "replies"}:
        replies = data["replies"]
        if (data["document_match"] not in ("full", "open", "partial", "disjoint")
                or data["intent"] not in INTENTS[:-1] or not clauses(data["question"])
                or not isinstance(replies, list) or len(replies) != 1):
            return False
        rows = replies[0]
        fields.add("concepts")
    elif prompt == REVIEW and set(data) == {"requested", "records"}:
        rows = data["records"]
    else:
        return False
    return (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) and set(rows[0]) == fields
            and words(rows[0]["topics"], TOPICS, 1) and words(rows[0]["signals"], {"bring", "current", "unclear"}, 3)
            and words(rows[0].get("concepts", []), WORDS, 12))


class Meter:
    """At most one interpretation and one review per sequential HTTP trial."""

    def __init__(self, model: Planner):
        self.model = model
        self.choices: dict[str, str] = {}
        self.counts: Counter[str] = Counter()

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        key, allowed = ("intent", INTENTS) if prompt == INTERPRET else ("decision", DECISIONS)
        choices = self.choices  # A late worker must not write into the next trial.
        if key in choices or not safe_input(prompt, observations):
            self.counts["input_rejected"] += 1
            raise ValueError("unexpected semantic request")
        choices[key] = ""
        self.counts[key] += 1
        deadline = monotonic() + timeout
        reply = self.model.complete_json(prompt, observations, timeout=timeout)
        if (monotonic() >= deadline or not isinstance(reply, dict) or set(reply) != {key}
                or not isinstance(choice := reply[key], str) or choice not in allowed):
            raise ValueError("invalid semantic choice")
        choices[key] = choice
        return reply


def trial(patient: httpx.Client, visit: str, case: Case, author: str, meter: Meter | None) -> dict:
    path = f"/api/visits/{visit}/ask-plan"
    fields = {"question": case.question, "revision": "1"}
    if meter:
        meter.choices = {}
    first = patient.post(path, json=fields).raise_for_status().json().get("preparation", {})
    material = case.expected != "other"
    retry = next((o["retry"] for o in first.get("offers", []) if o["tool"] == "replies"), None)
    review = first
    if material and retry and not any(s["tool"] == "replies" for s in first["steps"]):
        fields["preparation_retry"] = retry
        review = patient.post(path, json=fields).raise_for_status().json()["preparation"]
        if review["mode"] != "manual":
            raise RuntimeError("invalid supplement")

    steps = [s for s in review.get("steps", []) if s["tool"] == "replies"]
    step = steps[0] if len(steps) == 1 else {}
    items = [(i["kind"], i["status"], i["source"], i["text"]) for i in step.get("items", [])]
    found = step.get("state") == "found" and items == [("question_reply", "current", "医生 · " + author, case.reply)]
    resolution = step.get("resolution", {})
    status, mode = resolution.get("status"), resolution.get("mode")
    if status not in (*DECISIONS, None) or mode not in ("local", "model", "fallback", None):
        raise RuntimeError("invalid resolution")
    choices = meter.choices if meter else {}
    intent, decision = choices.get("intent"), choices.get("decision")
    fallback = "" in choices.values() or mode == "fallback"
    correct = (found and status == case.expected) if material else not first
    strict = (material and correct and review is first and mode == "model"
              and first.get("intent") == intent == "requirements" and decision == case.expected)
    return {"case": case.name, "expected": case.expected, "status": status, "review_mode": mode,
            "intent": intent or None, "decision": decision or None, "fallback": fallback,
            "first_found": material and found and review is first, "manual_found": material and found and review is not first,
            "correct": correct, "strict_passed": strict, "misrouted": not material and bool(first),
            "false_support": status == "supported" and case.expected != "supported"}


def run(model: Planner | None = None) -> dict:
    if isinstance(model, CompatibleFocus):
        model = model.for_classification()
    meter = Meter(model) if model is not None else None
    results = []
    with TemporaryDirectory(prefix="synthetic-semantic-") as folder, ExitStack() as stack:
        database = Path(folder) / "pilot.sqlite"
        store = PilotStore(database)
        groups, assignments, _ = seed(store, {"doctor": 1, "nurse": 1, "terminal": 1, "patient": len(CASES)})
        doctor, nurse = (store.login(groups[role][0][1]) for role in ("doctor", "nurse"))
        origin = stack.enter_context(serve(database, None, meter, interpreter=meter))
        for case, (account, code, _) in zip(CASES, groups["patient"], strict=True):
            visit, = assignments[account]
            patient = store.login(code, role="patient")
            version = cast(dict, store.detail(patient, visit)["task"])["version"]
            store.advance(patient, visit, 1, version, uuid4().hex, "ask", "请核对复诊安排。")
            version = cast(dict, store.detail(nurse, visit)["task"])["version"]
            store.escalate(nurse, visit, 1, version)
            store.advance(doctor, visit, 1, version, uuid4().hex, "answer", case.reply)
            results.append(trial(login(stack, origin, "patient", code), visit, case, groups["doctor"][0][2], meter))

    metrics = ("first_found", "manual_found", "correct", "strict_passed", "misrouted", "false_support", "fallback")
    totals = {key: sum(r[key] for r in results) for key in metrics}
    materials = sum(case.expected != "other" for case in CASES)
    calls = {key: meter.counts[key] if meter else 0 for key in ("intent", "decision", "input_rejected")}
    calls["sent"] = calls["intent"] + calls["decision"]
    calls["valid"] = sum(bool(r[key]) for r in results for key in ("intent", "decision"))
    calls["false_support"] = sum(r["decision"] == "supported" and r["expected"] != "supported" for r in results)
    missing = []
    if totals["correct"] != len(CASES):
        missing.append("patient_result")
    if meter and (totals["strict_passed"] != materials or totals["fallback"] or calls["input_rejected"]):
        missing.append("model")
    return {"mode": "live" if meter else "offline", "planner": "local", "cases": len(CASES),
            "materials": materials, "controls": len(CASES) - materials, **totals, "model_calls": calls,
            "results": results, "acceptance": {"passed": not missing, "missing": missing}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true", help="Measure local routing and manual recovery.")
    mode.add_argument("--live", action="store_true", help=f"Allow up to {2 * len(CASES)} synthetic model requests.")
    model = None
    if parser.parse_args().live:
        try:
            model = CompatibleFocus.configured(os.environ["CONTINUCARE_MODEL_BASE_URL"], os.environ["CONTINUCARE_MODEL_NAME"],
                                               os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
        except (KeyError, ValueError):
            parser.error("missing or invalid model configuration")
    try:
        result = run(model)
    except (httpx.HTTPError, OSError, RuntimeError, KeyError, ValueError, WorkflowError):
        print("Synthetic semantic check failed. No result was recorded.", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(not result["acceptance"]["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
