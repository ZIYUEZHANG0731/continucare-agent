"""Bind a patient history acknowledgement to the original projected item."""

import hmac
import sqlite3


def projection_proof(
    db: sqlite3.Connection, token: str, visit: str, revision: int, cycle: str, *, answer: int | None = None,
) -> str:
    secret = db.execute("SELECT secret FROM followup_plan_display_seed WHERE id=1").fetchone()[0]
    if answer is None:
        # Preserve the original date proof used by an already opened patient page.
        message = f"patient-plan-display:{token}:{visit}:{revision}:{cycle}"
    else:
        message = f"patient-question-display:{token}:{visit}:{revision}:{answer}:{cycle}"
    return hmac.digest(secret, message.encode(), "sha256").hex()
