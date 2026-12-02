"""Read a booking and the nurse's evidence for that exact callback."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .pilot_plan_register import register_visit
from .store import WorkflowError

if TYPE_CHECKING:
    from .pilot_store import PilotStore


PAGE_SIZE = 10
SHANGHAI = ZoneInfo("Asia/Shanghai")

# New bookings carry the signing revision under which the nurse saved them.
# For older rows the patient's identity is unambiguous only in a manual-only episode.
BOOKING_SCOPE = """
    LEFT JOIN followup_callback_booking_plans p ON p.booking_id=b.id AND p.visit_id=t.visit_id
    LEFT JOIN hospital_plan_sources original ON original.visit_id=p.visit_id AND original.revision=p.revision
    LEFT JOIN hospital_plan_sources current ON current.visit_id=v.id AND current.revision=v.revision
"""
SAME_SUBJECT = """
    ((p.booking_id IS NOT NULL AND ((original.visit_id IS NULL AND current.visit_id IS NULL)
       OR (original.namespace=current.namespace AND original.subject=current.subject)))
     OR (p.booking_id IS NULL AND NOT EXISTS (SELECT 1 FROM hospital_plan_sources h WHERE h.visit_id=t.visit_id)))
"""


def booking_matches_current_plan(db: sqlite3.Connection, visit: str, booking: str) -> bool:
    return db.execute(
        f"""SELECT 1 FROM followup_cadence_callbacks b JOIN followup_cadence_tasks t ON t.id=b.task_id
            JOIN visits v ON v.id=t.visit_id {BOOKING_SCOPE}
            WHERE b.id=? AND v.id=? AND {SAME_SUBJECT}""", (booking, visit),
    ).fetchone() is not None


def read_callback_register(
    store: PilotStore, token: str, namespace: str, visit: str, day: str, before: str = "",
) -> dict:
    with store.tx() as db:
        actor = store._actor(db, token, ("terminal", "doctor", "nurse"))
        case = register_visit(store, db, actor, namespace, visit)
        try:
            requested = date.fromisoformat(day)
            if requested.isoformat() != day:
                raise ValueError
            midnight = datetime.combine(requested, time.min, SHANGHAI)
            start = midnight.astimezone(UTC).isoformat(timespec="milliseconds")
            end = (midnight + timedelta(days=1)).astimezone(UTC).isoformat(timespec="milliseconds")
        except (ValueError, OverflowError):
            raise WorkflowError(400, "请输入有效的原预约日期（北京时间）。") from None
        params = {"visit": visit, "start": start, "end": end, "before": before, "limit": PAGE_SIZE + 1}
        rows = db.execute(
            f"""SELECT b.id,b.next_at AS scheduled_for,b.at AS booked_at,n.label AS booked_by,
                       action.at AS completed_at,signer.label AS completed_by,
                       last.disposition,attempt.at AS attempted_at,caller.label AS attempted_by
                FROM followup_cadence_tasks t JOIN visits v ON v.id=t.visit_id
                JOIN followup_cadence_callbacks b ON b.task_id=t.id JOIN accounts n ON n.id=b.nurse_id
                {BOOKING_SCOPE}
                LEFT JOIN followup_callback_booking_completions done ON done.booking_id=b.id
                LEFT JOIN followup_cadence_actions action ON action.id=done.action_id AND action.task_id=t.id
                     AND action.outcome='contacted'
                LEFT JOIN accounts signer ON signer.id=action.actor_id
                LEFT JOIN followup_cadence_callback_dispositions last ON last.action_id=(
                    SELECT d.action_id FROM followup_cadence_callback_dispositions d
                    JOIN followup_cadence_actions a ON a.id=d.action_id
                    WHERE d.callback_id=b.id AND a.task_id=t.id AND a.outcome='no_answer'
                    ORDER BY a.rowid DESC LIMIT 1
                )
                LEFT JOIN followup_cadence_actions attempt ON attempt.id=last.action_id
                LEFT JOIN accounts caller ON caller.id=attempt.actor_id
                WHERE t.visit_id=:visit AND t.kind='contact' AND b.next_at>=:start AND b.next_at<:end
                    AND {SAME_SUBJECT} AND (:before='' OR b.rowid<(
                         SELECT prev.rowid FROM followup_cadence_callbacks prev
                         JOIN followup_cadence_tasks pt ON pt.id=prev.task_id
                         WHERE prev.id=:before AND pt.visit_id=:visit AND prev.next_at>=:start AND prev.next_at<:end))
                ORDER BY b.rowid DESC LIMIT :limit""", params,
        ).fetchall()
        entries = [dict(row) for row in rows[:PAGE_SIZE]]
        return {"visit": case["id"], "day": day, "withdrawn": bool(case["withdrawn"]),
                "backup_stopped": bool(case["backup"]), "entries": entries,
                "next_before": entries[-1]["id"] if len(rows) > PAGE_SIZE else None}
