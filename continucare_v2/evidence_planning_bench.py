"""Compare evidence planning on paired synthetic sources and scripted model ports.

Run with python -m continucare_v2.evidence_planning_bench. No live services are used.
"""

import asyncio
import json
import math
import statistics
import time
from collections import Counter
from threading import Lock
from typing import NamedTuple

from .clinical_records import ClinicalRead, RecordKind
from .pilot_evidence_planning import (
    EvidencePlanning,
    EvidenceReadPlan,
    execute_evidence_plan,
)


class Scenario(NamedTuple):
    name: str
    initial: tuple[str, str]
    retry: tuple[str, str]
    required: tuple[int, int] = (1, 1)
    remaining: float = 3.0
    model_delay: float = 0.015
    retry_delay: float = 0.012
    reviewer: str = "agree"


SOURCES: tuple[RecordKind, ...] = ("record", "followup")
CASES = (
    Scenario("healthy", ("found", "found"), ("found", "found")),
    Scenario("solo_record_recovers", ("offline", "found"), ("found", "found")),
    Scenario("solo_followup_recovers", ("found", "offline"), ("found", "found")),
    Scenario("solo_persistent", ("found", "offline"), ("found", "offline")),
    Scenario("both_only_record_recovers", ("offline", "offline"), ("found", "offline")),
    Scenario("both_only_followup_recovers", ("offline", "offline"), ("offline", "found")),
    Scenario("both_recover", ("offline", "offline"), ("found", "found")),
    Scenario("neither_recovers", ("offline", "offline"), ("offline", "offline")),
    Scenario("followup_has_two_requirements", ("offline", "offline"), ("offline", "found"), (1, 2)),
    Scenario("record_has_two_requirements", ("offline", "offline"), ("found", "offline"), (2, 1)),
    Scenario("initial_partial_no_match", ("not_found", "offline"), ("found", "found")),
    Scenario("first_source_busy", ("busy", "offline"), ("found", "found")),
    Scenario("reviewer_vetoes_recoverable_read", ("offline", "offline"), ("found", "offline"), reviewer=""),
    Scenario("reviewer_selects_other_available_source", ("offline", "offline"), ("offline", "found"), reviewer="followup"),
    Scenario("reviewer_selects_other_unavailable_source", ("offline", "offline"), ("found", "offline"), reviewer="followup"),
    Scenario("short_budget_both_model_ports_slow", ("offline", "offline"), ("found", "offline"),
             remaining=1.90, model_delay=0.68, retry_delay=0.80),
)


class ScriptedModelPort:
    def __init__(self, case: Scenario, *, reviewer: bool = False):
        self.case = case
        self.reviewer = reviewer
        self.calls = 0

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        if not isinstance(observations, dict):
            raise TypeError("scripted evidence planner expects a JSON object")
        self.calls += 1
        time.sleep(self.case.model_delay)
        if self.reviewer:
            return {"retry": observations["suggested"] if self.case.reviewer == "agree" else self.case.reviewer}
        requirements = {source["kind"]: source["requirements"] for source in observations["sources"]}
        return {"retry": max(observations["candidates"], key=requirements.__getitem__)}


def percentile(values, fraction):
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


async def run_case(case: Scenario, arm: str):
    planner = ScriptedModelPort(case) if arm in {"single", "dual"} else None
    reviewer = ScriptedModelPort(case, reviewer=True) if arm == "dual" else None
    execution = EvidencePlanning(planner=planner, reviewer=reviewer)
    plan = EvidenceReadPlan(SOURCES, dict(zip(SOURCES, case.required, strict=True)))
    source_calls = Counter()
    lock = Lock()

    def read(kind: RecordKind) -> ClinicalRead:
        with lock:
            source_calls[kind] += 1
            attempt = source_calls[kind]
        index = SOURCES.index(kind)
        time.sleep(0.006 if attempt == 1 else case.retry_delay)
        state = (case.initial if attempt == 1 else case.retry)[index]
        return {"state": state, "read_at": f"synthetic:{kind}:{attempt}", "excerpts": []}

    def verify():
        return None

    started = time.monotonic()
    reads = await execute_evidence_plan(
        plan, lambda kind: execution.read_source(read, kind, verify, started + case.remaining),
    )
    first = dict(reads)
    if arm != "fixed":
        await execution.repair(plan, reads, read, verify, started + case.remaining)
    milliseconds = round(1000 * (time.monotonic() - started), 2)
    assert all(reads[kind] == first[kind] for kind, state in zip(SOURCES, case.initial, strict=True)
               if state != "offline")
    assert 2 <= sum(source_calls.values()) <= (2 if arm == "fixed" else 3)
    assert all(reads[kind]["read_at"].split(":")[1] == kind for kind in SOURCES if reads[kind]["state"] == "found")
    return {
        "case": case.name, "milliseconds": milliseconds,
        "requirements_located": sum(plan.requirements[kind] for kind in SOURCES if reads[kind]["state"] == "found"),
        "record_located": reads["record"]["state"] == "found", "followup_located": reads["followup"]["state"] == "found",
        "source_reads": sum(source_calls.values()),
        "model_calls": sum(port.calls for port in (planner, reviewer) if port),
    }


async def main():
    entries = {arm: [] for arm in ("fixed", "rules", "single", "dual")}
    for index, case in enumerate(CASES):
        arms = list(entries)
        for arm in arms[index % 4:] + arms[:index % 4]:
            entries[arm].append(await run_case(case, arm))
    for arm, samples in entries.items():
        times = [sample["milliseconds"] for sample in samples]
        print(json.dumps({
            "arm": arm, "count": len(samples), "requirements_located": sum(sample["requirements_located"] for sample in samples),
            "expected_requirements": sum(sum(case.required) for case in CASES),
            "record": sum(sample["record_located"] for sample in samples),
            "followup": sum(sample["followup_located"] for sample in samples),
            "source_reads": sum(sample["source_reads"] for sample in samples),
            "model_calls": sum(sample["model_calls"] for sample in samples),
            "median_ms": statistics.median(times), "p95_ms": percentile(times, .95), "p99_ms": percentile(times, .99),
            "short_budget": samples[-1], "cases": samples,
        }))


if __name__ == "__main__":
    asyncio.run(main())
