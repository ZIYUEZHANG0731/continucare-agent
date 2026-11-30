"""Patient requests to change an appointment, separate from the confirmed appointment."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .discharge import VisitSlot, manual_slot
from .store import WorkflowError, utc_now

if TYPE_CHECKING:
    from .pilot_store import PilotStore

OPEN_PHASES = {"nurse", "doctor"}
ACTIONS = {"forward": ("nurse", "doctor"), "close": ("doctor", "closed"), "withdraw": ("patient", "withdrawn")}
PATIENT_REBOOKING = re.compile(
    r"(?:复诊|复查|预约|挂号).{0,8}(?:改约|改期|改时间|换时间|换一天|推迟|来不了|去不了|赶不上)"
    r"|(?:改约|改期|重新约|换个时间|改一下时间)(?:[。？，！]|$)"
    r"|(?:改|换|推迟).{0,9}(?:复诊|复查|预约)(?:时间|日期)?"
)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _normalized_slot(slot: VisitSlot) -> tuple[str, str, str]:
    place = re.sub(r"\s+", "", unicodedata.normalize("NFKC", slot["place"])).casefold()
    return slot["day"], slot["time"], place


@dataclass(frozen=True)
class RebookingSignature:
    request: str
    basis: str
    attempt: str
    fingerprint: str

    @classmethod
    def from_fields(cls, fields: dict[str, str]) -> "RebookingSignature | None":
        request, basis, attempt = (fields[key] for key in ("rebooking", "rebooking_basis", "rebooking_attempt"))
        if not (request or basis or attempt):
            return None
        if not re.fullmatch(r"[0-9a-f]{64}", basis) or not all(
            re.fullmatch(r"[0-9a-f]{32}", key) for key in (request, attempt)
        ):
            raise WorkflowError(400, "请重新打开这份改约申请。")
        return cls(request, basis, attempt, _digest(fields))


def _assignment(store: "PilotStore", db: sqlite3.Connection, row: sqlite3.Row,
                owner: str, *, allow_withdrawn: bool = False) -> str:
    if row["withdrawn"] and not allow_withdrawn:
        return ""
    if owner == "nurse":
        return row["coordinator"] if store._can_route_to_nurse(db, row) else ""
    try:
        store._require_referral_doctor(db, row)
    except WorkflowError:
        return ""
    return row["doctor"]


def _basis(store: "PilotStore", db: sqlite3.Connection, actor: sqlite3.Row,
           row: sqlite3.Row, request: sqlite3.Row) -> str:
    bound = store._bound_source(db, row["id"], row["revision"])
    assignment = store._reply_draft_scope(db, actor, row["id"], bound) if actor["role"] != "patient" else ""
    return _digest([actor["id"], row["revision"], row["withdrawn"], assignment, request["id"], request["version"]])


def _get(db: sqlite3.Connection, row: sqlite3.Row, key: str = "") -> sqlite3.Row | None:
    return db.execute(
        """SELECT r.*,e.phase AS last_phase,e.recorded_at,e.author,e.signed_revision,e.note
           FROM followup_rebookings r
           LEFT JOIN followup_rebooking_events e ON e.request_id=r.id AND e.sequence=r.version
           WHERE r.visit_id=? AND r.patient_id=? AND (?='' OR r.id=?)
           ORDER BY (r.phase IN ('nurse','doctor')) DESC,r.rowid DESC LIMIT 1""",
        (row["id"], row["patient_id"], key, key),
    ).fetchone()


def _base_slot(store: "PilotStore", db: sqlite3.Connection, visit: str, revision: int) -> VisitSlot:
    bound = store._bound_source(db, visit, revision)
    if bound:
        return bound["slot"]
    paper = db.execute("SELECT appointment,instruction FROM plans WHERE visit_id=? AND revision=?",
                       (visit, revision)).fetchone()
    return manual_slot(paper["appointment"], paper["instruction"])


def project(store: "PilotStore", db: sqlite3.Connection, actor: sqlite3.Row, row: sqlite3.Row) -> dict | None:
    if not row["nurse_id"] or actor["role"] not in {"patient", "nurse", "doctor"}:
        return None
    request = _get(db, row)
    if row["withdrawn"] and request is None:
        return None
    recovery_held = bool(row["withdrawn"] and store._recovery_review(db, row["id"]))
    can_submit = bool(_assignment(store, db, row, "nurse")) and (
        request is None or request["phase"] not in OPEN_PHASES
    )
    result: dict = {"can_submit": can_submit, "revision": row["revision"], "stopped": bool(row["withdrawn"]),
                    "request": None}
    if request is not None:
        phase = request["phase"]
        owner = _assignment(store, db, row, phase) if phase in OPEN_PHASES else ""
        closing_withdrawn = bool(row["withdrawn"] and actor["role"] == "doctor"
                                 and _assignment(store, db, row, "doctor", allow_withdrawn=True))
        public = {key: request[key] for key in (
            "id", "phase", "origin_revision", "requested_at", "recorded_at", "availability", "reason",
            "author", "signed_revision", "note",
        )}
        public["managed"] = bool(owner)
        if not recovery_held and phase in OPEN_PHASES and (
            actor["role"] == "patient" or closing_withdrawn
            or bool(owner) and actor["role"] == phase and (phase != "nurse" or _assignment(store, db, row, "doctor"))
        ):
            public["basis"] = _basis(store, db, actor, row, request)
        if actor["role"] in {"doctor", "nurse"}:
            public["assigned_to"] = owner
            public["original_day"] = _base_slot(store, db, row["id"], request["origin_revision"])["day"]
        result["request"] = public
    return result


def _receipt(event: sqlite3.Row) -> dict:
    return {"request": event["request_id"], "phase": event["phase"], "at": event["recorded_at"],
            **({"revision": event["signed_revision"]} if event["signed_revision"] is not None else {})}


def _event_replay(db: sqlite3.Connection, visit: str, actor: sqlite3.Row,
                  attempt: str, fingerprint: str, phase: str) -> dict | None:
    event = db.execute("SELECT * FROM followup_rebooking_events WHERE visit_id=? AND attempt_id=?",
                       (visit, attempt)).fetchone()
    if event is None:
        return None
    if (event["actor_id"], event["fingerprint"], event["phase"]) != (actor["id"], fingerprint, phase):
        raise WorkflowError(409, "这次请求已用于另一项改约操作。")
    return _receipt(event)


def _transition(db: sqlite3.Connection, row: sqlite3.Row, request: sqlite3.Row,
                actor: sqlite3.Row, *, attempt: str, fingerprint: str, phase: str, note: str = "",
                revision: int | None = None) -> dict:
    now, sequence = utc_now(), request["version"] + 1
    db.execute("UPDATE followup_rebookings SET phase=?,version=? WHERE id=?", (phase, sequence, request["id"]))
    event = db.execute(
        """INSERT INTO followup_rebooking_events VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
        (row["id"], request["id"], sequence, attempt, actor["id"], actor["label"], phase, fingerprint, now,
         revision, note),
    ).fetchone()
    return _receipt(event)


