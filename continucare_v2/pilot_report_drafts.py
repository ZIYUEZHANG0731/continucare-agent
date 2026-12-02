"""Keep patient-authored report drafts separate from submitted follow-up records."""

import json
import sqlite3
from datetime import date
from typing import TYPE_CHECKING, NotRequired, TypedDict

from .store import WorkflowError, utc_now

if TYPE_CHECKING:
    from .pilot_store import PilotStore


class DraftOccurrence(TypedDict):
    schedule: str
    day: str
    revision: str


class ReportDraftPayload(TypedDict):
    mode: str
    body: str
    trend: str
    prepared_day: str
    revision: int
    origin_revision: int
    occurrence: NotRequired[DraftOccurrence]


def _draft(db: sqlite3.Connection, visit: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM followup_patient_report_drafts WHERE visit_id=?", (visit,)).fetchone()


def _state(row: sqlite3.Row | None) -> dict:
    if row is None:
        return {"generation": 0, "draft": None}
    payload = json.loads(row["payload"]) if row["payload"] is not None else None
    return {"generation": row["generation"], "draft": {**payload, "saved_at": row["updated_at"]} if payload is not None else None}


def report_draft_summary(db: sqlite3.Connection, visit: str) -> dict | None:
    draft = _draft(db, visit)
    if draft is None:
        return None
    return {"generation": draft["generation"], "saved_at": draft["updated_at"] if draft["payload"] else None}


def reconcile_submitted_draft(
    db: sqlite3.Connection, visit: str, generation: int | None, request_id: str, recorded_at: str,
    *, revision: int, mode: str, day: str | None, schedule: int | None,
) -> None:
    saved = _draft(db, visit)
    if saved and saved["payload"] and (saved["generation"] == generation or (request_id and saved["request_id"] == request_id)):
        draft = json.loads(saved["payload"])
        occurrence = draft.get("occurrence")
        compatible = draft["prepared_day"] == day and (
            mode == "separate" or (
                draft["mode"] == mode and draft["origin_revision"] == revision
                and (occurrence is None or (occurrence["schedule"] == str(schedule) and occurrence["day"] == day))
            )
        )
        if not compatible:
            raise WorkflowError(409, "草稿来自另一份计划或签到。请核对后再提交。")
        db.execute(
            """UPDATE followup_patient_report_drafts SET generation=generation+1, request_id='',
               payload=NULL, updated_at=? WHERE visit_id=?""",
            (recorded_at, visit),
        )
    if request_id:
        # A save that was still in transit must not recreate a draft after this report was accepted.
        db.execute("INSERT OR IGNORE INTO followup_patient_report_draft_requests_closed VALUES (?,?)", (visit, request_id))


def _iso_day(value: str) -> date:
    try:
        day = date.fromisoformat(value)
        if day.isoformat() == value:
            return day
    except ValueError:
        pass
    raise WorkflowError(400, "请核对草稿的填写日期。")


class PatientReportDrafts:
    def __init__(self, store: "PilotStore"):
        self.store = store

    def read(self, token: str, visit: str) -> dict:
        with self.store.tx() as db:
            actor = self.store._actor(db, token, "patient")
            self.store._visit(db, actor, visit)
            return _state(_draft(db, visit))

    def write(self, token: str, visit: str, revision: int, generation: int, request_id: str,
              payload: ReportDraftPayload | None, today: date) -> dict:
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True) if payload is not None else None
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            row = self.store._visit(db, actor, visit)
            prior = _draft(db, visit)
            if db.execute("SELECT 1 FROM followup_patient_report_draft_requests_closed WHERE visit_id=? AND request_id=?",
                          (visit, request_id)).fetchone():
                raise WorkflowError(409, "这次草稿保存已随近况提交结束。")
            if prior is not None and prior["request_id"] == request_id:
                if prior["generation"] != generation + 1 or prior["payload"] != serialized:
                    raise WorkflowError(409, "这次请求已用于另一份草稿。")
                return _state(prior)
            if (prior["generation"] if prior else 0) != generation:
                raise WorkflowError(409, "已保存的草稿有更新，请核对后再选择。")
            if payload is not None:
                self.store._plan_open(row, revision)
                self._validate_content(db, visit, payload, today)
            elif not prior or prior["payload"] is None:
                return _state(prior)
            db.execute(
                """INSERT INTO followup_patient_report_drafts VALUES (?,?,?,?,?)
                   ON CONFLICT(visit_id) DO UPDATE SET generation=excluded.generation,
                     request_id=excluded.request_id, payload=excluded.payload, updated_at=excluded.updated_at""",
                (visit, generation + 1, request_id, serialized, utc_now()),
            )
            return _state(_draft(db, visit))

    @staticmethod
    def _validate_content(db: sqlite3.Connection, visit: str, payload: ReportDraftPayload, today: date) -> None:
        mode, trend, body = payload["mode"], payload["trend"], payload["body"]
        if mode not in {"ordinary", "separate", "scheduled"} or trend not in {"", "better", "same", "worse", "unsure"}:
            raise WorkflowError(400, "请核对草稿中的近况选择。")
        if not body and not trend:
            raise WorkflowError(400, "请先填写要保留的近况。")
        if _iso_day(payload["prepared_day"]) > today:
            raise WorkflowError(400, "草稿的填写日期尚未到来。")
        origin = payload["origin_revision"]
        if origin != payload["revision"] and not db.execute(
            "SELECT 1 FROM plans WHERE visit_id=? AND revision=?", (visit, origin),
        ).fetchone():
            raise WorkflowError(409, "无法核对草稿的原随访安排。")
        occurrence = payload.get("occurrence")
        if (mode == "scheduled") != bool(occurrence):
            raise WorkflowError(400, "请核对草稿对应的签到。")
        if occurrence:
            _iso_day(occurrence["day"])
            matched = db.execute(
                """SELECT 1 FROM followup_cadences c JOIN followup_cadence_slots s ON s.cadence_id=c.id
                   WHERE c.id=? AND c.visit_id=? AND c.revision=? AND s.day=?""",
                (occurrence["schedule"], visit, occurrence["revision"], occurrence["day"]),
            ).fetchone()
            if not matched or occurrence["day"] != payload["prepared_day"] or occurrence["revision"] != str(origin):
                raise WorkflowError(409, "草稿的签到已变化，请核对后保留。")
