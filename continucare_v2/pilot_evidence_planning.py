"""Execute a bounded, read-only clinical evidence plan."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from threading import BoundedSemaphore

from anyio import move_on_after, to_thread

from .clinical_records import ClinicalRead, RecordKind
from .handoff_review import Planner

PLAN_SECONDS = 8.0
MODEL_SECONDS = 1.25
REPAIR_READ_RESERVE_SECONDS = 1.25
MODEL_SLOTS = 4
SOURCE_SLOTS = 8
PLAN_PROMPT = (
    "Prioritize one additional authorized evidence read after a transient outage. "
    "Use the number of pending requirements, then consider clinical record before questionnaire. "
    'Return exactly one JSON object, {"retry":"record"} or {"retry":"followup"}, using only the given candidates.'
)
REVIEW_PROMPT = (
    "Independently assess one additional authorized read in this evidence plan. "
    "Pick an offered transient-failure candidate if it can cover missing requirements, or choose to stop. "
    'Return exactly one JSON object, {"retry":"record"}, {"retry":"followup"} or {"retry":""}.'
)


@dataclass(frozen=True)
class EvidenceReadPlan:
    required: tuple[RecordKind, ...]
    requirements: dict[RecordKind, int]


class EvidencePlanning:
    def __init__(self, *, planner: Planner | None = None, reviewer: Planner | None = None):
        self.planner = planner
        self.reviewer = reviewer
        self._model_slots = BoundedSemaphore(MODEL_SLOTS)
        self._source_slots = BoundedSemaphore(SOURCE_SLOTS)

    async def read_source(
        self, read: Callable[[RecordKind], ClinicalRead], kind: RecordKind,
        verify: Callable[[], None], deadline: float,
    ) -> ClinicalRead:
        def unavailable(state: str = "offline") -> ClinicalRead:
            return {"state": state, "excerpts": [], "read_at": ""}

        def dispatch() -> ClinicalRead:
            if time.monotonic() >= deadline:
                return unavailable()
            if not self._source_slots.acquire(blocking=False):
                return unavailable("busy")
            try:
                # Scope is checked in the same worker that will perform the external read.
                verify()
                return read(kind) if time.monotonic() < deadline else unavailable()
            finally:
                self._source_slots.release()

        with move_on_after(max(0, deadline - time.monotonic())) as limit:
            response = await to_thread.run_sync(dispatch, abandon_on_cancel=True)
        return unavailable() if limit.cancel_called else response

    async def _pick(self, model: Planner, prompt: str, observations: dict, allowed: tuple[str, ...],
                    deadline: float) -> str | None:
        remaining = min(MODEL_SECONDS, deadline - time.monotonic())
        if remaining <= 0:
            return None
        def complete() -> object:
            budget = min(MODEL_SECONDS, deadline - time.monotonic())
            if budget <= 0 or not self._model_slots.acquire(blocking=False):
                return None
            try:
                return model.complete_json(prompt, observations, timeout=budget)
            finally:
                self._model_slots.release()

        try:
            with move_on_after(remaining) as limit:
                response = await to_thread.run_sync(complete, abandon_on_cancel=True)
            if limit.cancel_called:
                return None
            if not isinstance(response, dict) or set(response) != {"retry"}:
                return None
            value = response["retry"]
            return value if isinstance(value, str) and value in allowed else None
        except (OSError, ValueError, TypeError, RuntimeError):
            return None

    async def repair(
        self,
        plan: EvidenceReadPlan,
        reads: dict[RecordKind, ClinicalRead],
        read: Callable[[RecordKind], ClinicalRead],
        verify: Callable[[], None],
        deadline: float,
    ) -> tuple[str, ...]:
        candidates = tuple(kind for kind in plan.required if reads[kind]["state"] == "offline")
        if len(plan.required) < 2 or not candidates or deadline <= time.monotonic():
            return ()
        with move_on_after(max(0, deadline - time.monotonic())) as verified:
            await to_thread.run_sync(verify, abandon_on_cancel=True)
        if verified.cancel_called:
            return ("repair:budget",)
        priority = max(candidates, key=lambda source: plan.requirements[source])
        outcomes = {"sources": [
            {"kind": kind, "state": reads[kind]["state"], "requirements": plan.requirements[kind]}
            for kind in plan.required
        ], "candidates": list(candidates), "tool_budget": 1}
        # Models share a deadline that leaves time for the one hospital read.
        model_deadline = deadline - REPAIR_READ_RESERVE_SECONDS
        receipts = []
        if len(candidates) > 1 and self.planner:
            choice = await self._pick(self.planner, PLAN_PROMPT, outcomes, candidates, model_deadline)
            planned = next((kind for kind in candidates if kind == choice), None)
            receipts.append("planner:used" if planned else "planner:fallback")
            if planned:
                priority = planned
        if len(candidates) > 1 and self.reviewer:
            choice = await self._pick(self.reviewer, REVIEW_PROMPT, {**outcomes, "suggested": priority},
                                      (*candidates, ""), model_deadline)
            receipts.append("reviewer:used" if choice is not None else "reviewer:fallback")
            if choice == "":
                return (*receipts, "repair:stopped")
            selected = next((kind for kind in candidates if kind == choice), None)
            if selected:
                priority = selected
        if deadline <= time.monotonic():
            return (*receipts, "repair:budget")
        recovered = await self.read_source(read, priority, verify, deadline)
        if recovered["state"] != "busy":
            reads[priority] = recovered
        return (*receipts, f"repair:{priority}:{recovered['state']}")


async def execute_evidence_plan(
    plan: EvidenceReadPlan,
    read: Callable[[RecordKind], Awaitable[ClinicalRead]],
) -> dict[RecordKind, ClinicalRead]:
    results = await asyncio.gather(*(read(kind) for kind in plan.required))
    return dict(zip(plan.required, results, strict=True))