class Rebookings:
    def __init__(self, store: "PilotStore"):
        self.store = store

    def submit(self, token: str, visit: str, request_id: str, revision: int, availability: str, reason: str) -> dict:
        if not (availability or reason):
            raise WorkflowError(400, "请至少写下方便到院的时间或需要说明的情况。")
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            row = self.store._visit(db, actor, visit)
            self.store._require_recovered_plan(db, row)
            saved = db.execute("SELECT * FROM followup_rebookings WHERE id=?", (request_id,)).fetchone()
            if saved is not None:
                if (saved["visit_id"], saved["patient_id"], saved["origin_revision"], saved["availability"],
                    saved["reason"]) != (visit, actor["id"], revision, availability, reason):
                    raise WorkflowError(409, "这次请求已用于另一份改约申请。")
                return {"request": request_id, "at": saved["requested_at"]}
            if not row["nurse_id"]:
                raise WorkflowError(404, "这个随访没有线上改约入口。请联系科室。")
            if row["revision"] != revision:
                raise WorkflowError(409, "原安排已有更新。请先核对当前复诊信息。")
            if not _assignment(self.store, db, row, "nurse"):
                raise WorkflowError(409, "目前没有可接收的随访护士。请查看随访科室联系方式。")
            prior = _get(db, row)
            if prior and prior["phase"] in OPEN_PHASES:
                raise WorkflowError(409, "已有一份改约申请在处理。请查看原申请。")
            at = utc_now()
            db.execute(
                """INSERT INTO followup_rebookings(id,visit_id,patient_id,origin_revision,requested_at,availability,reason)
                   VALUES (?,?,?,?,?,?,?)""",
                (request_id, visit, actor["id"], revision, at, availability, reason),
            )
            self.store._audit(db, actor["id"], visit, "requested_rebooking")
            return {"request": request_id, "at": at}

    def act(self, token: str, visit: str, key: str, action: str, attempt: str, basis: str, note: str) -> dict:
        if action not in ACTIONS or (bool(note) != (action == "close")):
            raise WorkflowError(400, "请核对改约操作和需要给患者的说明。")
        role, phase = ACTIONS[action]
        fingerprint = _digest([key, action, basis, note])
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, role)
            row = self.store._visit(db, actor, visit)
            self.store._require_recovered_plan(db, row)
            if replay := _event_replay(db, visit, actor, attempt, fingerprint, phase):
                return replay
            request = _get(db, row, key)
            if request is None:
                raise WorkflowError(404, "找不到可处理的改约申请。")
            if request["phase"] not in OPEN_PHASES or basis != _basis(self.store, db, actor, row, request):
                raise WorkflowError(409, "改约申请或负责人已更新。请重新核对。")
            closing_withdrawn = action == "close" and row["withdrawn"]
            if role != "patient" and (
                (not closing_withdrawn and request["phase"] != role)
                or not _assignment(self.store, db, row, role, allow_withdrawn=bool(closing_withdrawn))
            ):
                raise WorkflowError(409, "这份申请暂时无法处理。请核对当前安排和接班人。")
            if action == "forward" and not _assignment(self.store, db, row, "doctor"):
                raise WorkflowError(409, "目前没有可接手的医生。请联系医院终端核对分配。")
            result = _transition(db, row, request, actor, attempt=attempt, fingerprint=fingerprint, phase=phase, note=note)
            self.store._audit(db, actor["id"], visit, "rebooking_" + action)
            return result

    def signature_receipt(self, token: str, visit: str, intent: RebookingSignature) -> dict | None:
        with self.store.tx() as db:
            actor = self.store._actor(db, token, "doctor")
            row = self.store._visit(db, actor, visit)
            self.store._require_recovered_plan(db, row)
            return _event_replay(db, visit, actor, intent.attempt, intent.fingerprint, "signed")


