"""SQLite case scope, immutable workflow facts, and atomic provenance."""

import hashlib
import json
import os
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from .agent import Proposal, advise, urgent_notice
from .care import (
    PLAN_VERSION,
    STEP_BY_ID,
    STEPS,
    CareEvent,
    Step,
    project,
    shared_progress,
)
from .harness import EvidenceContext, KnowledgeResult
from .knowledge import historical_citation

Role = Literal["patient", "nurse", "doctor"]
Action = Literal["confirmed", "handed_off", "replied"]
PEOPLE: dict[Role, str] = {"patient": "林宁", "nurse": "周敏", "doctor": "陈越"}
SESSION_AGE = 30 * 24 * 60 * 60
LIMIT = 100

SELECT_RECORD = """
    SELECT drafts.*, c.observations, c.questions, h.note, r.role AS reply_role, r.body,
           CASE WHEN r.record_id IS NOT NULL THEN 'answered'
                WHEN h.record_id IS NOT NULL THEN 'escalated'
                WHEN c.record_id IS NOT NULL THEN 'submitted'
                ELSE 'draft' END AS status
    FROM drafts
    LEFT JOIN confirmations c ON c.record_id = drafts.id
    LEFT JOIN handoffs h ON h.record_id = drafts.id
    LEFT JOIN replies r ON r.record_id = drafts.id
"""


class WorkflowError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def check_care_action(step: Step, status: object, action: str, detail: str, days: list[str]) -> None:
    patient_work = ("open", "later", "returned")
    available = {
        "check": patient_work, "uncheck": patient_work, "ask": patient_work,
        "finish": patient_work, "later": ("open", "later"),
        "resume": ("later", "done"), "answer": ("waiting",), "withdraw": ("waiting",),
    }
    if action not in available or status not in available[action]:
        raise WorkflowError(409, "这项准备目前无法执行此操作。")
    if action in {"check", "uncheck"} and detail not in dict(step.checklist):
        raise WorkflowError(400, "找不到这项准备材料。")
    if action in {"ask", "answer"} and not detail:
        raise WorkflowError(400, "请填写要发送的内容。")
    if action in {"finish", "resume", "withdraw"} and detail:
        raise WorkflowError(400, "此操作无需填写内容。")
    if action == "later" and detail not in days:
        raise WorkflowError(400, "请选择可用的提醒日期。")


