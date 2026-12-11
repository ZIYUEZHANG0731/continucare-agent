"""Read the original hospital terminal receipts for changes of responsibility."""

from __future__ import annotations

import re
from contextlib import nullcontext
from typing import TYPE_CHECKING

from .pilot_plan_register import register_visit
from .pilot_shift import HandoffSnapshot, _window_time
from .store import WorkflowError

if TYPE_CHECKING:
    from .pilot_store import PilotStore

PAGE_SIZE = 10


def read_handoff_register(
    store: PilotStore, token: str, namespace: str, *, visit: str = "", start: str = "",
    end: str = "", before: str | int | None = "", role: str = "", request_id: str = "",
    snapshot: HandoffSnapshot | None = None,
) -> dict:
    with (store.tx() if snapshot is None else nullcontext(snapshot.db)) as db:
        actor = store._actor(db, token, "terminal")
        if role not in ("", "nurse", "doctor") or (request_id and not re.fullmatch(r"[a-f0-9]{32}", request_id)):
            raise WorkflowError(400, "请核对登记岗位和原请求号。")
        visit = visit.strip().lower()
        if visit and not re.fullmatch(r"(?:[0-9a-f]{12}|[0-9a-f]{32})", visit):
            raise WorkflowError(400, "请输入 12 位随访编号或完整编号。")
        if bool(start) != bool(end) or not (visit or start):
            raise WorkflowError(400, "请输入随访编号或完整的北京时间班次起止时点。")
        first = _window_time(start) if start else None
        last = _window_time(end) if end else None
        if first and last and first >= last:
            raise WorkflowError(400, "结束时间需要晚于开始时间。")
        cursor = None
        if before is not None and before != "":
            if not re.fullmatch(r"[1-9][0-9]{0,18}", str(before)) or int(before) > 2**63 - 1:
                raise WorkflowError(400, "翻页编号无效，请重新查看交班登记。")
            cursor = int(before)

        case = register_visit(store, db, actor, namespace, visit) if visit else None
        params = {"visit": case["id"] if case else None, "namespace": namespace, "before": cursor,
                  "first": first, "last": last, "role": role, "request_id": request_id, "limit": PAGE_SIZE + 1}
        # The saved basis preserves the signing revision even before signatures existed.
        # Link to that specific plan as well as today's source to avoid crossing a changed patient binding.
        scope = """
            FROM followup_staff_transfers t
            JOIN visits v ON v.id=t.visit_id
            JOIN plans p ON p.visit_id=t.visit_id
                AND p.revision=CAST(substr(t.basis,1,instr(t.basis,':')-1) AS INTEGER)
                AND substr(t.basis,1,instr(t.basis,':')-1)=CAST(p.revision AS TEXT)
            LEFT JOIN hospital_plan_sources original ON original.visit_id=p.visit_id AND original.revision=p.revision
            LEFT JOIN hospital_plan_sources current ON current.visit_id=v.id AND current.revision=v.revision
        """
        visibility = f"""
            WHERE t.previous_owner<>t.new_owner
              AND ((current.visit_id IS NULL AND original.visit_id IS NULL)
                   OR (current.namespace=:namespace AND original.namespace=current.namespace
                       AND original.subject=current.subject))
              {"AND t.visit_id=:visit" if case else ""}
              {"AND t.role=:role" if role else ""}
              {"AND t.request_id=:request_id" if request_id else ""}
        """
        unknown = db.execute(
            f"""SELECT count(*) {scope} {visibility}
                AND NOT EXISTS (SELECT 1 FROM followup_handoff_signatures sig WHERE sig.transfer_sequence=t.sequence)
                AND NOT EXISTS (SELECT 1 FROM followup_callback_handoffs cb WHERE cb.transfer_sequence=t.sequence)""", params,
        ).fetchone()[0]
        # Each source has its own time index. Legacy callback times only apply without a signed receipt.
        window_filter = """
            AND t.sequence IN (
                SELECT transfer_sequence FROM followup_handoff_signatures WHERE assigned_at>=:first AND assigned_at<:last
                UNION ALL
                SELECT cb.transfer_sequence FROM followup_callback_handoffs cb WHERE cb.assigned_at>=:first AND cb.assigned_at<:last
                    AND NOT EXISTS (SELECT 1 FROM followup_handoff_signatures s WHERE s.transfer_sequence=cb.transfer_sequence)
            )
        """ if first else ""
        rows = db.execute(
            f"""SELECT t.sequence,t.visit_id,t.request_id,t.role,t.actor_id,sig.actor_label,
                       t.previous_owner,sig.previous_owner_label,t.new_owner,sig.new_owner_label,
                       p.revision AS plan_revision,coalesce(sig.assigned_at,cb.assigned_at) AS assigned_at,
                       CASE WHEN sig.transfer_sequence IS NOT NULL THEN 'transfer'
                            WHEN cb.transfer_sequence IS NOT NULL THEN 'callback_handoff' ELSE 'unknown' END AS time_source,
                       v.withdrawn,EXISTS(SELECT 1 FROM followup_backup_current b WHERE v.withdrawn
                           AND b.visit_id=v.id AND b.revision=v.revision) AS backup_stopped
                {scope}
                LEFT JOIN followup_handoff_signatures sig ON sig.transfer_sequence=t.sequence
                LEFT JOIN followup_callback_handoffs cb ON cb.transfer_sequence=t.sequence
                {visibility} {window_filter}
                {"AND t.sequence<:before" if cursor is not None else ""}
                ORDER BY t.sequence DESC LIMIT :limit""", params,
        ).fetchall()
        entries = [{**dict(row), "withdrawn": bool(row["withdrawn"]), "backup_stopped": bool(row["backup_stopped"])}
                   for row in rows[:PAGE_SIZE]]
        return {"visit": case["id"] if case else None, "start": first, "end": last, "timezone": "Asia/Shanghai",
                "withdrawn": bool(case["withdrawn"]) if case else None, "backup_stopped": bool(case["backup"]) if case else None,
                "unknown_time_count": unknown, "entries": entries,
                "next_before": entries[-1]["sequence"] if len(rows) > PAGE_SIZE else None}
