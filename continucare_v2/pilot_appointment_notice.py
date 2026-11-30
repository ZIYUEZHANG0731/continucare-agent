"""Record a human follow-up after provisional paper discharge guidance."""

import json
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .store import WorkflowError, utc_now

if TYPE_CHECKING:
    from .pilot_store import PilotStore


def pending_notices(db: sqlite3.Connection, visits: list[str]) -> dict[str, dict]:
    if not visits:
        return {}
    rows = db.execute(
        """SELECT n.visit_id,n.cycle,n.revision,n.action,n.recorded_at AS at,a.label AS author
           FROM followup_appointment_notice_pending n JOIN accounts a ON a.id=n.actor_id
           WHERE n.visit_id IN (SELECT value FROM json_each(?))""",
        (json.dumps(visits),),
    )
    return {row["visit_id"]: {key: row[key] for key in ("cycle", "revision", "action", "at", "author")} for row in rows}


def attach_pending_notices(db: sqlite3.Connection, visits: list[dict]) -> None:
    active = pending_notices(db, [visit["id"] for visit in visits])
    for visit in visits:
        if notice := active.get(visit["id"]):
            visit["appointment_notice"] = notice


def latest_notice(db: sqlite3.Connection, visit: str) -> dict | None:
    row = db.execute(
        """SELECT n.cycle,n.revision,n.action,n.recorded_at AS at,a.label AS author
           FROM followup_appointment_notice_events n JOIN accounts a ON a.id=n.actor_id
           WHERE n.visit_id=? ORDER BY n.sequence DESC LIMIT 1""",
        (visit,),
    ).fetchone()
    return dict(row) if row else None


@dataclass(frozen=True)
class NoticeCommand:
    revision: int
    assignment: str
    cycle: str
    action: str
    source: str
    request_id: str


class AppointmentNotices:
    def __init__(self, store: "PilotStore"):
        self.store = store

    @staticmethod
    def _saved(db: sqlite3.Connection, actor: sqlite3.Row, visit: str, command: NoticeCommand) -> dict | None:
        saved = db.execute("SELECT * FROM followup_appointment_notice_events WHERE request_id=?", (command.request_id,)).fetchone()
        if saved is None:
            return None
        cycle = command.request_id if command.action == "open" else command.cycle
        keys = ("actor_id", "visit_id", "cycle", "revision", "assignment", "action", "source")
        expected = (actor["id"], visit, cycle, command.revision, command.assignment, command.action, command.source)
        if tuple(saved[key] for key in keys) != expected:
            raise WorkflowError(409, "这次请求已用于另一项补告知操作。")
        return {"saved": True, "cycle": cycle, "action": saved["action"],
                "at": saved["recorded_at"], "author": actor["label"]}

    def replay(self, token: str, visit: str, command: NoticeCommand) -> dict | None:
        with self.store.tx() as db:
            actor = self.store._actor(db, token, "nurse")
            self.store._visit(db, actor, visit)
            return self._saved(db, actor, visit, command)

    def record(self, token: str, visit: str, command: NoticeCommand, *, checked_at: str | None = None) -> dict:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "nurse")
            row = self.store._visit(db, actor, visit)
            if saved := self._saved(db, actor, visit, command):
                return saved
            if row["revision"] != command.revision or self.store._staff_assignment(db, row, actor) != command.assignment:
                raise WorkflowError(409, "安排或负责护士已变动，请重读补告知待办。")
            self.store._require_recovered_plan(db, row)
            pending = db.execute("SELECT cycle FROM followup_appointment_notice_pending WHERE visit_id=?", (visit,)).fetchone()
            if command.action == "open":
                self.store._plan_open(row, command.revision)
                if pending:
                    raise WorkflowError(409, "这条随访已有待补告知，请继续处理原事项。")
                cycle = command.request_id
            else:
                if not pending or pending["cycle"] != command.cycle:
                    raise WorkflowError(409, "待补告知事项已变化，请重新读取。")
                cycle = command.cycle
            if command.action == "informed":
                self.store._plan_open(row, command.revision)
                bound = self.store._bound_source(db, visit, command.revision)
                if not checked_at or (command.source == "current" and
                                      (not bound or not self.store._bound_granted(db, row, bound))):
                    raise WorkflowError(409, "请先核对最新签署的复诊安排。")
            if command.action == "stopped":
                try:
                    self.store._plan_open(row, command.revision)
                except WorkflowError:
                    pass  # The current revision was checked above.
                else:
                    raise WorkflowError(409, "复诊随访仍在进行，请继续保留补告知待办。")
            recorded_at = utc_now()
            db.execute(
                """INSERT INTO followup_appointment_notice_events
                   (request_id,cycle,visit_id,revision,actor_id,assignment,action,source,verified_at,recorded_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (command.request_id, cycle, visit, command.revision, actor["id"], command.assignment,
                 command.action, command.source, checked_at, recorded_at),
            )
            return {"saved": True, "cycle": cycle, "action": command.action, "at": recorded_at, "author": actor["label"]}
