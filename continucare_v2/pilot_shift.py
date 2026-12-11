"""Read-only work that may fall into a requested hospital handoff window."""

import re
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from .pilot_cadence import SHANGHAI, stamp
from .pilot_plan_register import register_visit
from .store import WorkflowError, utc_now

if TYPE_CHECKING:
    from .pilot_store import PilotStore


@dataclass(frozen=True)
class HandoffSnapshot:
    db: sqlite3.Connection
    as_of: str


def _window_time(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", value):
        raise WorkflowError(400, "请选择上海时间的交班起止时点。")
    try:
        return stamp(datetime.fromisoformat(value).replace(tzinfo=SHANGHAI))
    except (ValueError, OverflowError):
        raise WorkflowError(400, "请选择有效的交班时间。") from None


def _visible_schedules(visit: str) -> str:
    # A still-open contact can span plan revisions. Its actions have no independent
    # subject stamp, so every binding since the originating schedule must agree.
    return f"""visible_schedules AS (
        SELECT c.id FROM followup_cadences c JOIN visits v ON v.id=c.visit_id
        LEFT JOIN hospital_plan_sources current ON current.visit_id=v.id AND current.revision=v.revision
        WHERE (current.visit_id IS NULL OR current.namespace=:namespace)
          {"AND v.id=:visit" if visit else ""}
          AND NOT EXISTS (
              SELECT 1 FROM plans p LEFT JOIN hospital_plan_sources prior
                 ON prior.visit_id=p.visit_id AND prior.revision=p.revision
              WHERE p.visit_id=v.id AND p.revision BETWEEN c.revision AND v.revision
                AND (prior.namespace IS NOT current.namespace OR prior.subject IS NOT current.subject))
    ),"""


def _elapsed_checkins(
    db: sqlite3.Connection, first: str, last: str, observed: str, namespace: str | None, visit: str,
) -> dict:
    days = [datetime.fromisoformat(value).astimezone(SHANGHAI).date().isoformat() for value in (first, last)]
    scoped = _visible_schedules(visit) if namespace is not None else ""
    schedule_filter = "AND c.cadence_id IN (SELECT id FROM visible_schedules)" if scoped else ""
    totals = db.execute(
        f"""WITH {scoped} candidates AS (
               SELECT c.visit_id,s.day,s.cadence_id,s.cutoff_at,s.skipped_at,s.report_id,0 AS provisional
               FROM followup_cadence_slots s JOIN followup_cadences c ON c.id=s.cadence_id
               WHERE s.day BETWEEN :first_day AND :last_day
                 AND (s.report_id IS NOT NULL OR s.skipped_at IS NOT NULL OR s.contact_task IS NOT NULL)
               UNION ALL
               SELECT s.visit_id,s.day,s.cadence_id,s.cutoff_at,NULL,NULL,1
               FROM followup_cadence_pending_slots s
               WHERE s.day BETWEEN :first_day AND :last_day
           ), canonical AS (
               SELECT c.cutoff_at,
                      row_number() OVER (PARTITION BY c.visit_id,c.day ORDER BY c.provisional,c.cadence_id) AS occurrence,
                      min(f.at) OVER (PARTITION BY c.visit_id,c.day) AS reported_at,
                      min(c.skipped_at) OVER (PARTITION BY c.visit_id,c.day) AS skipped_at
               FROM candidates c LEFT JOIN followup_checkins f ON f.id=c.report_id
               JOIN visits v ON v.id=c.visit_id
               LEFT JOIN followup_backup_current recovery
                  ON recovery.visit_id=v.id AND recovery.revision=v.revision AND v.withdrawn
               WHERE recovery.visit_id IS NULL {schedule_filter}
           )
           SELECT count(*) AS total,
                  count(*) FILTER (WHERE skipped_at IS NULL AND reported_at<cutoff_at) AS on_time,
                  count(*) FILTER (WHERE skipped_at IS NULL AND reported_at>=cutoff_at) AS late,
                  count(*) FILTER (WHERE skipped_at IS NOT NULL) AS skipped,
                  count(*) FILTER (WHERE skipped_at IS NULL AND reported_at IS NULL) AS unreported
           FROM canonical WHERE occurrence=1 AND cutoff_at>=:start AND cutoff_at<:end AND cutoff_at<=:observed""",
        {"start": first, "end": last, "observed": observed, "first_day": days[0], "last_day": days[1],
         "namespace": namespace, "visit": visit},
    ).fetchone()
    return dict(totals)


def read_shift_window(
    store: "PilotStore", token: str, start: str, end: str, *, namespace: str | None = None, visit: str = "",
    snapshot: HandoffSnapshot | None = None,
) -> dict:
    with (store.tx() if snapshot is None else nullcontext(snapshot.db)) as db:
        actor = store._actor(db, token, "terminal")
        if visit:
            if namespace is None or not re.fullmatch(r"(?:[0-9a-f]{12}|[0-9a-f]{32})", visit):
                raise WorkflowError(400, "请输入 12 位随访编号或完整编号。")
            visit = register_visit(store, db, actor, namespace, visit)["id"]
        first, last = _window_time(start), _window_time(end)
        if first >= last:
            raise WorkflowError(400, "结束时间需要晚于开始时间。")
        observed = utc_now() if snapshot is None else snapshot.as_of
        totals = _elapsed_checkins(db, first, last, observed, namespace, visit)
        scoped = ""
        contacts = "followup_cadence_contact_state"
        slot_filter = pending_filter = ""
        if namespace is not None:
            scoped = _visible_schedules(visit) + """
                visible_contacts AS (
                    SELECT c.* FROM followup_cadence_contact_state c
                    JOIN followup_cadence_tasks t ON t.id=c.id
                    WHERE t.cadence_id IN (SELECT id FROM visible_schedules)
                ),"""
            contacts = "visible_contacts"
            slot_filter = "AND s.cadence_id IN (SELECT id FROM visible_schedules)"
            pending_filter = "AND cadence_id IN (SELECT id FROM visible_schedules)"
        rows = db.execute(
            f"""WITH {scoped} original_contact_cutoffs AS (
                   SELECT t.id AS task_id,s.cutoff_at,
                          row_number() OVER (PARTITION BY t.id,s.day ORDER BY s.cadence_id) AS occurrence
                   FROM followup_cadence_tasks t JOIN followup_cadence_slots s ON s.contact_task=t.id
                   WHERE t.kind='contact' AND t.closed_at IS NULL AND s.report_id IS NULL AND s.skipped_at IS NULL {slot_filter}
               ), contact_cutoffs AS (
                   SELECT task_id,min(cutoff_at) AS cutoff FROM original_contact_cutoffs
                   WHERE occurrence=1 AND cutoff_at>=:start AND cutoff_at<:end GROUP BY task_id
               ), events(visit_id,kind,at,contact_status,next_callback,last_no_answer) AS (
                   SELECT visit_id,CASE WHEN next_callback<:start THEN 'carried_callback' ELSE 'callback' END,
                          next_callback,NULL,NULL,
                          CASE WHEN last_attempt_outcome='no_answer' THEN last_attempt END
                   FROM {contacts}
                   WHERE closed_at IS NULL AND next_callback<:end
                     AND (next_callback>=:start OR next_callback<=:observed)
                   UNION ALL
                   SELECT visit_id,'cutoff',cutoff_at,NULL,NULL,NULL FROM followup_cadence_pending_slots
                   WHERE cutoff_at>=:start AND cutoff_at<:end {pending_filter}
                   UNION ALL
                   SELECT c.visit_id,'unscheduled',NULL,NULL,NULL,
                          CASE WHEN c.last_attempt_outcome='no_answer' THEN c.last_attempt END
                   FROM {contacts} c
                   WHERE c.closed_at IS NULL AND c.next_callback IS NULL AND c.last_attempt_outcome IN ('reached','no_answer')
                     AND NOT EXISTS (SELECT 1 FROM contact_cutoffs s WHERE s.task_id=c.id)
                   UNION ALL
                   SELECT c.visit_id,'carried_contact',min(s.cutoff_at),NULL,NULL,NULL
                   FROM {contacts} c JOIN original_contact_cutoffs s ON s.task_id=c.id
                   WHERE c.closed_at IS NULL AND c.next_callback IS NULL AND c.last_attempt_outcome IS NULL
                     AND s.occurrence=1 AND s.cutoff_at<:start AND s.cutoff_at<=:observed
                     AND NOT EXISTS (SELECT 1 FROM contact_cutoffs current WHERE current.task_id=c.id)
                   GROUP BY c.id,c.visit_id
                   UNION ALL
                   SELECT c.visit_id,'open_contact',s.cutoff,
                          CASE WHEN c.next_callback IS NOT NULL THEN 'booked'
                               WHEN c.last_attempt_outcome='reached' THEN 'awaiting_time'
                               WHEN c.last_attempt_outcome='no_answer' THEN 'not_reached' ELSE 'new' END,
                          CASE WHEN c.next_callback<:start OR c.next_callback>=:end THEN c.next_callback END,
                          CASE WHEN c.last_attempt_outcome='no_answer' THEN c.last_attempt END
                   FROM contact_cutoffs s JOIN {contacts} c ON c.id=s.task_id
                   WHERE c.closed_at IS NULL
               )
               SELECT v.id,v.nurse_id,a.label AS nurse,p.revoked_at IS NOT NULL AS patient_entry_stopped,e.kind,e.at,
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
            {"start": first, "end": last, "observed": observed, "namespace": namespace, "visit": visit},
        ).fetchall()
    cases: dict[str, dict] = {}
    for row in rows:
        item = cases.setdefault(row["id"], {
            "id": row["id"], "nurse_id": row["nurse_id"], "nurse": row["nurse"],
            "nurse_available": bool(row["nurse_available"]),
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
    return {"start": first, "end": last, "as_of": observed, "checkins": totals, "cases": list(cases.values())}
