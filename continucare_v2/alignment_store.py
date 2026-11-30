"""Persist private comparisons and the exact evidence explicitly shared with a coordinator."""

import hashlib
import json
import sqlite3
from datetime import date
from threading import Lock
from uuid import uuid4

from .alignment import MAX_LINES, FocusProvider, compare, source_lines
from .pilot_store import PilotStore, local_day
from .store import WorkflowError, utc_now

LIMIT = 32
STATES = {"share": "waiting", "keep": "answered", "update": "answered", "seen": "closed", "withdraw": "withdrawn"}


class AlignmentStore:
    def __init__(self, pilot: PilotStore, focus: FocusProvider | None = None):
        self.pilot = pilot
        self.focus = focus
        self.locks = tuple(Lock() for _ in range(16))

    @staticmethod
    def _open(visit: sqlite3.Row) -> bool:
        return not visit["withdrawn"] and visit["appointment"] >= local_day().isoformat()

    @staticmethod
    def _recipient(visit: sqlite3.Row) -> str:
        return hashlib.sha256((visit["id"] + visit["coordinator_id"]).encode()).hexdigest()

    @staticmethod
    def _events(db: sqlite3.Connection, draft: str) -> list[dict]:
        return [
            {
                "action": event["action"], "actor": event["actor_label"], "at": event["occurred_at"],
                "record": json.loads(event["payload"])["receipt"],
            }
            for event in db.execute(
                "SELECT * FROM alignment_events WHERE draft_id = ? ORDER BY sequence", (draft,),
            )
        ]

    def overview(self, token: str) -> dict:
        with self.pilot.tx() as db:
            actor = self.pilot._actor(db, token)
            visits = db.execute(
                """SELECT v.id, v.label, v.coordinator_id, v.patient_id, v.withdrawn, p.appointment,
                          (SELECT count(*) FROM alignment_drafts d
                           WHERE d.visit_id = v.id AND (SELECT e.action FROM alignment_events e
                             WHERE e.draft_id = d.id ORDER BY e.sequence DESC LIMIT 1) = 'share') AS waiting
                   FROM visits v JOIN plans p ON p.visit_id = v.id AND p.revision = v.revision
                   WHERE v.coordinator_id = ? OR v.patient_id = ?
                   ORDER BY waiting DESC, v.created_at DESC""",
                (actor["id"], actor["id"]),
            )
            return {
                "actor": {"label": actor["label"], "role": actor["role"]},
                "visits": [
                    {
                        "id": item["id"], "label": item["label"], "waiting": item["waiting"],
                        "stopped": not self._open(item),
                    }
                    for item in visits if not self._restricted_plan(db, item["id"])
                ],
            }

    @staticmethod
    def _restricted_plan(db, visit_id: str) -> bool:
        return bool(db.execute(
            "SELECT 1 FROM visit_staffing WHERE visit_id=? "
            "UNION ALL SELECT 1 FROM hospital_plan_sources WHERE visit_id=? LIMIT 1", (visit_id, visit_id),
        ).fetchone())

    @staticmethod
    def _manual_only(db, visit_id: str) -> None:
        if AlignmentStore._restricted_plan(db, visit_id):
            raise WorkflowError(409, "院内复诊计划请在随访页查看或更新。")

    def read(self, token: str, visit_id: str) -> dict:
        with self.pilot.tx(write=True) as db:
            actor = self.pilot._actor(db, token)
            visit = self.pilot._visit(db, actor, visit_id)
            self._manual_only(db, visit_id)
            self.pilot._audit(db, actor["id"], visit_id, "opened_alignment")
            staff = actor["role"] == "coordinator"
            drafts = db.execute(
                """SELECT d.*, p.instruction AS plan_text, p.provenance AS plan_source,
                          p.published_at AS plan_signed_at
                   FROM alignment_drafts d JOIN plans p ON d.visit_id = p.visit_id AND p.revision = d.plan_revision
                   WHERE d.visit_id = ? AND (? = 0 OR EXISTS (
                     SELECT 1 FROM alignment_events e WHERE e.draft_id = d.id AND e.action = 'share'
                   ))
                   ORDER BY d.created_at DESC, d.id DESC""", (visit_id, staff),
            ).fetchall()
            result = []
            for draft in drafts:
                events = self._events(db, draft["id"])
                current = events[-1]["action"] if events else ""
                item = {
                    "id": draft["id"], "version": len(events), "plan_revision": draft["plan_revision"],
                    "state": STATES.get(current, "private"), "events": events, "created_at": draft["created_at"],
                    "current": draft["plan_revision"] == visit["revision"] and self._open(visit),
                }
                if not staff:
                    item.update({
                        "title": draft["title"], "document_date": draft["document_date"],
                        "lines": source_lines(draft["transcript"]), "comparison": json.loads(draft["comparison"]),
                        "baseline": {
                            "text": draft["plan_text"], "lines": source_lines(draft["plan_text"]),
                            "source": draft["plan_source"],
                            "signed_at": draft["plan_signed_at"],
                        },
                    })
                result.append(item)
            return {
                "id": visit_id, "label": visit["label"], "coordinator": visit["coordinator"],
                "recipient": self._recipient(visit),
                "contact": visit["contact"], "coordinator_active": bool(visit["coordinator_active"]),
                "stopped": not self._open(visit), "drafts": result,
                "plan": {
                    "revision": visit["revision"], "text": visit["instruction"],
                    "lines": source_lines(visit["instruction"]),
                    "source": visit["provenance"], "signed_at": visit["published_at"],
                    "date": visit["appointment"], "kind": visit["kind"],
                } if self._open(visit) else None,
            }

    def prepare(self, token: str, visit_id: str, request_id: str, fields: dict[str, str]) -> str:
        revision = int(fields["revision"])
        try:
            if date.fromisoformat(fields["date"]).isoformat() != fields["date"]:
                raise ValueError
        except ValueError:
            raise WorkflowError(400, "请核对新材料的日期。") from None
        if len([line for line in fields["transcript"].splitlines() if line.strip()]) > MAX_LINES:
            raise WorkflowError(400, "请只录入相关段落，每份材料最多 30 行。")
        with self.locks[int(request_id[0], 16)]:
            with self.pilot.tx() as db:
                actor = self.pilot._actor(db, token, "patient")
                visit = self.pilot._visit(db, actor, visit_id)
                self._manual_only(db, visit_id)
                previous = self._draft_replay(db, visit_id, request_id, fields)
                if previous is not None:
                    return previous
                self.pilot._plan_open(visit, revision)
                self._check_capacity(db, visit_id)
            result = compare(visit["instruction"], fields["transcript"], self.focus)
            with self.pilot.tx(write=True) as db:
                actor = self.pilot._actor(db, token, "patient")
                visit = self.pilot._visit(db, actor, visit_id)
                self._manual_only(db, visit_id)
                self.pilot._plan_open(visit, revision)
                previous = self._draft_replay(db, visit_id, request_id, fields)
                if previous is not None:
                    return previous
                self._check_capacity(db, visit_id)
                draft = uuid4().hex
                db.execute(
                    "INSERT INTO alignment_drafts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (draft, visit_id, revision, request_id, fields["title"], fields["date"],
                     fields["transcript"], json.dumps(result, ensure_ascii=False), utc_now()),
                )
                return draft

    @staticmethod
    def _check_capacity(db: sqlite3.Connection, visit: str) -> None:
        if db.execute("SELECT count(*) FROM alignment_drafts WHERE visit_id = ?", (visit,)).fetchone()[0] >= LIMIT:
            raise WorkflowError(409, "该病例的对照记录已满，请联系协调员。")

    @staticmethod
    def _draft_replay(
        db: sqlite3.Connection, visit: str, request_id: str, fields: dict[str, str],
    ) -> str | None:
        previous = db.execute(
            "SELECT * FROM alignment_drafts WHERE visit_id = ? AND request_id = ?", (visit, request_id),
        ).fetchone()
        if previous is None:
            return None
        actual = (previous["plan_revision"], previous["title"], previous["document_date"], previous["transcript"])
        if actual != (int(fields["revision"]), fields["title"], fields["date"], fields["transcript"]):
            raise WorkflowError(409, "这次请求已经保存了另一份材料。")
        return previous["id"]

    def record(
        self, token: str, visit_id: str, draft_id: str, action: str, request_id: str, fields: dict[str, str],
    ) -> None:
        staff = action in {"keep", "update"}
        with self.pilot.tx(write=True) as db:
            actor = self.pilot._actor(db, token, "coordinator" if staff else "patient")
            visit = self.pilot._visit(db, actor, visit_id)
            self._manual_only(db, visit_id)
            item = db.execute(
                """SELECT d.*, p.instruction AS plan_text, p.provenance AS plan_source, p.published_at AS signed_at
                   FROM alignment_drafts d JOIN plans p ON d.visit_id = p.visit_id AND d.plan_revision = p.revision
                   WHERE d.id = ? AND d.visit_id = ?""", (draft_id, visit_id),
            ).fetchone()
            if item is None:
                raise WorkflowError(404, "找不到这条对照。")
            events = self._events(db, draft_id)
            if staff and not any(event["action"] == "share" for event in events):
                raise WorkflowError(404, "找不到已分享的对照。")
            version = int(fields["version"])
            replay = db.execute(
                "SELECT sequence, actor_id, action, payload FROM alignment_events WHERE draft_id = ? AND request_id = ?",
                (draft_id, request_id),
            ).fetchone()
            if replay is not None:
                if (replay["sequence"], replay["actor_id"], replay["action"], json.loads(replay["payload"])["input"]) != (
                    version + 1, actor["id"], action, fields,
                ):
                    raise WorkflowError(409, "这次请求已经记录了另一项操作。")
                return
            if version != len(events):
                raise WorkflowError(409, "对照已更新，请刷新后继续。")
            state = STATES.get(events[-1]["action"], "private") if events else "private"
            permitted = {"share": "private", "keep": "waiting", "update": "waiting", "seen": "answered"}
            if state != permitted.get(action) and not (action == "withdraw" and state in {"waiting", "private"}):
                raise WorkflowError(409, "对照目前不能执行这个操作。")
            if action in {"share", "keep", "update"}:
                self.pilot._plan_open(visit, item["plan_revision"])
            payload: dict[str, object] = {}
            if action == "share":
                if not visit["coordinator_active"]:
                    raise WorkflowError(409, "线上协调员暂不可用，请使用人工联系渠道。")
                if fields["recipient"] != self._recipient(visit):
                    raise WorkflowError(409, "负责协调员已变更，请刷新后核对分享范围。")
                left, right = source_lines(item["plan_text"]), source_lines(item["transcript"])
                a, b = int(fields["before"]), int(fields["after"])
                if not (0 <= a < len(left) and 0 <= b < len(right)):
                    raise WorkflowError(400, "请从两份原文各选一行。")
                payload = {
                    "before": left[a], "after": right[b], "question": fields["question"],
                    "plan_source": item["plan_source"], "plan_revision": item["plan_revision"],
                    "plan_signed_at": item["signed_at"], "title": item["title"], "document_date": item["document_date"],
                }
            if staff:
                effective = visit["revision"]
                if action == "update":
                    effective += 1
                    self.pilot._append_plan(db, visit_id, effective, {
                        "kind": visit["kind"], "appointment": fields["appointment"],
                        "instruction": fields["instruction"], "provenance": fields["basis"],
                    })
                    db.execute("UPDATE visits SET revision = ? WHERE id = ?", (effective, visit_id))
                    self.pilot._audit(db, actor["id"], visit_id, "alignment_revised_plan")
                payload = {
                    "response": fields["response"], "basis": fields["basis"], "effective_revision": effective,
                }
            db.execute(
                "INSERT INTO alignment_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (draft_id, version + 1, request_id, actor["id"], actor["label"], action,
                 json.dumps({"input": fields, "receipt": payload}, ensure_ascii=False), utc_now()),
            )
