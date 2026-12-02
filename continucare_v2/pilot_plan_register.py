"""Look up signed follow-up plan revisions from a known case number."""

from __future__ import annotations

import re
import sqlite3
from typing import TYPE_CHECKING

from .store import WorkflowError

if TYPE_CHECKING:
    from .pilot_store import PilotStore

PAGE_SIZE = 10


def _valid_revision(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,18}", value)) and int(value) <= 2**63 - 1


def register_visit(
    store: PilotStore, db: sqlite3.Connection, actor: sqlite3.Row, namespace: str, number: str,
) -> sqlite3.Row:
    terminal = actor["role"] == "terminal"
    params = {"prefix": number + "*", "actor": actor["id"], "terminal": terminal, "namespace": namespace}
    candidates = db.execute(
        """SELECT v.id,v.revision,v.withdrawn,
                  CASE WHEN v.withdrawn THEN EXISTS (
                      SELECT 1 FROM followup_backup_current b WHERE b.visit_id=v.id AND b.revision=v.revision
                  ) ELSE 0 END AS backup
           FROM visits v JOIN visit_staffing t ON t.visit_id=v.id
           LEFT JOIN hospital_plan_sources h ON h.visit_id=v.id AND h.revision=v.revision
           WHERE v.id GLOB :prefix
           AND (:terminal OR v.coordinator_id=:actor OR t.nurse_id=:actor)
           AND (h.visit_id IS NULL OR h.namespace=:namespace)""", params,
    )
    match = None
    for candidate in candidates:
        if not terminal:
            # Includes the current hospital roster and backup-recovery access rules.
            try:
                store._visit(db, actor, candidate["id"])
            except WorkflowError as problem:
                if problem.status == 404:
                    continue
                raise
        if match is not None:
            raise WorkflowError(409, "有多个可访问的随访使用这个短编号，请核对完整编号。")
        match = candidate
    if match is None:
        raise WorkflowError(404, "找不到可核对的计划签发登记。")
    return match


def read_plan_register(
    store: PilotStore, token: str, namespace: str, number: str, source: str = "all", before: str = "",
    *, revision: str = "",
) -> dict:
    with store.tx() as db:
        actor = store._actor(db, token, ("terminal", "doctor", "nurse"))
        number = number.strip().lower()
        if not re.fullmatch(r"(?:[0-9a-f]{12}|[0-9a-f]{32})", number):
            raise WorkflowError(400, "请输入 12 位随访编号或完整编号。")
        if source not in ("all", "hospital", "manual"):
            raise WorkflowError(400, "请选择有效的计划来源。")
        if before and not _valid_revision(before):
            raise WorkflowError(400, "翻页版次无效，请重新查看登记。")
        if revision and (before or not _valid_revision(revision)):
            raise WorkflowError(400, "请输入有效的签发版次，指定版次时无需翻页。")
        match = register_visit(store, db, actor, namespace, number)
        params = {"actor": actor["id"], "terminal": actor["role"] == "terminal", "namespace": namespace}
        if revision:
            bound, through, limit = "=", int(revision), 1
        else:
            bound = "<="
            through = min(match["revision"], int(before) - 1) if before else match["revision"]
            limit = PAGE_SIZE + 1
        rows = db.execute(
            f"""SELECT p.revision,p.published_at,p.appointment,
                      CASE WHEN h.visit_id IS NULL THEN 'manual' ELSE 'hospital' END AS source
               FROM plans p LEFT JOIN hospital_plan_sources h ON h.visit_id=p.visit_id AND h.revision=p.revision
               WHERE p.visit_id=:visit AND p.revision{bound}:through
               AND (h.visit_id IS NULL OR (h.namespace=:namespace AND (:terminal OR EXISTS (
                   SELECT 1 FROM hospital_followup_scope s
                   WHERE s.account_id=:actor AND s.namespace=h.namespace AND s.subject=h.subject))))
               AND (:source='all' OR (:source='manual' AND h.visit_id IS NULL)
                                  OR (:source='hospital' AND h.visit_id IS NOT NULL))
               ORDER BY p.revision DESC LIMIT :limit""",
            {**params, "visit": match["id"], "through": through,
             "source": source, "limit": limit},
        ).fetchall()
        entries = [dict(row) for row in rows[:PAGE_SIZE]]
        return {"visit": match["id"], "latest_revision": match["revision"], "withdrawn": bool(match["withdrawn"]),
                "backup_stopped": bool(match["backup"]), "entries": entries,
                "next_before": entries[-1]["revision"] if len(rows) > PAGE_SIZE else None}
