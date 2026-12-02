"""Patient-facing prior dates with an exact-version display receipt."""

import hmac
import sqlite3

from .pilot_store import PilotStore
from .store import WorkflowError, utc_now

HISTORY_LIMIT = 5


def _access_cycle(store: PilotStore, db: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    if row["nurse_id"]:
        return store._invitation_version(db, row)
    # Legacy coordinator plans don't have invitation records. The backup and
    # reissue events delimit which account credential could access the date.
    snapshot = db.execute("SELECT id FROM followup_backup_snapshots ORDER BY rowid DESC LIMIT 1").fetchone()
    reissue = db.execute(
        "SELECT coalesce(max(id),0) FROM access_events WHERE visit_id=? AND action='reissued_patient_access'",
        (row["id"],),
    ).fetchone()[0]
    return f"coordinator:{snapshot['id'] if snapshot else ''}:{reissue}"


def _plan_scope(
    store: PilotStore, db: sqlite3.Connection, token: str, visit: str, revision: int, namespace: str,
) -> tuple[str, str, str | None] | None:
    actor = store._actor(db, token, "patient")
    row = store._visit(db, actor, visit)
    store._plan_open(row, revision)
    cycle = _access_cycle(store, db, row)
    bound = store._bound_source(db, visit, revision)
    if cycle is None or (bound and (bound["namespace"] != namespace or not store._bound_granted(db, row, bound))):
        return None
    return actor["id"], cycle, bound["subject"] if bound else None


def _proof(db: sqlite3.Connection, token: str, visit: str, revision: int, cycle: str) -> bytes:
    secret = db.execute("SELECT secret FROM followup_plan_display_seed WHERE id=1").fetchone()[0]
    return hmac.digest(secret, f"patient-plan-display:{token}:{visit}:{revision}:{cycle}".encode(), "sha256").hex().encode()


def issue_plan_display_proof(store: PilotStore, token: str, visit: str, revision: int, namespace: str) -> dict[str, str]:
    """Attach a proof only to an authorized, already projected date."""
    with store.tx() as db:
        scope = _plan_scope(store, db, token, visit, revision, namespace)
        if scope is None:
            return {}
        _, cycle, _ = scope
        return {"plan_display_proof": _proof(db, token, visit, revision, cycle).decode()}


def record_plan_display(store: PilotStore, token: str, visit: str, revision: int, proof: str, namespace: str) -> None:
    with store.tx(write=True) as db:
        scope = _plan_scope(store, db, token, visit, revision, namespace)
        if scope is None:
            raise WorkflowError(409, "当前患者入口无法核对这份复诊安排。")
        patient, cycle, _ = scope
        if not hmac.compare_digest(proof.encode(), _proof(db, token, visit, revision, cycle)):
            raise WorkflowError(409, "请更新计划后再查看这份安排。")
        db.execute(
            """INSERT INTO followup_plan_displays(visit_id,revision,patient_id,access_cycle,displayed_at)
               VALUES (?,?,?,?,?) ON CONFLICT (visit_id,patient_id,access_cycle,revision) DO NOTHING""",
            (visit, revision, patient, cycle, utc_now()),
        )


def read_patient_plan_history(store: PilotStore, token: str, visit: str, revision: int, namespace: str) -> dict:
    with store.tx() as db:
        scope = _plan_scope(store, db, token, visit, revision, namespace)
        if scope is None:
            return {"entries": []}
        patient, cycle, subject = scope
        rows = db.execute(
            """SELECT p.appointment,p.published_at,
                      CASE WHEN h.visit_id IS NULL THEN 'manual' ELSE 'hospital' END AS source
               FROM followup_plan_displays d
               JOIN plans p ON p.visit_id=d.visit_id AND p.revision=d.revision
               LEFT JOIN hospital_plan_sources h ON h.visit_id=p.visit_id AND h.revision=p.revision
               WHERE d.visit_id=:visit AND d.patient_id=:patient AND d.access_cycle=:cycle
                 AND d.revision<:revision
                 AND ((:subject IS NULL AND h.visit_id IS NULL)
                      OR (h.namespace=:namespace AND h.subject=:subject))
               ORDER BY d.revision DESC LIMIT :limit""",
            {"visit": visit, "patient": patient, "cycle": cycle, "revision": revision,
             "namespace": namespace, "subject": subject, "limit": HISTORY_LIMIT},
        )
        return {"entries": [dict(entry) for entry in rows]}
