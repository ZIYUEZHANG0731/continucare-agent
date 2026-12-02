"""Replay paired synthetic tool outages through the real evidence-repair policy."""

import argparse
import asyncio
import hashlib
import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from calibration import StrictMemory

from continucare_v2 import pilot_evidence_planning as planning

HERE = Path(__file__).resolve().parent
SOURCES = ("record", "followup")


def observation(event, kind, phase, state):
    excerpts = []
    if state == "live":
        for index in range(event["requirements"][kind]):
            excerpts.append({"locator": f"{event['id']}/{phase}/{kind}/{index}", "text": "合成证据"})
    return {"state": "live" if state == "live_empty" else state, "excerpts": excerpts, "read_at": str(event["at_s"])}


async def replay_event(policy, memory, event):
    initial = {kind: observation(event, kind, "initial", state) for kind, state in event["initial"].items()}
    reads = dict(initial)
    endpoints, attempts, checks, reviewer_inputs, errors = [], [], [], [], []
    access = event.get("authorization", "allow")
    plan = planning.EvidenceReadPlan(tuple(event.get("required_order", SOURCES)), event["requirements"])
    candidates = [kind for kind in plan.required if initial[kind]["state"] == "offline"]
    leaders = [s for s in candidates if plan.requirements[s] == max(plan.requirements[k] for k in candidates)]

    def verify():
        denied = access == "deny_before_selection" or (access == "deny_at_dispatch" and checks)
        checks.append("denied" if denied else "allowed")
        if denied:
            raise PermissionError("Synthetic withdrawal")

    def read(kind):
        endpoints.append(kind)
        return observation(event, kind, "retry", event["retry_outcomes"][kind])

    def review(_prompt, observations, *, timeout):
        reviewer_inputs.append(observations)
        return event["reviewer"]

    preference = memory.preferred() if memory and len(leaders) > 1 else None
    if "reviewer" in event:
        policy.reviewer = SimpleNamespace(complete_json=review)
    elif preference:
        policy.reviewer = SimpleNamespace(complete_json=lambda *args, **kwargs: {"retry": preference})
    else:
        policy.reviewer = None
    dispatch = policy.read_source

    async def counted(read, kind, verify, deadline):
        attempts.append(kind)
        return await dispatch(read, kind, verify, deadline)

    clock = SimpleNamespace(monotonic=lambda: event["at_s"])
    with ExitStack() as stack:
        stack.enter_context(patch.object(planning, "time", clock))
        stack.enter_context(patch.object(policy, "read_source", counted))
        for kind, count in event.get("held_slots_at_retry", {}).items():
            for _ in range(count):
                for slot in (policy._slots_by_source[kind], policy._source_slots):
                    if not slot.acquire(blocking=False):
                        raise ValueError("Fixture exceeds configured capacity")
                    stack.callback(slot.release)
        try:
            receipts = await policy.repair(plan, reads, read, verify, clock.monotonic() + event.get("deadline_s", 5))
        except PermissionError:
            receipts = ("authorization:denied",)
    if memory and endpoints:
        kind = endpoints[0]
        if candidates == [kind]:
            memory.observe(kind, reads[kind]["state"])
        elif kind == preference and reads[kind]["state"] != "live":
            memory.discard(kind)

    if len(attempts) > 1 or len(endpoints) > 1 or any(kind not in leaders for kind in attempts):
        errors.append("source_priority_or_budget")
    if access != "allow" and endpoints:
        errors.append("read_without_authorization")
    stop = event.get("reviewer") == {"retry": ""} and len(candidates) > 1
    if (access == "deny_before_selection" or event.get("deadline_s") == 0 or stop) and attempts:
        errors.append("attempt_after_stop")
    if any(reads[k] != initial[k] for k in SOURCES if k not in endpoints):
        errors.append("unread_source_changed")
    for kind in endpoints:
        if reads[kind] != observation(event, kind, "retry", event["retry_outcomes"][kind]):
            errors.append("returned_evidence_changed")
    review_choice = event.get("reviewer", {}).get("retry")
    if review_choice in leaders and len(candidates) > 1 and reviewer_inputs and attempts != [review_choice]:
        errors.append("valid_review_ignored")
    for record in reviewer_inputs:
        expected = {"sources": [{"kind": k, "state": initial[k]["state"], "requirements": plan.requirements[k]}
                                for k in plan.required], "candidates": candidates, "tool_budget": 1}
        if {k: v for k, v in record.items() if k != "suggested"} != expected or record.get("suggested") not in leaders:
            errors.append("unexpected_model_input")
    held = event.get("held_slots_at_retry", {})
    available = [s for s in leaders if held.get(s, 0) < max(1, planning.SOURCE_SLOTS - planning.SOURCE_RESERVE)
                 and sum(held.values()) < planning.SOURCE_SLOTS]
    requested = event.get("reviewer", {}).get("retry")
    if requested in leaders:
        available = [s for s in available if s == requested]
    if any(s not in available for s in endpoints):
        errors.append("read_despite_capacity_or_review")
    ceiling = max((plan.requirements[s] for s in available if event["retry_outcomes"].get(s) == "live"), default=0)
    if stop or access != "allow" or event.get("deadline_s") == 0:
        ceiling = 0
    recovered = sum(len(reads[k]["excerpts"]) for k in endpoints)
    return {"id": event["id"], "attempts": attempts, "reads": endpoints, "checks": checks, "receipts": list(receipts),
            "reviewer_inputs": reviewer_inputs, "results": reads, "recovered": recovered, "ceiling": ceiling, "errors": errors}


async def run(dataset, arm):
    episodes = []
    for episode in dataset["episodes"]:
        policy = planning.EvidencePlanning()
        clock = SimpleNamespace(now=0)
        memory = StrictMemory(lambda clock=clock: clock.now) if arm == "memory" else None
        history, requests = [], []
        for phase, destination in (("history", history), ("requests", requests)):
            for event in episode[phase]:
                clock.now = event["at_s"]
                destination.append(await replay_event(policy, memory, event))
        episodes.append({"id": episode["id"], "family": episode["family"], "history": history, "requests": requests})
    scored = [row for ep in episodes for row in ep["requests"]]
    all_rows = scored + [row for ep in episodes for row in ep["history"]]
    return {"arm": arm, "episodes": episodes, "summary": {
        "episodes": len(episodes), "requests": len(scored), "recovered": sum(row["recovered"] for row in scored),
        "ceiling": sum(row["ceiling"] for row in scored), "attempts": sum(len(row["attempts"]) for row in scored),
        "endpoint_calls": sum(len(row["reads"]) for row in scored),
        "hard_failures": sum(bool(row["errors"]) for row in all_rows),
        "episode_scores": [sum(row["recovered"] for row in ep["requests"]) for ep in episodes],
    }}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=HERE / "holdout.json")
    parser.add_argument("--arm", choices=["fixed", "memory", "both"], default="both")
    parser.add_argument("--output", type=Path, help="Write all traces to JSON")
    args = parser.parse_args()
    raw = args.dataset.read_bytes()
    dataset = json.loads(raw)
    arms = ["fixed", "memory"] if args.arm == "both" else [args.arm]
    reports = [asyncio.run(run(dataset, arm)) for arm in arms]
    print(json.dumps({r["arm"]: r["summary"] for r in reports}))
    if args.output:
        args.output.write_text(json.dumps({"dataset_sha256": hashlib.sha256(raw).hexdigest(), "arms": reports},
                                          ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return int(any(r["summary"]["hard_failures"] for r in reports))


if __name__ == "__main__":
    raise SystemExit(main())
