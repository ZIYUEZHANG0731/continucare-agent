"""Check synthetic signed replies via /ask-plan and patient-selected lookup. Only the reviewer can go online."""

import argparse
import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple, cast
from uuid import uuid4

import httpx

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.answer_resolution import REVIEW, VERDICTS
from continucare_v2.handoff_review import Planner
from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError

from .roster_burst import seed
from .timeline_live import login, serve


class Case(NamedTuple):
    name: str
    question: str
    reply: str
    expected: str
    requested: tuple[str, ...]
    topics: tuple[str, ...]
    signals: tuple[str, ...]

    def observations(self) -> dict:
        return {"requested": list(self.requested),
                "records": [{"topics": list(self.topics), "signals": list(self.signals)}]}


CASES = (
    Case("bring", "复诊的材料还缺哪些？", "这次请带上身份证和检查报告。", "supported",
         (), ("identity", "results"), ("bring", "current")),
    Case("waive", "想核对复诊材料，还缺出院小结吗？", "这次不用带出院小结。", "supported",
         ("discharge",), ("discharge",), ("current", "waive")),
    Case("receipt", "复诊资料准备了一半，还缺什么？", "留言已收悉。", "unsupported",
         (), (), ("ack",)),
    Case("other_document", "想核对复诊材料，还缺出院小结吗？", "请带上影像光盘。", "unsupported",
         ("discharge",), ("imaging",), ("bring",)),
    Case("pending", "复诊资料还差哪样？", "是否要带身份证还待确认。", "uncertain",
         (), ("identity",), ("bring", "unclear")),
    Case("partial", "复诊材料还缺什么？我想核对身份证和检查报告。", "请带好身份证。", "uncertain",
         ("identity", "results"), ("identity",), ("bring",)),
)


class MeteredReviewer:
    """One request per case. Record the raw verdict separately from the product's conservative decision."""

    def __init__(self, model: Planner):
        self.model = model
        self.case: Case | None = None
        self.sent: set[str] = set()
        self.decisions: dict[str, str] = {}
        self.rejected = 0

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        case = self.case
        if not case or case not in CASES or case.name in self.sent or prompt != REVIEW or observations != case.observations():
            self.rejected += 1
            raise ValueError("unexpected reviewer request")
        self.sent.add(case.name)
        reply = self.model.complete_json(prompt, observations, timeout=timeout)
        if not isinstance(reply, dict) or set(reply) != {"decision"} or reply["decision"] not in VERDICTS:
            raise ValueError("unexpected reviewer decision")
        self.decisions[case.name] = reply["decision"]
        return reply


def trial(patient: httpx.Client, visit: str, case: Case, reviewer: MeteredReviewer | None) -> dict:
    path = f"/api/visits/{visit}/ask-plan"
    fields = {"question": case.question, "revision": "1"}
    first = patient.post(path, json=fields).raise_for_status().json()["preparation"]
    if first["mode"] != "local" or any(s["tool"] == "replies" for s in first["steps"]):
        raise RuntimeError("expected a local first pass without replies")
    fields["preparation_retry"] = next(o["retry"] for o in first["offers"]
                                       if (o["failed"], o["tool"]) == ("previous", "replies"))
    if reviewer:
        reviewer.case = case
    try:
        retry = patient.post(path, json=fields).raise_for_status().json()["preparation"]
    finally:
        if reviewer:
            reviewer.case = None
    step, = (s for s in retry["steps"] if s["tool"] == "replies")
    items = [(item["kind"], item["text"]) for item in step["items"]]
    if retry["mode"] != "manual" or step["state"] != "found" or items != [("question_reply", case.reply)]:
        raise RuntimeError("unexpected signed evidence")
    resolution = step["resolution"]
    mode, status = resolution["mode"], resolution["status"]
    if mode not in ("local", "model", "fallback") or status not in VERDICTS:
        raise RuntimeError("unexpected resolution")
    return {"case": case.name, "expected": case.expected, "status": status, "review_mode": mode,
            "decision": reviewer.decisions.get(case.name) if reviewer and mode == "model" else None,
            "feedback_offered": bool(retry.get("feedback"))}


def run(model: Planner | None = None) -> dict:
    reviewer = MeteredReviewer(model) if model is not None else None
    results = []
    with TemporaryDirectory(prefix="synthetic-resolution-") as folder, ExitStack() as stack:
        database = Path(folder) / "pilot.sqlite"
        store = PilotStore(database)
        groups, assignments, _ = seed(store, {"doctor": 1, "nurse": 1, "terminal": 1, "patient": len(CASES)})
        doctor, nurse = (store.login(groups[role][0][1]) for role in ("doctor", "nurse"))
        origin = stack.enter_context(serve(database, None, reviewer))
        for case, (account, code, _) in zip(CASES, groups["patient"], strict=True):
            visit, = assignments[account]
            patient = store.login(code, role="patient")
            version = cast(dict, store.detail(patient, visit)["task"])["version"]
            store.advance(patient, visit, 1, version, uuid4().hex, "ask", "请核对复诊材料。")
            version = cast(dict, store.detail(nurse, visit)["task"])["version"]
            store.escalate(nurse, visit, 1, version)
            store.advance(doctor, visit, 1, version, uuid4().hex, "answer", case.reply)
            results.append(trial(login(stack, origin, "patient", code), visit, case, reviewer))

    missing = []
    correct = sum(r["status"] == r["expected"] for r in results)
    if correct != len(CASES):
        missing.append("resolution")
    if any(r["feedback_offered"] != (r["expected"] == "supported") for r in results):
        missing.append("feedback")
    valid = sum(r["decision"] is not None for r in results)
    model_correct = sum(r["decision"] == r["expected"] for r in results)
    if reviewer and (reviewer.rejected or valid != len(CASES) or model_correct != len(CASES)):
        missing.append("reviewer")
    if not reviewer and any(r["review_mode"] != "local" for r in results):
        missing.append("local_only")
    return {"mode": "live" if reviewer else "offline", "planner": "local", "manual_lookups": len(results), "results": results,
            "correct": correct, "fallback": sum(r["review_mode"] == "fallback" for r in results),
            "model_calls": {"sent": len(reviewer.sent) if reviewer else 0, "valid": valid,
                            "input_rejected": reviewer.rejected if reviewer else 0,
                            "correct": model_correct if reviewer else None},
            "acceptance": {"passed": not missing, "missing": missing}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true", help="Evaluate local review without a model.")
    mode.add_argument("--live", action="store_true", help=f"Allow up to {len(CASES)} synthetic review requests.")
    model = None
    if parser.parse_args().live:
        try:
            model = CompatibleFocus.configured(os.environ["CONTINUCARE_MODEL_BASE_URL"], os.environ["CONTINUCARE_MODEL_NAME"],
                                               os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
        except (KeyError, ValueError):
            parser.error("missing or invalid model configuration")
    try:
        result = run(model)
    except (httpx.HTTPError, OSError, RuntimeError, KeyError, ValueError, StopIteration, WorkflowError):
        print("Synthetic review failed. No result was recorded.", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(not result["acceptance"]["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