@dataclass(frozen=True)
class Session:
    workspace: str
    role: Role


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDONLY, 0o600)
        os.close(fd)
        with closing(self.connect()) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'visits'").fetchone():
                raise ValueError("试点数据文件只能由已认证的试点服务打开。")
            db.execute("PRAGMA journal_mode = WAL")
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            for table in (
                "drafts", "confirmations", "handoffs", "replies", "events", "knowledge_runs",
                "care_step_events",
            ):
                for operation in ("UPDATE", "DELETE"):
                    schema += f"""
                        CREATE TRIGGER IF NOT EXISTS immutable_{table}_{operation.lower()}
                        BEFORE {operation} ON {table} BEGIN
                            SELECT RAISE(ABORT, 'immutable record');
                        END;
                    """
            db.executescript(f"BEGIN IMMEDIATE; {schema} COMMIT;")

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=4)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA recursive_triggers = ON")
        return db

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def start(self) -> str:
        token = secrets.token_urlsafe(32)
        workspace = uuid4().hex
        with self.transaction(write=True) as db:
            db.execute("INSERT INTO workspaces VALUES (?)", (workspace,))
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, 'patient', ?)",
                (token_hash(token), workspace, int(time.time()) + SESSION_AGE),
            )
            self._seed(db, workspace)
        return token

    def session(self, token: str) -> Session:
        with self.transaction() as db:
            return self._session(db, token)

    def _session(self, db: sqlite3.Connection, token: str, role: Role | None = None) -> Session:
        row = db.execute(
            "SELECT workspace_id, role FROM sessions WHERE token_hash = ? AND expires > ?",
            (token_hash(token), int(time.time())),
        ).fetchone()
        if row is None:
            raise WorkflowError(401, "演示会话已过期，请重新进入。")
        if role is not None and row["role"] != role:
            raise WorkflowError(403, "当前演示身份不能执行此操作。")
        return Session(row["workspace_id"], row["role"])

    def switch(self, token: str, role: Role) -> None:
        with self.transaction(write=True) as db:
            self._session(db, token)
            db.execute("UPDATE sessions SET role = ? WHERE token_hash = ?", (role, token_hash(token)))

    def state(self, token: str) -> dict[str, object]:
        with self.transaction() as db:
            session = self._session(db, token)
            rows = db.execute(
                SELECT_RECORD + """
                WHERE drafts.workspace_id = ?
                  AND (? = 'patient' OR c.record_id IS NOT NULL)
                  AND (? != 'doctor' OR h.record_id IS NOT NULL)
                ORDER BY drafts.created_at DESC, drafts.rowid DESC
                """,
                (session.workspace, session.role, session.role),
            )
            return {
                "role": session.role,
                "records": [self._project(db, row, session.role) for row in rows],
                "care": self._care(db, session),
            }

    @staticmethod
    def _care(db: sqlite3.Connection, session: Session) -> dict[str, object]:
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        tasks = []
        for step in STEPS:
            if session.role not in ("patient", step.recipient):
                continue
            events = Store._care_events(db, session.workspace, step.id)
            task = project(step, events, today)
            if session.role != "patient":
                first_ask = next((event["version"] for event in events if event["action"] == "ask"), None)
                if first_ask is None:
                    continue
                shared_status, shared = shared_progress(events)
                task["events"] = shared
                task["status"] = shared_status
                if shared_status != "waiting":
                    task.pop("version")
                task.pop("checklist")
                task.pop("review_on")
            tasks.append(task)
        return {
            "steps": tasks,
            "review_options": [(today + timedelta(days=days)).isoformat() for days in (1, 2)],
        }

    @staticmethod
    def _care_events(db: sqlite3.Connection, workspace: str, step: str) -> list[CareEvent]:
        rows = db.execute(
            """SELECT version, action, actor, detail, occurred_at FROM care_step_events
               WHERE workspace_id = ? AND plan_version = ? AND step_id = ? ORDER BY version""",
            (workspace, PLAN_VERSION, step),
        )
        return [cast(CareEvent, dict(row)) for row in rows]

    def advance_care(
        self, token: str, step_id: str, version: int, request_id: str, action: str, detail: str,
    ) -> None:
        step = STEP_BY_ID.get(step_id)
        if step is None:
            raise WorkflowError(404, "找不到这项复诊准备。")
        with self.transaction(write=True) as db:
            actor = self._session(db, token, step.recipient if action == "answer" else "patient")
            request = (PLAN_VERSION, step.id, version, action, actor.role, detail)
            replay = db.execute(
                """SELECT plan_version, step_id, expected_version, action, actor, detail
                   FROM care_step_events WHERE workspace_id = ? AND request_id = ?""",
                (actor.workspace, request_id),
            ).fetchone()
            if replay is not None:
                if tuple(replay) != request:
                    raise WorkflowError(409, "同一请求标识已经用于另一项操作。")
                return
            events = self._care_events(db, actor.workspace, step_id)
            if action == "answer" and not any(event["action"] == "ask" for event in events):
                raise WorkflowError(404, "找不到可访问的协助请求。")
            if version != len(events):
                raise WorkflowError(409, "这项准备已更新，请刷新后继续。")
            today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
            status = project(step, events, today)["status"]
            days = [(today + timedelta(days=days)).isoformat() for days in (1, 2)]
            check_care_action(step, status, action, detail, days)
            if version >= LIMIT:
                raise WorkflowError(409, "这项示例已达到记录上限。")
            db.execute(
                """INSERT INTO care_step_events (
                       workspace_id, request_id, plan_version, step_id, expected_version,
                       action, actor, detail, version, occurred_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (actor.workspace, request_id, *request, version + 1, utc_now()),
            )

    def draft(self, token: str, request_id: str, original: str, proposal: Proposal) -> str:
        with self.transaction(write=True) as db:
            session = self._session(db, token, "patient")
            existing = db.execute(
                "SELECT id, original FROM drafts WHERE workspace_id = ? AND request_id = ?",
                (session.workspace, request_id),
            ).fetchone()
            if existing:
                if existing["original"] != original:
                    raise WorkflowError(409, "此草稿请求已用于另一条记录。")
                return existing["id"]
            count = db.execute(
                "SELECT count(*) FROM drafts WHERE workspace_id = ?", (session.workspace,)
            ).fetchone()[0]
            if count >= LIMIT:
                raise WorkflowError(409, "此演示工作区的记录已满。")
            record = uuid4().hex
            created = utc_now()
            self._insert_draft(db, record, session.workspace, request_id, original, proposal, created)
            return record

    def evidence_history(self, token: str) -> list[dict[str, object]]:
        with self.transaction() as db:
            session = self._session(db, token, "patient")
            rows = db.execute(
                "SELECT * FROM knowledge_runs WHERE workspace_id = ? ORDER BY rowid DESC",
                (session.workspace,),
            )
            return [self._present_run(row) for row in rows]

    def prepare_evidence(
        self, token: str, request_id: str, question: str, parent: str | None, card_id: str | None
    ) -> tuple[dict[str, object] | None, EvidenceContext | None]:
        with self.transaction() as db:
            session = self._session(db, token, "patient")
            replay = self._checked_replay(db, session.workspace, request_id, question, parent, card_id)
            if replay is not None:
                return replay, None
            self._ensure_evidence_capacity(db, session.workspace)
            if parent is None:
                return None, None
            row = db.execute(
                "SELECT result FROM knowledge_runs WHERE workspace_id = ? AND id = ?",
                (session.workspace, parent),
            ).fetchone()
            if row is not None:
                for answer in json.loads(row["result"])["answers"]:
                    for card in answer["citations"]:
                        if card["id"] == card_id:
                            return None, EvidenceContext(card["id"], card["digest"])
            raise WorkflowError(404, "这条资料不可用，请重新选择续问对象。")

    def save_evidence(
        self, token: str, request_id: str, question: str, parent: str | None, card_id: str | None,
        result: KnowledgeResult,
    ) -> dict[str, object]:
        with self.transaction(write=True) as db:
            session = self._session(db, token, "patient")
            replay = self._checked_replay(db, session.workspace, request_id, question, parent, card_id)
            if replay is not None:
                return replay
            self._ensure_evidence_capacity(db, session.workspace)
            run = uuid4().hex
            now = utc_now()
            db.execute(
                """INSERT INTO knowledge_runs
                   (id, workspace_id, request_id, parent_id, context_card, question, result, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (run, session.workspace, request_id, parent, card_id, question,
                 json.dumps(result, ensure_ascii=False), now),
            )
            return {
                "id": run, "parent_id": parent, "context_card": card_id, "created_at": now,
                "question": question, "result": result, "saved": True,
            }

    @staticmethod
    def _ensure_evidence_capacity(db: sqlite3.Connection, workspace: str) -> None:
        count = db.execute(
            "SELECT count(*) FROM knowledge_runs WHERE workspace_id = ?", (workspace,)
        ).fetchone()[0]
        if count >= LIMIT:
            raise WorkflowError(409, "此演示工作区的资料问答记录已满。")

    @classmethod
    def _checked_replay(
        cls, db: sqlite3.Connection, workspace: str, request_id: str, question: str,
        parent: str | None, card_id: str | None,
    ) -> dict[str, object] | None:
        row = db.execute(
            "SELECT * FROM knowledge_runs WHERE workspace_id = ? AND request_id = ?",
            (workspace, request_id),
        ).fetchone()
        if row is None:
            return None
        if (row["question"], row["parent_id"], row["context_card"]) != (question, parent, card_id):
            raise WorkflowError(409, "此请求标识已被另一条资料问答使用。")
        return cls._present_run(row)

    @staticmethod
    def _historical_sources(result: KnowledgeResult) -> KnowledgeResult:
        for answer in result["answers"]:
            answer["citations"] = [historical_citation(card) for card in answer["citations"]]
        return result

    @staticmethod
    def _present_run(row: sqlite3.Row) -> dict[str, object]:
        return {
            "id": row["id"], "parent_id": row["parent_id"], "context_card": row["context_card"],
            "created_at": row["created_at"], "question": row["question"],
            "result": Store._historical_sources(json.loads(row["result"])), "saved": True,
        }

    def transition(
        self,
        token: str,
        record: str,
        action: Action,
        first: str,
        second: str = "",
        *,
        reply_as: Role | None = None,
    ) -> None:
        with self.transaction(write=True) as db:
            required = {"confirmed": "patient", "handed_off": "nurse", "replied": reply_as}[action]
            if action == "replied" and required not in ("nurse", "doctor"):
                raise WorkflowError(403, "当前演示身份不能回复随访。")
            session = self._session(db, token, required)

            row = db.execute(
                SELECT_RECORD + " WHERE drafts.workspace_id = ? AND drafts.id = ?",
                (session.workspace, record),
            ).fetchone()
            if row is None or (session.role != "patient" and row["status"] == "draft") or (
                session.role == "doctor" and row["note"] is None
            ):
                raise WorkflowError(404, "找不到可访问的随访记录。")

            if action == "confirmed":
                if row["observations"] is not None:
                    if (row["observations"], row["questions"]) == (first, second):
                        return
                    raise WorkflowError(409, "这条记录已确认。你可以另写一条补充。")
                db.execute("INSERT INTO confirmations VALUES (?, ?, ?)", (record, first, second))
            elif action == "handed_off":
                if row["note"] == first:
                    return
                if row["status"] != "submitted":
                    raise WorkflowError(409, "这条记录已有处理结果，请刷新查看。")
                db.execute("INSERT INTO handoffs VALUES (?, ?)", (record, first))
            else:
                if (row["reply_role"], row["body"]) == (session.role, first):
                    return
                allowed_status = "escalated" if session.role == "doctor" else "submitted"
                if row["status"] != allowed_status:
                    raise WorkflowError(409, "这条记录已有处理结果，请刷新查看。")
                db.execute("INSERT INTO replies VALUES (?, ?, ?)", (record, session.role, first))
            self._event(db, record, action, session.role, utc_now())

    @staticmethod
    def _event(db: sqlite3.Connection, record: str, action: str, role: Role, when: str) -> None:
        db.execute(
            "INSERT INTO events (record_id, action, role, occurred_at) VALUES (?, ?, ?, ?)",
            (record, action, role, when),
        )

    def _insert_draft(
        self,
        db: sqlite3.Connection,
        record: str,
        workspace: str,
        request_id: str,
        raw: str,
        proposal: Proposal,
        when: str,
    ) -> None:
        db.execute(
            "INSERT INTO drafts VALUES (?, ?, ?, ?, ?, ?)",
            (record, workspace, request_id, raw, json.dumps(proposal, ensure_ascii=False), when),
        )
        self._event(db, record, "drafted", "patient", when)

    def _seed(self, db: sqlite3.Connection, workspace: str) -> None:
        record = uuid4().hex
        earlier = datetime.now(UTC) - timedelta(days=2)
        original = "回家第一晚睡得还可以。出院材料里找到了复诊安排。"
        self._insert_draft(
            db, record, workspace, "example", original, advise(original), earlier.isoformat()
        )
        db.execute("INSERT INTO confirmations VALUES (?, ?, '')", (record, original))
        self._event(db, record, "confirmed", "patient", (earlier + timedelta(minutes=4)).isoformat())
        db.execute(
            "INSERT INTO replies VALUES (?, 'nurse', ?)",
            (record, "收到你的第一条随访。复诊前如果还有想问的，可以记在这里。"),
        )
        self._event(db, record, "replied", "nurse", (earlier + timedelta(hours=1)).isoformat())

    @staticmethod
    def _project(db: sqlite3.Connection, row: sqlite3.Row, role: Role) -> dict[str, object]:
        trail = db.execute(
            "SELECT action, role, occurred_at FROM events WHERE record_id = ? ORDER BY sequence",
            (row["id"],),
        )
        events = [
            {
                "action": event["action"],
                "role": event["role"],
                "name": PEOPLE[cast(Role, event["role"])],
                "time": event["occurred_at"],
            }
            for event in trail
        ]
        proposal: Proposal = json.loads(row["proposal"])
        proposal["cards"] = [historical_citation(card) for card in proposal["cards"]]
        if evidence := proposal.get("evidence"):
            proposal["evidence"] = Store._historical_sources(evidence)
        confirmed = (
            {"observations": row["observations"], "questions": row["questions"]}
            if row["observations"] is not None else None
        )
        notice = proposal["notice"]
        if confirmed and notice is None:
            notice = urgent_notice(confirmed["observations"]) or urgent_notice(confirmed["questions"])
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "original": row["original"],
            "status": row["status"],
            "proposal": proposal,
            "confirmed": confirmed,
            "notice": notice,
            "handoff": row["note"] if role != "patient" else None,
            "reply": (
                {"body": row["body"], "role": row["reply_role"], "name": PEOPLE[row["reply_role"]]}
                if row["body"] is not None else None
            ),
            "events": events,
        }
