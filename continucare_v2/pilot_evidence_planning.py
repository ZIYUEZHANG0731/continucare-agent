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
SOURCE_RESERVE = 2
PLAN_PROMPT = (
    "Prioritize one additional authorized evidence read after a transient outage. "
    "Choose a candidate covering the highest number of pending requirements. "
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
        per_source = max(1, SOURCE_SLOTS - SOURCE_RESERVE)
        self._slots_by_source = {kind: BoundedSemaphore(per_source) for kind in ("record", "followup")}

    async def read_source(
        self, read: Callable[[RecordKind], ClinicalRead], kind: RecordKind,
        verify: Callable[[], None], deadline: float,
    ) -> ClinicalRead:
        def unavailable(state: str = "offline") -> ClinicalRead:
            return {"state": state, "excerpts": [], "read_at": ""}

        def dispatch() -> ClinicalRead:
            if time.monotonic() >= deadline:
                return unavailable()
            slots = self._slots_by_source[kind]
            if not slots.acquire(blocking=False):
                return unavailable("busy")
            try:
                if not self._source_slots.acquire(blocking=False):
                    return unavailable("busy")
                try:
                    # Scope and capacity stay with the worker until its read actually returns.
                    verify()
                    return read(kind) if time.monotonic() < deadline else unavailable()
                finally:
                    self._source_slots.release()
            finally:
                slots.release()

        with move_on_after(max(0, deadline - time.monotonic())) as limit:
            response = await to_thread.run_sync(dispatch, abandon_on_cancel=True)
            if not limit.cancel_called:
                return response
        return unavailable()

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
                if not limit.cancel_called and isinstance(response, dict) and set(response) == {"retry"}:
                    value = response["retry"]
                    return value if isinstance(value, str) and value in allowed else None
        except (OSError, ValueError, TypeError, RuntimeError):
            return None
        return None

    async def repair(
        self,
        plan: EvidenceReadPlan,
        reads: dict[RecordKind, ClinicalRead],
        read: Callable[[RecordKind], ClinicalRead],
        verify: Callable[[], None],
        deadline: float,
    ) -> tuple[str, ...]:
        candidates: tuple[RecordKind, ...] = tuple(kind for kind in plan.required if reads[kind]["state"] == "offline")
        if len(plan.required) < 2 or not candidates or deadline <= time.monotonic():
            return ()
        with move_on_after(max(0, deadline - time.monotonic())) as verified:
            await to_thread.run_sync(verify, abandon_on_cancel=True)
        if verified.cancel_called:
            return ("repair:budget",)
        priority: RecordKind = max(candidates, key=lambda source: (plan.requirements[source], source == "record"))
        leaders: tuple[RecordKind, ...] = tuple(
            kind for kind in candidates if plan.requirements[kind] == plan.requirements[priority]
        )
        outcomes = {"sources": [
            {"kind": kind, "state": reads[kind]["state"], "requirements": plan.requirements[kind]}
            for kind in plan.required
        ], "candidates": list(candidates), "tool_budget": 1}
        # Models share a deadline that leaves time for the one hospital read.
        model_deadline = deadline - REPAIR_READ_RESERVE_SECONDS
        receipts = []
        if len(leaders) > 1 and self.planner:
            choice = await self._pick(self.planner, PLAN_PROMPT, outcomes, candidates, model_deadline)
            proposed: RecordKind | None = next((kind for kind in leaders if kind == choice), None)
            receipts.append("planner:used" if proposed else "planner:rejected" if choice else "planner:fallback")
            if proposed:
                priority = proposed
        if len(candidates) > 1 and self.reviewer:
            choice = await self._pick(self.reviewer, REVIEW_PROMPT, {**outcomes, "suggested": priority},
                                      (*candidates, ""), model_deadline)
            if choice == "":
                return (*receipts, "reviewer:used", "repair:stopped")
            selected: RecordKind | None = next((kind for kind in leaders if kind == choice), None)
            receipts.append("reviewer:used" if selected else "reviewer:rejected" if choice else "reviewer:fallback")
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
