"""Read-only work that may fall into a requested hospital handoff window."""

import re
from datetime import datetime
from typing import TYPE_CHECKING

from .pilot_cadence import SHANGHAI, stamp
from .store import WorkflowError, utc_now

if TYPE_CHECKING:
    from .pilot_store import PilotStore


def _window_time(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", value):
        raise WorkflowError(400, "请选择上海时间的交班起止时点。")
    try:
        return stamp(datetime.fromisoformat(value).replace(tzinfo=SHANGHAI))
    except (ValueError, OverflowError):
        raise WorkflowError(400, "请选择有效的交班时间。") from None


def read_shift_window(store: "PilotStore", token: str, start: str, end: str) -> dict:
    with store.tx() as db:
        store._actor(db, token, "terminal")
        first, last = _window_time(start), _window_time(end)
        if first >= last:
            raise WorkflowError(400, "结束时间需要晚于开始时间。")
        observed = utc_now()
        rows = db.execute(
            """WITH original_contact_cutoffs AS (
                   SELECT t.id AS task_id,s.cutoff_at,
                          row_number() OVER (PARTITION BY t.id,s.day ORDER BY s.cadence_id) AS occurrence
                   FROM followup_cadence_tasks t JOIN followup_cadence_slots s ON s.contact_task=t.id
                   WHERE t.kind='contact' AND t.closed_at IS NULL AND s.report_id IS NULL AND s.skipped_at IS NULL
               ), contact_cutoffs AS (
                   SELECT task_id,min(cutoff_at) AS cutoff FROM original_contact_cutoffs
                   WHERE occurrence=1 AND cutoff_at>=:start AND cutoff_at<:end GROUP BY task_id
               ), events(visit_id,kind,at,contact_status,next_callback,last_no_answer) AS (
                   SELECT visit_id,'callback',next_callback,NULL,NULL,
                          CASE WHEN last_attempt_outcome='no_answer' THEN last_attempt END
                   FROM followup_cadence_contact_state
                   WHERE closed_at IS NULL AND next_callback>=:start AND next_callback<:end
                   UNION ALL
                   SELECT visit_id,'cutoff',cutoff_at,NULL,NULL,NULL FROM followup_cadence_pending_slots
                   WHERE cutoff_at>=:start AND cutoff_at<:end
                   UNION ALL
                   SELECT c.visit_id,'unscheduled',NULL,NULL,NULL,
                          CASE WHEN c.last_attempt_outcome='no_answer' THEN c.last_attempt END
                   FROM followup_cadence_contact_state c
                   WHERE c.closed_at IS NULL AND c.next_callback IS NULL AND c.last_attempt_outcome IN ('reached','no_answer')
                     AND NOT EXISTS (SELECT 1 FROM contact_cutoffs s WHERE s.task_id=c.id)
                   UNION ALL
                   SELECT c.visit_id,'open_contact',s.cutoff,
                          CASE WHEN c.next_callback IS NOT NULL THEN 'booked'
                               WHEN c.last_attempt_outcome='reached' THEN 'awaiting_time'
                               WHEN c.last_attempt_outcome='no_answer' THEN 'not_reached' ELSE 'new' END,
                          CASE WHEN c.next_callback<:start OR c.next_callback>=:end THEN c.next_callback END,
                          CASE WHEN c.last_attempt_outcome='no_answer' THEN c.last_attempt END
                   FROM contact_cutoffs s JOIN followup_cadence_contact_state c ON c.id=s.task_id
                   WHERE c.closed_at IS NULL
               )
               SELECT v.id,a.label AS nurse,p.revoked_at IS NOT NULL AS patient_entry_stopped,e.kind,e.at,
                      e.contact_status,e.next_callback,e.last_no_answer,
                      a.revoked_at IS NULL AND (h.visit_id IS NULL OR s.account_id IS NOT NULL) AS nurse_available,
                      EXISTS (SELECT 1 FROM staff_roles r JOIN accounts b ON b.id=r.account_id
                         WHERE r.kind='nurse' AND b.revoked_at IS NULL AND b.id<>v.nurse_id AND
                         (h.visit_id IS NULL OR EXISTS (SELECT 1 FROM hospital_followup_scope grant
                             WHERE grant.account_id=b.id AND grant.namespace=h.namespace AND grant.subject=h.subject))
                      ) AS eligible_successor
               FROM events e JOIN followup_staffing_current v ON v.id=e.visit_id
               JOIN visits w ON w.id=v.id JOIN accounts p ON p.id=w.patient_id
               JOIN accounts a ON a.id=v.nurse_id
               LEFT JOIN hospital_plan_sources h ON h.visit_id=v.id AND h.revision=v.revision
               LEFT JOIN hospital_followup_scope s ON s.account_id=v.nurse_id AND s.namespace=h.namespace AND s.subject=h.subject
               LEFT JOIN followup_backup_current recovery ON recovery.visit_id=v.id AND recovery.revision=v.revision AND v.withdrawn
               WHERE recovery.visit_id IS NULL
               ORDER BY e.at IS NULL,e.at,v.id,e.kind""",
            {"start": first, "end": last},
        ).fetchall()
    cases: dict[str, dict] = {}
    for row in rows:
        item = cases.setdefault(row["id"], {
            "id": row["id"], "nurse": row["nurse"], "nurse_available": bool(row["nurse_available"]),
            "eligible_successor": bool(row["eligible_successor"]), "patient_entry_stopped": bool(row["patient_entry_stopped"]),
            "events": [],
        })
        event = {"kind": row["kind"], "at": row["at"], "elapsed": row["at"] is not None and row["at"] <= observed}
        if row["kind"] == "open_contact":
            event.update(contact_status=row["contact_status"], next_callback=row["next_callback"])
        if row["last_no_answer"]:
            event["last_attempt"] = row["last_no_answer"]
            if row["kind"] != "open_contact":
                event["contact_status"] = "not_reached"
        item["events"].append(event)
    return {"start": first, "end": last, "as_of": observed, "cases": list(cases.values())}
