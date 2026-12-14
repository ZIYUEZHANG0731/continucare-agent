"""Bounded selection from server-provided options, with no model-supplied arguments."""

import time
from threading import BoundedSemaphore

from anyio import move_on_after, to_thread

from .handoff_review import Planner


async def choose(
    model: Planner, prompt: str, observations: dict, allowed: tuple[str, ...], *,
    key: str, slots: BoundedSemaphore, deadline: float, timeout: float,
) -> str | None:
    remaining = min(timeout, deadline - time.monotonic())
    if remaining <= 0:
        return None

    def complete() -> object:
        budget = min(timeout, deadline - time.monotonic())
        if budget <= 0 or not slots.acquire(blocking=False):
            return None
        try:
            return model.complete_json(prompt, observations, timeout=budget)
        finally:
            # A timed-out worker still holds its slot until the provider returns.
            slots.release()

    try:
        with move_on_after(remaining) as limit:
            response = await to_thread.run_sync(complete, abandon_on_cancel=True)
            if not limit.cancel_called and isinstance(response, dict) and set(response) == {key}:
                value = response[key]
                return value if isinstance(value, str) and value in allowed else None
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    return None