def attach_signature(store: "PilotStore", db: sqlite3.Connection, actor: sqlite3.Row,
                     row: sqlite3.Row, intent: RebookingSignature, slot: VisitSlot) -> dict:
    """Attach to the just-appended revision within the plan signing transaction."""
    store._require_recovered_plan(db, row)
    if actor["role"] != "doctor" or not _assignment(store, db, row, "doctor", allow_withdrawn=True):
        raise WorkflowError(403, "请由当前负责医生核对并签发改约。")
    request = _get(db, row, intent.request)
    if request is None:
        raise WorkflowError(404, "找不到可签发的改约申请。")
    if request["phase"] != "doctor" or intent.basis != _basis(store, db, actor, row, request):
        raise WorkflowError(409, "改约申请或负责人已更新。请重新核对。")
    original = _base_slot(store, db, row["id"], request["origin_revision"])
    changed = any(before and current and before != current for before, current in zip(
        _normalized_slot(original), _normalized_slot(slot), strict=True,
    ))
    if not changed:
        raise WorkflowError(409, "还没有核实到与申请时不同的日期、时间或地点。可以继续核对或结束本次申请。")
    receipt = _transition(db, row, request, actor, attempt=intent.attempt, fingerprint=intent.fingerprint,
                          phase="signed", revision=row["revision"] + 1)
    store._audit(db, actor["id"], row["id"], "rebooking_signed")
    return receipt
