"""Discharge-plan check-ins driven by the hospital clock and patient reports."""

import hashlib
import json
import re
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo

from .patient_assist import CALLBACK_HISTORY_HOURS, next_followup_action
from .pilot_bedside import expire_bedside_codes
from .pilot_callback_contacts import current_callback_number, expire_callback_contacts
from .pilot_callback_register import booking_matches_current_plan
from .pilot_rebooking import project as project_rebooking
from .reply_draft import (
    ReplyDraftChanged,
    ReplyPlan,
    followup_draft,
    followup_draft_basis,
)
from .store import WorkflowError

if TYPE_CHECKING:
    from .pilot_store import PilotStore
    from .previsit import Previsit

SHANGHAI = ZoneInfo("Asia/Shanghai")
OPEN_CONTACT_OUTCOMES = ("no_answer", "reached")
NURSE_OUTCOMES = ("contacted", "declined", *OPEN_CONTACT_OUTCOMES)
REPLY_HISTORY_PAGE_SIZE = 12
REVIEWED_ACTIONS = """SELECT a.id,a.task_id,a.message,a.at,a.rowid AS sent_order,d.label AS author,
                          r.seen_at,r.rowid AS seen_order
                   FROM followup_cadence_tasks t JOIN followup_cadence_actions a ON a.task_id=t.id
                   JOIN accounts d ON d.id=a.actor_id
                   LEFT JOIN followup_cadence_reply_receipts r ON r.reply_id=a.id
                   WHERE t.visit_id=:visit AND t.kind='trend' AND t.closed_at IS NOT NULL
                     AND t.outcome='reviewed' AND a.outcome='reviewed'"""
SIGNED_REPLIES = REVIEWED_ACTIONS + " AND a.message!=''"


class ContactRequestClosed(WorkflowError):
    def __init__(self):
        super().__init__(409, "这次提交已结束，请从当前回访继续。")


def _contact_request_closed(
    db: sqlite3.Connection, task: str, nurse: str, operation: str, request: str,
) -> bool:
    return db.execute(
        """SELECT 1 FROM followup_cadence_contact_closures
           WHERE task_id=? AND nurse_id=? AND operation=? AND request_id=?""", (task, nurse, operation, request),
    ).fetchone() is not None


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


def _task_evidence(db: sqlite3.Connection, task: str) -> tuple[list[dict], str, dict[str, str | None]]:
    evidence = []
    versions = {}
    for row in db.execute(
        """SELECT e.day,f.id,f.at,coalesce(a.trend,f.original_trend) AS trend,
                  coalesce(a.body,f.original_body) AS body,a.id AS captured_amendment,a.at AS captured_at,
                  f.amendment_id,f.amended_at,f.trend AS current_trend,f.body AS current_body,p.phase,p.attached_at
           FROM followup_cadence_evidence e JOIN followup_checkin_current f ON f.id=e.checkin_id
           LEFT JOIN followup_cadence_amendment_evidence s ON s.task_id=e.task_id AND s.day=e.day
           LEFT JOIN followup_checkin_amendments a ON a.id=s.amendment_id
           LEFT JOIN followup_cadence_evidence_provenance p ON p.task_id=e.task_id AND p.day=e.day
           WHERE e.task_id=? ORDER BY e.day""", (task,),
    ):
        entry = {key: row[key] for key in ("day", "id", "at", "trend", "body", "captured_amendment", "captured_at")}
        if row["phase"]:
            entry.update(phase=row["phase"], attached_at=row["attached_at"])
        versions[row["day"]] = row["amendment_id"]
        if row["amendment_id"] != row["captured_amendment"]:
            entry["correction"] = {"trend": row["current_trend"], "body": row["current_body"], "at": row["amended_at"]}
        evidence.append(entry)
    if any("phase" in entry for entry in evidence):
        members = [(entry["day"], entry["id"], versions[entry["day"]]) for entry in evidence]
        basis = hashlib.sha256(json.dumps(members, separators=(",", ":")).encode()).hexdigest()
    else:
        revisions = [version or "" for version in versions.values()]
        basis = hashlib.sha256(",".join(revisions).encode()).hexdigest() if any(revisions) else ""
    return evidence, basis, versions


def _reply_evidence(db: sqlite3.Connection, task: str, reply: str) -> list[dict]:
    entries = []
    for row in db.execute(
        """SELECT e.day,c.id,c.at,c.trend,c.body,
                  captured.id AS trigger_id,captured.at AS trigger_at,
                  captured.trend AS trigger_trend,captured.body AS trigger_body,
                  s.action_id,s.amendment_id,signed.id AS signed_id,signed.sequence AS signed_sequence,
                  signed.at AS signed_at,signed.trend AS signed_trend,signed.body AS signed_body,p.phase,p.attached_at
           FROM followup_cadence_evidence e JOIN followup_checkins c ON c.id=e.checkin_id
           LEFT JOIN followup_cadence_amendment_evidence a ON a.task_id=e.task_id AND a.day=e.day
           LEFT JOIN followup_checkin_amendments captured ON captured.id=a.amendment_id AND captured.checkin_id=c.id
           LEFT JOIN followup_cadence_review_snapshots s ON s.action_id=? AND s.day=e.day
           LEFT JOIN followup_checkin_amendments signed ON signed.id=s.amendment_id AND signed.checkin_id=c.id
           LEFT JOIN followup_cadence_evidence_provenance p ON p.task_id=e.task_id AND p.day=e.day
           WHERE e.task_id=? ORDER BY e.day""", (reply, task),
    ):
        original = {key: row[key] for key in ("at", "trend", "body")}
        triggered = {key: row["trigger_" + key] for key in original} if row["trigger_id"] else original
        known = row["action_id"] is not None and (row["amendment_id"] is None or row["signed_id"] is not None)
        entry = {"day": row["day"], "trigger": triggered, "signed": None, "later": []}
        if row["phase"]:
            entry.update(phase=row["phase"], attached_at=row["attached_at"])
        if known:
            entry["signed"] = {key: row["signed_" + key] for key in original} if row["signed_id"] else original
            entry["same_version"] = row["signed_id"] == row["trigger_id"]
            entry["later"] = [dict(change) for change in db.execute(
                """SELECT at,trend,body FROM followup_checkin_amendments
                   WHERE checkin_id=? AND sequence>? ORDER BY sequence""",
                (row["id"], row["signed_sequence"] or 0),
            )]
        else:
            current = db.execute(
                """SELECT id,at,trend,body FROM followup_checkin_amendments
                   WHERE checkin_id=? ORDER BY sequence DESC LIMIT 1""", (row["id"],),
            ).fetchone()
            if current and current["id"] != row["trigger_id"]:
                entry["current"] = {key: current[key] for key in original}
        entries.append(entry)
    return entries


def _contact_state(db: sqlite3.Connection, task: str) -> tuple[sqlite3.Row, str]:
    state = db.execute(
        """SELECT w.*, (SELECT s.sequence FROM followup_staff_transfers s
                        WHERE s.visit_id=w.visit_id AND s.role='nurse' AND s.previous_owner<>s.new_owner
                        ORDER BY s.sequence DESC LIMIT 1) AS nurse_assignment
           FROM followup_cadence_contact_state w WHERE w.id=?""",
        (task,),
    ).fetchone()
    if not state:
        raise WorkflowError(404, "找不到回访待办。")
    # A patient may fill a newly missed slot, restoring the prior missing-days list.
    # Attached slots remain linked even after they are filled.
    fields = ("id", "closed_at", "outcome", "attempt_id", "booking_id", "missing_days", "attached_slots")
    if state["nurse_assignment"] is not None:
        fields += ("nurse_assignment",)
    basis = hashlib.sha256("|".join(str(state[key] or "") for key in fields).encode()).hexdigest()
    return state, basis


def _latest_suggestion(db: sqlite3.Connection, booking: str) -> sqlite3.Row | None:
    return db.execute(
        """SELECT id,suggested_at,recorded_at FROM followup_cadence_callback_suggestions
           WHERE booking_id=? ORDER BY rowid DESC LIMIT 1""", (booking,),
    ).fetchone()


def _callback_time(value: str) -> str:
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", value):
            raise ValueError
        return stamp(datetime.fromisoformat(value).replace(tzinfo=SHANGHAI))
    except (ValueError, OverflowError):
        raise WorkflowError(400, "请选择有效的日期和时间。") from None


def _patient_callback_availability(db: sqlite3.Connection, visit: str, now: datetime, reception: dict) -> dict | None:
    if not reception["active"]:
        return None
    booking = db.execute(
        """SELECT booking_id,next_callback FROM followup_cadence_contact_state
           WHERE visit_id=? AND closed_at IS NULL AND next_callback IS NOT NULL""", (visit,),
    ).fetchone()
    if not booking:
        return None
    at = stamp(now)
    suggestion = _latest_suggestion(db, booking["booking_id"])
    may_suggest = reception["available"] and booking["next_callback"] > at
    return {"booking": booking["booking_id"], "can_suggest": may_suggest,
            "suggestion": {**dict(suggestion), "expired": suggestion["suggested_at"] <= at} if suggestion else None}


def _open_callback_for_suggestion(db: sqlite3.Connection, visit: str, booking: str, at: str) -> sqlite3.Row | None:
    return db.execute(
        """SELECT next_callback FROM followup_cadence_contact_state
           WHERE visit_id=? AND booking_id=? AND closed_at IS NULL AND next_callback>?""", (visit, booking, at),
    ).fetchone()


def _contact_detail(db: sqlite3.Connection, task: str, *, suggestions_after: str = "") -> dict:
    state, basis = _contact_state(db, task)
    days = (state["missing_days"] or "").split(",") if state["missing_days"] else []
    attempts = [dict(row) for row in db.execute(
        """SELECT a.at,a.outcome,n.label AS author,count(*) OVER () AS total,d.disposition,q.staff_note
           FROM followup_cadence_actions a JOIN accounts n ON n.id=a.actor_id
           LEFT JOIN followup_cadence_callback_dispositions d ON d.action_id=a.id
           LEFT JOIN followup_cadence_contact_notes q ON q.action_id=a.id
           WHERE a.task_id=? ORDER BY a.rowid DESC LIMIT 12""", (task,),
    )]
    for attempt in attempts:
        if attempt["staff_note"] is None:
            del attempt["staff_note"]
    latest_note = db.execute(
        """SELECT q.staff_note AS text,a.at,n.label AS author
           FROM followup_cadence_actions a JOIN followup_cadence_contact_notes q ON q.action_id=a.id
           JOIN accounts n ON n.id=a.actor_id WHERE a.task_id=? ORDER BY a.rowid DESC LIMIT 1""", (task,),
    ).fetchone()
    bookings = [dict(row) for row in db.execute(
        """SELECT b.at,b.next_at,n.label AS author,
                  :nurse AND EXISTS (
                    SELECT 1 FROM followup_cadence_callback_suggestion_uses s WHERE s.booking_id=b.id
                  ) AS used_patient_suggestion
           FROM followup_cadence_callbacks b
           JOIN accounts n ON n.id=b.nurse_id WHERE b.task_id=:task ORDER BY b.rowid DESC LIMIT 12""",
        {"task": task, "nurse": bool(suggestions_after)},
    )]
    for booking in bookings:
        if not booking["used_patient_suggestion"]:
            del booking["used_patient_suggestion"]
    suggestion = _latest_suggestion(db, state["booking_id"]) if suggestions_after and state["next_callback"] else None
    return {
        "basis": basis, "missing": len(days), "last_day": days[-1] if days else None, "missing_days": days,
        "matched_reports": state["matched_reports"],
        **{key: state[key] for key in ("last_attempt", "last_attempt_outcome", "last_attempt_by", "next_callback")},
        "attempt_count": attempts[0]["total"] if attempts else 0, "attempts": attempts, "bookings": bookings,
        **({"latest_staff_note": dict(latest_note)} if latest_note else {}),
        **({"active_booking": state["booking_id"]} if state["next_callback"]
           and booking_matches_current_plan(db, state["visit_id"], state["booking_id"]) else {}),
        **({"patient_suggestion": dict(suggestion)} if suggestion and suggestion["suggested_at"] > suggestions_after else {}),
    }


def _patient_callback(db: sqlite3.Connection, visit: str, now: datetime, *, nurse_available: bool) -> dict | None:
    contact = db.execute(
        """SELECT next_callback,last_attempt_outcome,last_attempt FROM followup_cadence_contact_state
           WHERE visit_id=? AND closed_at IS NULL""", (visit,),
    ).fetchone()
    if not contact:
        return None
    if not nurse_available:
        return {"state": "handoff", **({"at": contact["next_callback"]} if contact["next_callback"] else {})}
    if next_at := contact["next_callback"]:
        day = datetime.fromisoformat(next_at).astimezone(SHANGHAI).date()
        state = "planned" if next_at > stamp(now) else "awaiting_result" if day < now.astimezone(SHANGHAI).date() else "due"
        return {"state": state, "at": next_at}
    if contact["last_attempt_outcome"] == "no_answer":
        return {"state": "attempted", "at": contact["last_attempt"]}
    if contact["last_attempt_outcome"] == "reached":
        return {"state": "reached", "at": contact["last_attempt"]}
    return {"state": "pending"}


def _direct_reply_locations(db: sqlite3.Connection, visit: str, patient: str, now: datetime) -> list[dict]:
    since = (now.astimezone(UTC) - timedelta(days=7)).isoformat()
    rows = db.execute(
        """WITH signed AS (
             SELECT f.id AS checkin,NULL AS amendment,r.at FROM followup_checkins f
               JOIN followup_checkin_replies r ON r.checkin_id=f.id
               WHERE f.visit_id=:visit AND f.by_patient=:patient
             UNION ALL
             SELECT f.id,c.id,h.at FROM followup_checkins f
               JOIN followup_checkin_amendments c ON c.checkin_id=f.id
               JOIN followup_amendment_actions h ON h.amendment_id=c.id AND h.kind='reply'
               WHERE f.visit_id=:visit AND f.by_patient=:patient
           )
           SELECT s.checkin,s.amendment,o.at IS NOT NULL AS opened
           FROM signed s LEFT JOIN followup_checkin_reply_opens o ON o.checkin_id=s.checkin
             AND o.amendment_id IS s.amendment AND o.patient_id=:patient
           WHERE o.at IS NULL OR s.at>=:since
           ORDER BY opened,s.at DESC,s.checkin DESC,s.amendment DESC LIMIT :size""",
        {"visit": visit, "patient": patient, "since": since, "size": REPLY_HISTORY_PAGE_SIZE},
    )
    return [{"checkin": row["checkin"], "amendment": row["amendment"], "opened": bool(row["opened"])} for row in rows]


def _latest(db: sqlite3.Connection, visit: str) -> sqlite3.Row | None:
    return db.execute(
        """SELECT c.*,coalesce(p.repeat_kind,'daily') AS repeat_kind,r.cadence_id IS NOT NULL AS routine
           FROM followup_cadences c
           LEFT JOIN followup_cadence_preferences p ON p.cadence_id=c.id
           LEFT JOIN followup_cadence_routine_optins r ON r.cadence_id=c.id
           WHERE c.visit_id=? ORDER BY c.id DESC LIMIT 1""", (visit,),
    ).fetchone()


def _active_patient_pause(db: sqlite3.Connection, visit: str, at: str) -> sqlite3.Row | None:
    return db.execute(
        """SELECT p.id,p.through_day FROM followup_cadence_patient_pauses p
           LEFT JOIN followup_cadence_patient_resumes r ON r.pause_id=p.id
           WHERE p.visit_id=? AND p.starts_at<=? AND p.expires_at>? AND r.id IS NULL
           ORDER BY p.starts_at DESC,p.rowid DESC LIMIT 1""", (visit, at, at),
    ).fetchone()


def _quiet_slot(db: sqlite3.Connection, cadence: int, day: str) -> bool:
    return db.execute("SELECT 1 FROM followup_cadence_quiet_slots WHERE cadence_id=? AND day=?",
                      (cadence, day)).fetchone() is not None


def _window(
    fields: dict[str, str], today: datetime, appointment: str,
) -> tuple[date, date, tuple[time, ...], int, list[date]]:
    try:
        first, last = (date.fromisoformat(fields[key]) for key in ("starts", "ends"))
        raw = tuple(fields[key] for key in ("prompt", "reminder", "cutoff"))
        if any(not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value) for value in raw):
            raise ValueError
        times = tuple(time.fromisoformat(value) for value in raw)
        threshold = int(fields["threshold"])
    except ValueError:
        raise WorkflowError(400, "请填写有效的签到日期、时间和复核次数。") from None
    if not (today.date() <= first <= last <= date.fromisoformat(appointment) and (last - first).days < 30):
        raise WorkflowError(400, "签到从今天或之后开始，最多 30 天，并在复诊日内结束。")
    repeat = fields["repeat"]
    dates = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    if repeat == "weekdays":
        dates = [day for day in dates if day.weekday() < 5]
    elif repeat == "alternate":
        dates = dates[::2]
    elif repeat != "daily":
        raise WorkflowError(400, "请选择每天、隔天或周一到周五。")
    if not dates:
        raise WorkflowError(400, "所选日期范围内没有计划签到的日子。")
    if not times[0] < times[1] < times[2]:
        raise WorkflowError(400, "请依次填写提问、补问和转护士的时间。")
    if datetime.combine(dates[0], times[2], SHANGHAI) <= today:
        raise WorkflowError(400, "今天的转交时间已经过去。请调整开始日期或转交时间。")
    if threshold not in {0, 2, 3, 4, 5, 6, 7}:
        raise WorkflowError(400, "医生复核次数可选 2 至 7 次，也可关闭。")
    return first, last, times, threshold, dates


def _signing_days(row: sqlite3.Row, cadence: sqlite3.Row | None, now: datetime) -> dict:
    local = now.astimezone(SHANGHAI)
    today = local.date()
    cutoff = time.fromisoformat(cadence["cutoff"]) if cadence else time(17)
    elapsed = datetime.combine(today, cutoff, SHANGHAI) <= local
    original = date.fromisoformat(cadence["starts"]) if cadence else today
    earliest = max(today, original)
    if earliest == today and elapsed:
        earliest += timedelta(days=1)
    weekdays = earliest + timedelta(days=7 - earliest.weekday()) if earliest.weekday() >= 5 else earliest
    alternate = earliest
    if cadence and cadence["repeat_kind"] == "alternate":
        next_alternate = earliest + timedelta(days=(earliest - original).days % 2)
        if next_alternate <= date.fromisoformat(cadence["ends"]):
            alternate = next_alternate
    appointment = date.fromisoformat(row["appointment"])
    options = {"daily": earliest, "weekdays": weekdays, "alternate": alternate}
    return {**{repeat: day.isoformat() if day <= appointment else None for repeat, day in options.items()},
            "cutoff_passed": elapsed}


def _carry_today(db: sqlite3.Connection, visit: str, schedule: int, today: date, now: datetime) -> None:
    day = today.isoformat()
    earlier = db.execute(
        """SELECT s.prompted_at,s.reminded_at,s.contact_task,s.skipped_at,s.report_id,s.resolved_at,s.cadence_id
           FROM followup_cadence_slots s JOIN followup_cadences c ON s.cadence_id=c.id
           WHERE c.visit_id=? AND s.day=? AND c.id<? ORDER BY c.id DESC LIMIT 1""", (visit, day, schedule),
    ).fetchone()
    quiet = _quiet_slot(db, schedule, day)
    carried = tuple(earlier)[:4] if earlier else (None, None, None, None)
    report = (None, None)
    if earlier and earlier["report_id"] and not earlier["skipped_at"]:
        report = (earlier["report_id"], earlier["resolved_at"])
    elif not quiet and not (earlier and earlier["skipped_at"]):
        unmatched_report = db.execute(
            """SELECT f.id,f.at FROM followup_checkins f WHERE f.visit_id=? AND f.at BETWEEN ? AND ?
                 AND NOT EXISTS (SELECT 1 FROM followup_cadence_voluntary_pause_reports w WHERE w.report_id=f.id)
                 AND NOT EXISTS (SELECT 1 FROM followup_checkin_submissions s WHERE s.checkin_id=f.id AND s.mode='separate')
               ORDER BY f.at DESC,f.rowid DESC LIMIT 1""", (visit, stamp(datetime.combine(today, time.min, SHANGHAI)), stamp(now)),
        ).fetchone()
        if unmatched_report:
            report = tuple(unmatched_report)
    if not quiet and earlier and _quiet_slot(db, earlier["cadence_id"], day):
        # A retired occurrence does not open a new window.
        carried = (None, None, None, earlier["skipped_at"])
    if earlier or report[0]:
        db.execute(
            """UPDATE followup_cadence_slots
               SET prompted_at=?,reminded_at=?,contact_task=?,skipped_at=?,report_id=?,resolved_at=?
               WHERE cadence_id=? AND day=?""",
            (*carried, *report, schedule, day),
        )


def require_occurrence(db: sqlite3.Connection, visit: str, revision: int, occurrence: tuple[int, str], at: str) -> None:
    schedule, day = occurrence
    today = datetime.fromisoformat(at).astimezone(SHANGHAI).date().isoformat()
    if day != today:
        raise WorkflowError(409, "签到日期已变化。请在今天的卡片重新确认。")
    current = _latest(db, visit)
    if not current or not current["enabled"] or current["id"] != schedule or current["revision"] != revision:
        raise WorkflowError(409, "签到安排已更新。请在当前卡片重新确认。")
    if _active_patient_pause(db, visit, at) or _quiet_slot(db, schedule, day):
        raise WorkflowError(409, "这次签到已暂停。你仍可另报一条近况。")
    open_slot = db.execute(
        """SELECT 1 FROM followup_cadence_slots WHERE cadence_id=? AND day=? AND due_at<=?
           AND resolved_at IS NULL AND skipped_at IS NULL""", (schedule, day, at),
    ).fetchone()
    if not open_slot:
        raise WorkflowError(409, "这次签到已处理或还未开始，请刷新核对。")


def routine_occurrence(db: sqlite3.Connection, visit: str, revision: int, occurrence: tuple[int, str], at: str) -> bool:
    """Check the conditions for a validated scheduled occurrence before it is matched to the report."""
    schedule, day = occurrence
    return db.execute(
        """SELECT 1 FROM followup_cadence_routine_optins r
           JOIN followup_cadence_slots s ON s.cadence_id=r.cadence_id
           WHERE r.cadence_id=:schedule AND s.day=:day AND s.due_at<=:at AND :at<s.cutoff_at
             AND s.contact_task IS NULL
             AND NOT EXISTS (SELECT 1 FROM followup_cadence_tasks t
                             WHERE t.visit_id=:visit AND t.kind='contact' AND t.closed_at IS NULL)
             AND coalesce((SELECT a.action FROM actions a WHERE a.visit_id=:visit AND a.revision=:revision
                 AND a.action IN ('ask','answer','withdraw') ORDER BY a.sequence DESC LIMIT 1),'')<>'ask'""",
        {"schedule": schedule, "day": day, "at": at, "visit": visit, "revision": revision},
    ).fetchone() is not None


class FollowupCadence:
    def __init__(self, store: "PilotStore", previsit: "Previsit | None" = None):
        self.store = store
        self.previsit = previsit

    @staticmethod
    def checkin_version(db: sqlite3.Connection, visit: str) -> int:
        return db.execute(
            """SELECT count(*) FROM access_events WHERE visit_id=? AND action IN (
                 'patient_reported_checkin','patient_followed_up_on_reply','patient_amended_checkin','staff_reviewed_checkin',
                 'checkin_referred_to_doctor','doctor_replied_to_checkin',
                 'amendment_review','amendment_refer','amendment_reply','patient_completed_reply_task')""", (visit,),
        ).fetchone()[0]

    def sign(self, token: str, visit: str, fields: dict[str, str], now: datetime | None = None) -> None:
        enabled = fields["enabled"] == "1"
        if fields["enabled"] not in {"0", "1"}:
            raise WorkflowError(400, "请选择有效的签到状态。")
        routine = fields.get("routine", "0") or "0"
        if routine not in {"0", "1"} or (routine == "1" and not enabled):
            raise WorkflowError(400, "请核对例行签到设置。")
        with self.store.tx(write=True) as db:
            now = (now or datetime.now(UTC)).astimezone(SHANGHAI)
            actor = self.store._actor(db, token, "doctor")
            row = self.store._visit(db, actor, visit)
            if routine == "1" and not self.store.enable_routine_checkins:
                raise WorkflowError(409, "科室尚未启用例行签到汇总。")
            if row["revision"] != int(fields["revision"]):
                raise WorkflowError(409, "复诊计划已更新，请重新核对。")
            current = _latest(db, visit)
            if int(fields["schedule"]) != (current["id"] if current else 0):
                raise WorkflowError(409, "签到时间表已更新，请刷新后重试。")
            if enabled:
                if row["withdrawn"] or not self.store._can_route_to_nurse(db, row):
                    raise WorkflowError(409, "请先确认有效计划和接手护士。")
                window = _window(fields, now, row["appointment"])
                first, last, _, threshold, _ = window
                values = first.isoformat(), last.isoformat(), fields["prompt"], fields["reminder"], fields["cutoff"], threshold
                repeat = fields["repeat"]
            else:
                if not current or not current["enabled"]:
                    return
                window = None
                values = tuple(current[key] for key in ("starts", "ends", "prompt", "reminder", "cutoff", "threshold"))
                repeat = current["repeat_kind"]
            self.advance_slots(db, stamp(now), elapsed_visit=visit)
            schedule = db.execute(
                """INSERT INTO followup_cadences
                   (visit_id,revision,doctor_id,signed_at,starts,ends,prompt,reminder,cutoff,threshold,enabled)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (visit, row["revision"], actor["id"], stamp(now), *values, enabled),
            ).lastrowid
            db.execute("INSERT INTO followup_cadence_preferences VALUES (?,?)", (schedule, repeat))
            if routine == "1":
                db.execute("INSERT INTO followup_cadence_routine_optins VALUES (?)", (schedule,))
            if window:
                _, _, times, _, dates = window
                db.executemany(
                    """INSERT INTO followup_cadence_slots (cadence_id,day,due_at,reminder_at,cutoff_at)
                       VALUES (?,?,?,?,?)""",
                    ((schedule, day.isoformat(), *(stamp(datetime.combine(day, value, SHANGHAI)) for value in times))
                     for day in dates),
                )
                if dates[0] == now.date() and schedule is not None:
                    _carry_today(db, visit, schedule, now.date(), now)
            self.store._audit(db, actor["id"], visit, "signed_checkin_schedule" if enabled else "paused_checkin_schedule")

    @staticmethod
    def project(
        db: sqlite3.Connection, row: sqlite3.Row, role: str, now: datetime, reception: dict | None, *,
        previsit: "Previsit | None" = None, with_cursor: bool = False,
    ) -> dict:
        today = now.astimezone(SHANGHAI).date().isoformat()
        pause = _active_patient_pause(db, row["id"], stamp(now))
        cadence = _latest(db, row["id"])
        schedule = None
        if cadence:
            schedule = {key: cadence[key] for key in ("id", "starts", "ends", "prompt", "reminder", "cutoff",
                                                      "threshold", "enabled", "repeat_kind")}
            schedule["needs_resign"] = bool(cadence["enabled"] and cadence["revision"] != row["revision"]
                                            and not row["withdrawn"] and today <= min(cadence["ends"], row["appointment"]))
            schedule["active"] = bool(cadence["enabled"] and not row["withdrawn"]
                                      and cadence["revision"] == row["revision"]
                                      and today <= min(cadence["ends"], row["appointment"]))
        today_slot, next_slot = None, None
        if cadence and schedule and schedule["active"]:
            slot = db.execute(
                """SELECT day,due_at,prompted_at,reminded_at,contact_task,resolved_at,skipped_at,report_id
                   FROM followup_cadence_slots WHERE cadence_id=? AND day=?""", (cadence["id"], today),
            ).fetchone()
            if slot:
                stage = ("answered" if slot["report_id"] and not slot["skipped_at"]
                         else "paused" if _quiet_slot(db, cadence["id"], today)
                         else "skipped" if slot["skipped_at"]
                         else "overdue" if slot["contact_task"] else "reminded" if slot["reminded_at"]
                         else "due" if slot["prompted_at"] else "upcoming")
                today_slot = {"day": slot["day"], "due_at": slot["due_at"], "stage": stage}
                if role == "patient" and stage == "answered":
                    today_slot["report_id"] = slot["report_id"]
            upcoming = db.execute(
                """SELECT s.day,s.due_at FROM followup_cadence_slots s
                   WHERE s.cadence_id=? AND s.day>?
                     AND NOT EXISTS (SELECT 1 FROM followup_cadence_quiet_slots q
                                     WHERE q.cadence_id=s.cadence_id AND q.day=s.day)
                   ORDER BY s.day LIMIT 1""",
                (cadence["id"], today),
            ).fetchone()
            if upcoming:
                next_slot = dict(upcoming)
        result = {"schedule": schedule, "today": today_slot, "next": next_slot, "date": today,
                  "patient_pause": dict(pause) if pause else None}
        if role == "doctor":
            result["signing_days"] = _signing_days(row, cadence, now)
            if cadence is not None and schedule and cadence["routine"]:
                schedule["routine"] = True
        if reception is not None:
            result["reception"] = reception
            result["callback"] = _patient_callback(db, row["id"], now, nurse_available=reception["active"])
            result["callback_availability"] = _patient_callback_availability(db, row["id"], now, reception)
            result["direct_replies"] = _direct_reply_locations(db, row["id"], row["patient_id"], now)
        if role in {"nurse", "doctor"}:
            result["checkin_version"] = FollowupCadence.checkin_version(db, row["id"])
            latest_review = db.execute(
                "WITH reviewed AS (" + REVIEWED_ACTIONS + """)
                   SELECT id,task_id,at,author,message!='' AS reply_sent,seen_at
                   FROM reviewed ORDER BY sent_order DESC LIMIT 1""", {"visit": row["id"]},
            ).fetchone()
            result["tasks"] = [dict(item) for item in db.execute(
                """SELECT t.id,t.kind,t.day,t.reason,t.opened_at,t.closed_at,t.outcome,
                          (SELECT a.at FROM followup_cadence_actions a WHERE a.task_id=t.id
                            ORDER BY a.at DESC,a.rowid DESC LIMIT 1) AS last_attempt,
                          (SELECT a.id FROM followup_cadence_actions a WHERE a.task_id=t.id AND a.outcome='reviewed'
                            ORDER BY a.rowid DESC LIMIT 1) AS review_id
                   FROM followup_cadence_tasks t WHERE t.visit_id=?
                     AND (t.closed_at IS NULL OR t.id IN (
                       SELECT id FROM followup_cadence_tasks
                       WHERE visit_id=? AND closed_at IS NOT NULL ORDER BY opened_at DESC,id DESC LIMIT 40
                     ))
                   ORDER BY t.closed_at IS NOT NULL,t.opened_at DESC,t.id DESC""", (row["id"], row["id"]),
            )]
            for task in result["tasks"]:
                completed = task["closed_at"]
                task["completed_today"] = bool(
                    completed and datetime.fromisoformat(completed).astimezone(SHANGHAI).date().isoformat() == today
                )
                if task["kind"] == "trend":
                    task["evidence"], task["basis"], _ = _task_evidence(db, task["id"])
                else:
                    task.update(_contact_detail(
                        db, task["id"], suggestions_after=stamp(now) if role == "nurse" and not row["withdrawn"] else "",
                    ))
                    task["callback_planned"] = bool(task["next_callback"] and task["next_callback"] > stamp(now))
                    if task["outcome"] == "reported":
                        reports = [dict(report) for report in db.execute(
                            """SELECT DISTINCT f.id,f.at FROM followup_cadence_slots s
                               JOIN followup_checkins f ON f.id=s.report_id AND f.visit_id=?
                               WHERE s.contact_task=? ORDER BY f.at=? DESC,f.at DESC,f.id DESC LIMIT 40""",
                            (row["id"], task["id"], completed),
                        )]
                        closing = [report for report in reports if report["at"] == completed]
                        task["completion_reports"] = closing if len(closing) == 1 else reports
            result["latest_review"] = None
            if latest_review:
                matching = next((task for task in result["tasks"] if task["id"] == latest_review["task_id"]), None)
                basis = matching["basis"] if matching else _task_evidence(db, latest_review["task_id"])[1]
                result["latest_review"] = {
                    **{field: latest_review[field] for field in ("id", "at", "author", "seen_at")},
                    "reply_sent": bool(latest_review["reply_sent"]), "basis": basis,
                }
        if role in {"patient", "nurse", "doctor"}:
            result["replies"] = [dict(item) for item in db.execute(
                "WITH sent AS (" + SIGNED_REPLIES + """)
                   SELECT id,message,at,author,seen_at FROM sent
                   WHERE seen_at IS NULL OR id IN (
                       SELECT id FROM sent WHERE seen_at IS NOT NULL ORDER BY seen_order DESC LIMIT :size
                   )
                   ORDER BY seen_at IS NOT NULL,sent_order DESC""", {"visit": row["id"], "size": REPLY_HISTORY_PAGE_SIZE},
            )]
        if role == "patient":
            result["next_action"] = None
            result["after_reply_action"] = None
            if reception and not reception["stopped"]:
                unread = db.execute(
                    """SELECT EXISTS (
                           SELECT 1 FROM (
                               SELECT sequence FROM actions
                               WHERE visit_id=:visit AND revision=:revision AND action='answer'
                               ORDER BY sequence DESC LIMIT 1
                           ) a WHERE NOT EXISTS (
                               SELECT 1 FROM followup_question_reply_opens o
                               WHERE o.visit_id=:visit AND o.revision=:revision AND o.patient_id=:patient
                                 AND o.answer_sequence=a.sequence
                           )
                       )""", {"visit": row["id"], "revision": row["revision"], "patient": row["patient_id"]},
                ).fetchone()[0]
                draft = None
                if previsit:
                    draft, cursor = previsit.patient_progress(db, row, with_cursor=with_cursor)
                    if cursor:
                        result["ortho_cursor"] = cursor
                result["next_action"] = next_followup_action(result, now, unread_question=bool(unread), previsit=draft)
                result["after_reply_action"] = next_followup_action(
                    result, now, unread_question=False, skip_replies=True, previsit=draft,
                )
        return result

    def status(
        self, token: str, visit: str, inbox_hint: tuple[int, str] | None = None,
        checkin_hint: tuple[int, tuple[str, ...]] | None = None, *, history_namespace: str | None = None,
    ) -> dict:
        receipts = self.store.reply_task_receipts(token, visit, ("nurse", "doctor", "patient"))
        completed = len(receipts or {})
        with self.store.tx() as db:
            actor = self.store._actor(db, token, ("nurse", "doctor", "patient"))
            row = self.store._visit(db, actor, visit)
            if not row["nurse_id"]:
                raise WorkflowError(404, "这份计划没有签到日程。")
            now = datetime.now(UTC)
            today = now.astimezone(SHANGHAI).date()
            reception = self.store._reception(db, row, today.isoformat()) if actor["role"] == "patient" else None
            state = self.project(db, row, actor["role"], now, reception, previsit=self.previsit, with_cursor=True)
            if "checkin_version" in state:
                state["checkin_version"] += completed
            if reception:
                state["response_window"] = self.store._response_window(db, row["id"], row["revision"])
            editable = bool(reception and not reception["stopped"])
            needs_cursor = actor["role"] in {"doctor", "patient"} and not (editable and self.previsit)
            if needs_cursor and (cursor := self.store.previsit_cursor(db, visit, editable=editable)):
                state["ortho_cursor"] = cursor
            state["rebooking"] = project_rebooking(self.store, db, actor, row)
            if checkin_hint and actor["role"] == "patient":
                seen_version, checkins = checkin_hint
                version = self.checkin_version(db, visit) + completed
                state["checkin_version"] = version
                if seen_version != version:
                    state["checkin_updates"] = [dict(entry) for entry in db.execute(
                        """SELECT f.id,f.amendment_id,f.reviewed_at,f.original_referred_at AS referred_at,f.doctor_pending,
                                  CASE WHEN f.amendment_id IS NULL THEN f.original_replied_at ELSE a.at END AS signed_at
                           FROM followup_checkin_current f JOIN followup_checkins p ON p.id=f.id
                           LEFT JOIN followup_amendment_actions a ON a.amendment_id=f.amendment_id AND a.kind='reply'
                           WHERE p.visit_id=? AND p.by_patient=? AND p.id IN (SELECT value FROM json_each(?))""",
                        (visit, actor["id"], json.dumps(checkins)),
                    )]
            if actor["role"] == "nurse":
                state["invitation"] = {"revision": row["revision"], "issued_at": row["invitation_at"],
                                       "opened_at": row["patient_opened_at"],
                                       "version": self.store._invitation_version(db, row)}
            if inbox_hint:
                inbox = self.store._question_inbox(db, row, actor["role"], today, reception=reception)
                if inbox_hint != (inbox["revision"], inbox["marker"]):
                    state["inbox"] = inbox
                    if inbox_hint[0] == inbox["revision"]:
                        task = self.store._task_projection(db, row, actor["role"], today)
                        inbox["task"] = task
                        if actor["role"] == "patient":
                            inbox["review_options"] = self.store._next_days(row, today)
                            if history_namespace is not None:
                                self.store._add_question_open_proof(db, row, token, history_namespace, task, inbox)
            return state

    def patient_callback(self, token: str, visit: str, revision: int) -> dict | None:
        with self.store.tx() as db:
            patient = self.store._actor(db, token, "patient")
            row = self.store._visit(db, patient, visit)
            self.store._plan_open(row, revision)
            return _patient_callback(db, visit, datetime.now(UTC), nurse_available=self.store._can_route_to_nurse(db, row))

    def patient_callback_history(
        self, token: str, visit: str, revision: int, windows: tuple[tuple[date, str], ...],
    ) -> dict[tuple[date, str], list[dict]]:
        with self.store.tx() as db:
            patient = self.store._actor(db, token, "patient")
            self.store._plan_open(self.store._visit(db, patient, visit), revision)
            history = {}
            for day, period in windows:
                midnight = datetime.combine(day, time.min, SHANGHAI)
                first, last = CALLBACK_HISTORY_HOURS[period]
                history[(day, period)] = [dict(entry) for entry in db.execute(
                    """SELECT a.at,a.outcome FROM followup_cadence_tasks t
                       JOIN followup_cadence_actions a ON a.task_id=t.id
                       WHERE t.visit_id=:visit AND t.kind='contact' AND a.at>=:first AND a.at<:last
                         AND a.outcome IN ('no_answer','reached','contacted','declined')
                       ORDER BY a.at,a.rowid""",
                    {"visit": visit, "first": stamp(midnight + timedelta(hours=first)),
                     "last": stamp(midnight + timedelta(hours=last))},
                )]
            return history

    def patient_checkin_days(self, token: str, visit: str, revision: int, days: tuple[date, ...]) -> list[dict]:
        with self.store.tx() as db:
            patient = self.store._actor(db, token, "patient")
            self.store._plan_open(self.store._visit(db, patient, visit), revision)
            now = datetime.now(UTC)
            now_stamp = stamp(now)
            result = []
            for day in days:
                last = datetime.combine(day + timedelta(days=1), time.min, SHANGHAI) - timedelta(milliseconds=1)
                edge = stamp(min(now, last))
                candidates = db.execute(
                    """SELECT c.enabled,c.revision=(SELECT p.revision FROM plans p
                               WHERE p.visit_id=:visit AND p.published_at<=:edge ORDER BY p.revision DESC LIMIT 1
                           ) AS plan_was_current,
                           s.due_at,s.cutoff_at,s.skipped_at,s.contact_task,r.id AS report_id,r.at AS reported_at,
                           EXISTS (SELECT 1 FROM followup_cadence_quiet_slots q WHERE q.cadence_id=c.id AND q.day=:day) AS quiet
                       FROM followup_cadences c
                       LEFT JOIN followup_cadence_slots s ON s.cadence_id=c.id AND s.day=:day
                       LEFT JOIN followup_checkins r ON r.id=s.report_id AND r.visit_id=c.visit_id AND r.by_patient=:patient
                       WHERE c.visit_id=:visit AND c.signed_at<=:edge
                         AND (c.id=(SELECT max(latest.id) FROM followup_cadences latest
                                    WHERE latest.visit_id=:visit AND latest.signed_at<=:edge)
                              OR r.id IS NOT NULL OR s.skipped_at IS NOT NULL OR s.contact_task IS NOT NULL)
                       ORDER BY c.id DESC""",
                    {"visit": visit, "patient": patient["id"], "day": day.isoformat(), "edge": edge},
                ).fetchall()
                latest = candidates[0] if candidates else None
                saved = min((row for row in candidates if row["report_id"]), key=lambda row: row["reported_at"], default=None)
                item = {"day": day.isoformat()}
                if any(row["skipped_at"] for row in candidates):
                    item["state"] = "skipped"
                elif saved:
                    first_occurrence = next(row for row in reversed(candidates) if row["report_id"] or row["contact_task"])
                    item.update(state="on_time" if saved["reported_at"] < first_occurrence["cutoff_at"] else "late",
                                report_id=saved["report_id"])
                elif any(row["contact_task"] for row in candidates):
                    item["state"] = "cutoff_passed"
                elif latest and latest["enabled"] and latest["plan_was_current"] and latest["due_at"]:
                    item["state"] = ("paused" if latest["quiet"] else "cutoff_passed" if now_stamp >= latest["cutoff_at"]
                                     else "upcoming" if now_stamp < latest["due_at"] else "pending")
                else:
                    item["state"] = "no_schedule"
                result.append(item)
            return result

    def patient_agenda(self, token: str, visit: str, revision: int) -> tuple[dict | None, dict | None]:
        with self.store.tx() as db:
            actor = self.store._actor(db, token, "patient")
            row = self.store._visit(db, actor, visit)
            self.store._plan_open(row, revision)
            if not row["nurse_id"]:
                return None, None
            now = datetime.now(UTC)
            reception = self.store._reception(db, row, now.astimezone(SHANGHAI).date().isoformat())
            agenda = self.project(db, row, "patient", now, reception, previsit=self.previsit)
            return agenda["next_action"], agenda["callback"]

    def _pending_review(self, db: sqlite3.Connection, row: sqlite3.Row, revision: int, task: str, basis: str):
        active = db.execute(
            "SELECT 1 FROM followup_cadence_tasks WHERE visit_id=? AND id=? AND kind='trend' AND closed_at IS NULL",
            (row["id"], task),
        ).fetchone()
        if row["revision"] != revision or not active:
            raise WorkflowError(409, "复核依据已更新，请重新核对。")
        evidence, current_basis, versions = _task_evidence(db, task)
        if current_basis != basis:
            raise WorkflowError(409, "复核依据已更新，请重新核对。")
        return evidence, versions

    def require_voice_review(self, token: str, visit: str, revision: int, task: str, basis: str) -> None:
        with self.store.tx() as db:
            actor = self.store._actor(db, token, "doctor")
            row = self.store._visit(db, actor, visit)
            self._pending_review(db, row, revision, task, basis)

    def _current_contact_for_nurse(
        self, db: sqlite3.Connection, token: str, visit: str, revision: int, task: str, basis: str,
    ) -> tuple[sqlite3.Row, sqlite3.Row, str]:
        actor = self.store._actor(db, token, "nurse")
        row = self.store._visit(db, actor, visit)
        active = db.execute(
            """SELECT 1 FROM followup_cadence_tasks WHERE id=? AND visit_id=?
               AND kind='contact' AND closed_at IS NULL""", (task, visit),
        ).fetchone()
        if row["revision"] != revision or not active or _contact_state(db, task)[1] != basis:
            raise WorkflowError(409, "回访已有更新，请先核对。")
        bound = self.store._bound_source(db, visit, revision)
        return actor, row, self.store._reply_draft_scope(db, actor, visit, bound)

    def require_voice_callback(
        self, token: str, visit: str, revision: int, task: str, basis: str, recorded_assignment: str,
    ) -> str:
        with self.store.tx() as db:
            actor, _, assignment = self._current_contact_for_nurse(db, token, visit, revision, task, basis)
            if assignment != recorded_assignment:
                raise WorkflowError(409, "回访已有交接，请核对后重新录音。")
            return followup_draft_basis("callback-note", actor["id"], visit, assignment, [revision, task, basis])

    def open_callback_number(
        self, token: str, visit: str, revision: int, task: str, basis: str, recorded_assignment: str,
    ) -> str | None:
        with self.store.tx(write=True) as db:
            actor, row, assignment = self._current_contact_for_nurse(db, token, visit, revision, task, basis)
            self.store._require_recovered_plan(db, row)
            if row["withdrawn"] or assignment != recorded_assignment:
                raise WorkflowError(409, "随访或回访交接已有更新，请重新核对。")
            number = current_callback_number(db, visit, datetime.now(UTC))
            if number:
                self.store._audit(db, actor["id"], visit, "opened_consented_callback_number")
            return number

    def _review_draft_basis(self, db: sqlite3.Connection, actor: sqlite3.Row, row: sqlite3.Row,
                            task: str, evidence: list[dict], versions: dict) -> str:
        assignment = self.store._doctor_assignment(db, row["id"], actor["id"])
        members = [[item["day"], item["id"], versions[item["day"]]] for item in evidence]
        return followup_draft_basis("trend", actor["id"], row["id"], assignment, [row["revision"], task, members])

    def review_reply_draft(self, token: str, visit: str, revision: int, task: str, basis: str) -> dict:
        with self.store.tx() as db:
            actor = self.store._actor(db, token, "doctor")
            row = self.store._visit(db, actor, visit)
            evidence, versions = self._pending_review(db, row, revision, task, basis)
            if not evidence:
                raise WorkflowError(409, "这项复核暂无可用于拟稿的患者近况。")
            proof = self._review_draft_basis(db, actor, row, task, evidence, versions)
            latest = evidence[-1]
            source = {"label": "本次复核采用的近况", "days": [item["day"] for item in evidence]}
            return followup_draft(proof, source, detailed=bool((latest.get("correction") or latest)["body"].strip()),
                                  series=len(evidence) > 1)

    def reply_history(self, token: str, visit: str, before: str = "") -> dict:
        with self.store.tx() as db:
            actor = self.store._actor(db, token, ("doctor", "nurse"))
            self.store._visit(db, actor, visit)
            anchor = None
            if before:
                cursor = db.execute(
                    SIGNED_REPLIES + " AND a.id=:reply", {"visit": visit, "reply": before},
                ).fetchone()
                if not cursor:
                    raise WorkflowError(404, "找不到复核回复记录的起点。")
                anchor = cursor["sent_order"]
            replies = [dict(reply) for reply in db.execute(
                "WITH sent AS (" + SIGNED_REPLIES + """)
                   SELECT id,message,at,author,seen_at FROM sent
                   WHERE :anchor IS NULL OR sent_order<:anchor
                   ORDER BY sent_order DESC LIMIT :size""",
                {"visit": visit, "anchor": anchor, "size": REPLY_HISTORY_PAGE_SIZE + 1},
            )]
            page = replies[:REPLY_HISTORY_PAGE_SIZE]
            return {"replies": page, "before": page[-1]["id"] if len(replies) > REPLY_HISTORY_PAGE_SIZE else None}

    def reply_evidence(self, token: str, visit: str, reply: str) -> dict:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, ("doctor", "nurse"))
            self.store._visit(db, actor, visit)
            signed = db.execute(
                SIGNED_REPLIES + " AND a.id=:reply", {"visit": visit, "reply": reply},
            ).fetchone()
            if not signed:
                raise WorkflowError(404, "找不到这条复核回复。")
            evidence = _reply_evidence(db, signed["task_id"], reply)
            self.store._audit(db, actor["id"], visit, "opened_cadence_reply_evidence")
            return {"reply": reply, "seen_at": signed["seen_at"], "entries": evidence}

    def review_evidence(self, token: str, visit: str, review: str) -> dict:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, ("doctor", "nurse"))
            self.store._visit(db, actor, visit)
            action = db.execute(REVIEWED_ACTIONS + " AND a.id=:review", {"visit": visit, "review": review}).fetchone()
            if not action:
                raise WorkflowError(404, "找不到这次复核。")
            entries = _reply_evidence(db, action["task_id"], review)
            _, basis, _ = _task_evidence(db, action["task_id"])
            self.store._audit(db, actor["id"], visit, "opened_cadence_review_evidence")
            return {"review": review, "entries": entries, "basis": basis}

    @staticmethod
    def advance_slots(db: sqlite3.Connection, at: str, *, elapsed_visit: str | None = None) -> None:
        # A plan change or late report first settles elapsed cutoffs for its visit in the same write transaction.
        window = ("s.visit_id=:elapsed_visit AND s.cutoff_at<=:at" if elapsed_visit is not None else
                  """(s.cutoff_at<=:at OR (s.patient_opened_at IS NOT NULL AND
                      (s.prompted_at IS NULL OR (s.reminded_at IS NULL AND s.reminder_at<=:at))))""")
        due = db.execute(
            f"""SELECT s.* FROM followup_cadence_pending_slots s
               WHERE s.due_at<=:at AND {window}
               ORDER BY s.due_at,s.cadence_id""", {"at": at, "elapsed_visit": elapsed_visit},
        ).fetchall()
        for slot in due:
            key = (slot["cadence_id"], slot["day"])
            if at >= slot["cutoff_at"]:
                reason = ("not_invited" if not slot["invitation_at"] else "unopened" if not slot["patient_opened_at"] else "missed"
                          if slot["prompted_at"] else "window_elapsed")
                prior = db.execute(
                    "SELECT id FROM followup_cadence_tasks WHERE visit_id=? AND kind='contact' AND closed_at IS NULL",
                    (slot["visit_id"],),
                ).fetchone()
                task = prior["id"] if prior else uuid4().hex
                if not prior:
                    db.execute(
                        """INSERT INTO followup_cadence_tasks (id,cadence_id,visit_id,kind,day,reason,opened_at)
                           VALUES (?,?,?,'contact',?,?,?)""",
                        (task, slot["cadence_id"], slot["visit_id"], slot["day"], reason, at),
                    )
                db.execute("UPDATE followup_cadence_slots SET contact_task=? WHERE cadence_id=? AND day=?", (task, *key))
            elif not slot["prompted_at"]:
                # Recovery after the reminder time surfaces one current question.
                db.execute("UPDATE followup_cadence_slots SET prompted_at=?,reminded_at=? WHERE cadence_id=? AND day=?",
                           (at, at if at >= slot["reminder_at"] else None, *key))
            else:
                db.execute("UPDATE followup_cadence_slots SET reminded_at=? WHERE cadence_id=? AND day=?", (at, *key))

    def tick(self, now: datetime | None = None) -> None:
        with self.store.tx(write=True) as db:
            current = now or datetime.now(UTC)
            at = stamp(current)
            self.advance_slots(db, at)
            expire_callback_contacts(db, at)
            expire_bedside_codes(db, int(current.timestamp()))
            db.execute(
                """INSERT INTO followup_cadence_runtime VALUES (1,?) ON CONFLICT(id) DO UPDATE
                   SET last_tick_at=excluded.last_tick_at WHERE last_tick_at<excluded.last_tick_at""", (at,),
            )

    def _contact_for_write(self, db: sqlite3.Connection, visit: str, task: str, at: str, basis: str) -> sqlite3.Row:
        self.advance_slots(db, at, elapsed_visit=visit)
        state, current_basis = _contact_state(db, task)
        if basis != current_basis:
            # Keep elapsed days attached even when the submitted clinical action needs a fresh read.
            db.commit()
            raise WorkflowError(409, "回访已有更新，请核对待回访日期和联系记录后再确认。")
        return state

    def skip(self, token: str, visit: str, schedule: int, day: str, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        at = stamp(now)
        if day != now.astimezone(SHANGHAI).date().isoformat():
            raise WorkflowError(409, "签到日期已变化，请刷新。")
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            row = self.store._visit(db, actor, visit)
            self.store._plan_open(row, row["revision"])
            cadence = _latest(db, visit)
            if not cadence or not cadence["enabled"] or schedule != cadence["id"] or cadence["revision"] != row["revision"]:
                raise WorkflowError(409, "签到时间表已更新，请刷新。")
            if _active_patient_pause(db, visit, at) or _quiet_slot(db, schedule, day):
                raise WorkflowError(409, "这次签到已暂停。")
            changed = db.execute(
                """UPDATE followup_cadence_slots SET skipped_at=?
                   WHERE cadence_id=? AND day=? AND due_at<=? AND cutoff_at>? AND prompted_at IS NOT NULL
                     AND resolved_at IS NULL AND skipped_at IS NULL AND contact_task IS NULL""",
                (at, schedule, day, at, at),
            ).rowcount
            if changed:
                self.store._audit(db, actor["id"], visit, "skipped_planned_checkin")
            elif not db.execute("SELECT 1 FROM followup_cadence_slots WHERE cadence_id=? AND day=? AND skipped_at IS NOT NULL",
                                (schedule, day)).fetchone():
                raise WorkflowError(409, "本次签到状态已更新，请刷新。")

    def patient_pause(self, token: str, visit: str, schedule: int, through: str, request: str) -> None:
        try:
            until = date.fromisoformat(through)
            if until.isoformat() != through:
                raise ValueError
        except ValueError:
            raise WorkflowError(400, "请选择有效的暂停结束日期。") from None
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            row = self.store._visit(db, actor, visit)
            previous = db.execute(
                "SELECT visit_id,cadence_id,patient_id,through_day FROM followup_cadence_patient_pauses WHERE id=?", (request,),
            ).fetchone()
            if previous:
                if tuple(previous) != (visit, schedule, actor["id"], through):
                    raise WorkflowError(409, "该请求已用于不同的暂停安排。")
                return
            now = datetime.now(UTC)
            at = stamp(now)
            cadence = _latest(db, visit)
            if not cadence or cadence["id"] != schedule or not cadence["enabled"] or cadence["revision"] != row["revision"]:
                raise WorkflowError(409, "医护安排已改变，请更新后再操作。")
            self.store._plan_open(row, row["revision"])
            if not now.astimezone(SHANGHAI).date().isoformat() <= through <= min(cadence["ends"], row["appointment"]):
                raise WorkflowError(400, "暂停结束日期需在今天与计划结束日之间。")
            if _active_patient_pause(db, visit, at):
                raise WorkflowError(409, "已经有一段生效的暂停安排。")
            expires_at = stamp(datetime.combine(until + timedelta(days=1), time.min, SHANGHAI))
            db.execute("INSERT INTO followup_cadence_patient_pauses VALUES (?,?,?,?,?,?,?)",
                       (request, visit, schedule, actor["id"], at, through, expires_at))
            self.store._audit(db, actor["id"], visit, "patient_paused_scheduled_checkins")

    def patient_resume(self, token: str, visit: str, pause_id: str, request: str) -> None:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            self.store._visit(db, actor, visit)
            previous = db.execute(
                """SELECT r.pause_id,p.visit_id,p.patient_id FROM followup_cadence_patient_resumes r
                   JOIN followup_cadence_patient_pauses p ON p.id=r.pause_id WHERE r.id=?""", (request,),
            ).fetchone()
            if previous:
                if tuple(previous) != (pause_id, visit, actor["id"]):
                    raise WorkflowError(409, "该请求已用于不同的恢复安排。")
                return
            at = stamp(datetime.now(UTC))
            current = _active_patient_pause(db, visit, at)
            if not current or current["id"] != pause_id:
                raise WorkflowError(409, "暂停安排已更新，请刷新后再确认。")
            db.execute("INSERT INTO followup_cadence_patient_resumes VALUES (?,?,?)", (request, pause_id, at))
            self.store._audit(db, actor["id"], visit, "patient_resumed_scheduled_checkins")

    def act(self, token: str, visit: str, task_id: str, outcome: str, request: str, message: str, basis: str,
            disposition: str = "", draft_basis: str = "", *, staff_note: str = "", completed_booking: str = "",
            expected_plan: ReplyPlan | None = None) -> None:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, ("nurse", "doctor"))
            row = self.store._visit(db, actor, visit)
            task = db.execute("SELECT * FROM followup_cadence_tasks WHERE visit_id=? AND id=?", (visit, task_id)).fetchone()
            if not task:
                raise WorkflowError(404, "找不到待办。")
            expected = "nurse" if task["kind"] == "contact" else "doctor"
            if actor["role"] != expected or outcome not in (NURSE_OUTCOMES if expected == "nurse" else ("reviewed",)):
                raise WorkflowError(403, "此待办由负责岗位处理。")
            if message and expected != "doctor":
                raise WorkflowError(400, "回访结果请从当前选项选择。")
            if staff_note and (expected != "nurse" or len(staff_note) > 400):
                raise WorkflowError(400, "交班记录仅用于护士回访，最多 400 字。")
            if draft_basis and (expected != "doctor" or not message):
                raise WorkflowError(400, "拟稿依据仅用于含回复的医生复核。")
            if expected_plan is not None and expected != "doctor":
                raise WorkflowError(400, "随访版次仅用于医生复核。")
            if completed_booking and (expected != "nurse" or outcome != "contacted"):
                raise WorkflowError(400, "只有负责护士登记已完成回访时可以关联原预约。")
            if disposition and (outcome != "no_answer" or disposition not in {"keep", "due"}):
                raise WorkflowError(400, "请选择有效的回拨结果。")
            plan_context = json.dumps(expected_plan, separators=(",", ":")) if expected_plan else ""
            prior = db.execute(
                """SELECT a.task_id,a.actor_id,a.outcome,a.message,coalesce(b.basis,''),coalesce(d.disposition,''),
                          coalesce(q.staff_note,''),coalesce(p.context,''),coalesce(done.booking_id,'')
                   FROM followup_cadence_actions a LEFT JOIN followup_cadence_review_basis b ON b.action_id=a.id
                   LEFT JOIN followup_cadence_callback_dispositions d ON d.action_id=a.id
                   LEFT JOIN followup_cadence_contact_notes q ON q.action_id=a.id
                   LEFT JOIN followup_cadence_reply_plan_receipts p ON p.action_id=a.id
                   LEFT JOIN followup_callback_booking_completions done ON done.action_id=a.id
                   WHERE a.id=?""", (request,),
            ).fetchone()
            if prior and tuple(prior) == (task_id, actor["id"], outcome, message, basis, disposition, staff_note, plan_context, completed_booking):
                return
            self.store._require_recovered_plan(db, row)
            if expected == "nurse" and _contact_request_closed(db, task_id, actor["id"], "attempt", request):
                raise ContactRequestClosed()
            if prior or task["closed_at"]:
                raise WorkflowError(409, "待办已更新，请刷新。")
            at = stamp(datetime.now(UTC))
            booking = None
            versions: dict[str, str | None] = {}
            if expected == "doctor":
                self.store._require_reply_plan(db, row, actor, expected_plan)
                evidence, current_basis, versions = _task_evidence(db, task_id)
                if basis != current_basis:
                    raise WorkflowError(409, "复核依据已更新，请核对患者近况后再确认复核。")
                if draft_basis and draft_basis != self._review_draft_basis(db, actor, row, task_id, evidence, versions):
                    raise ReplyDraftChanged()
            else:
                current = self._contact_for_write(db, visit, task_id, at, basis)
                if completed_booking and (row["withdrawn"] or not current["next_callback"]
                        or completed_booking != current["booking_id"] or not booking_matches_current_plan(db, visit, completed_booking)):
                    raise WorkflowError(409, "这笔原预约或随访归属已变化，请重新核对。")
                if outcome == "no_answer" and current["next_callback"] and not disposition:
                    raise WorkflowError(409, "请刷新回访，确认是提前拨打还是按约回拨。")
                if disposition:
                    if not current["next_callback"]:
                        raise WorkflowError(409, "当前回拨已变化，请重新核对。")
                    if disposition == "due" and at < current["next_callback"]:
                        raise WorkflowError(409, "尚未到约定回拨时间。")
                    booking = current["booking_id"]
            db.execute("INSERT INTO followup_cadence_actions VALUES (?,?,?,?,?,?)",
                       (request, task_id, actor["id"], outcome, at, message))
            if staff_note:
                db.execute("INSERT INTO followup_cadence_contact_notes VALUES (?,?)", (request, staff_note))
            if completed_booking:
                db.execute("INSERT INTO followup_callback_booking_completions VALUES (?,?)", (completed_booking, request))
            if booking:
                db.execute("INSERT INTO followup_cadence_callback_dispositions VALUES (?,?,?)", (request, booking, disposition))
            if basis:
                db.execute("INSERT INTO followup_cadence_review_basis VALUES (?,?)", (request, basis))
            if plan_context:
                db.execute("INSERT INTO followup_cadence_reply_plan_receipts VALUES (?,?)", (request, plan_context))
            if expected == "doctor":
                db.executemany("INSERT INTO followup_cadence_review_snapshots VALUES (?,?,?)",
                               ((request, day, amendment) for day, amendment in versions.items()))
            else:
                self.store._record_callback_handoff_work(db, visit, actor["id"], task_id, attempt=request)
            db.execute("UPDATE followup_cadence_tasks SET outcome=?,closed_at=? WHERE id=?",
                       (outcome, None if outcome in OPEN_CONTACT_OUTCOMES else at, task_id))
            self.store._audit(db, actor["id"], visit, "handled_checkin_task_" + outcome)

    def confirm_reply(self, token: str, visit: str, reply: str) -> str:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            self.store._visit(db, actor, visit)
            exists = db.execute(
                """SELECT 1 FROM followup_cadence_actions a JOIN followup_cadence_tasks t ON t.id=a.task_id
                   WHERE a.id=? AND t.visit_id=? AND t.kind='trend' AND t.closed_at IS NOT NULL
                     AND t.outcome='reviewed' AND a.outcome='reviewed' AND a.message!=''""", (reply, visit),
            ).fetchone()
            if not exists:
                raise WorkflowError(404, "找不到这条复核回复。")
            at = stamp(datetime.now(UTC))
            inserted = db.execute(
                "INSERT INTO followup_cadence_reply_receipts VALUES (?,?,?) ON CONFLICT(reply_id) DO NOTHING",
                (reply, actor["id"], at),
            ).rowcount
            if inserted:
                self.store._audit(db, actor["id"], visit, "confirmed_cadence_reply_seen")
                return at
            return db.execute("SELECT seen_at FROM followup_cadence_reply_receipts WHERE reply_id=?", (reply,)).fetchone()[0]

    def suggest_callback(self, token: str, visit: str, revision: int, booking: str, previous: str,
                         request: str, time_value: str) -> dict:
        callback = _callback_time(time_value)
        with self.store.tx(write=True) as db:
            patient = self.store._actor(db, token, "patient")
            row = self.store._visit(db, patient, visit)
            prior = db.execute(
                """SELECT s.id,s.booking_id,s.patient_id,s.revision,s.previous_id,s.suggested_at,s.recorded_at,task.visit_id
                   FROM followup_cadence_callback_suggestions s JOIN followup_cadence_callbacks b ON b.id=s.booking_id
                   JOIN followup_cadence_tasks task ON task.id=b.task_id WHERE s.id=?""", (request,),
            ).fetchone()
            if prior:
                original = (prior["visit_id"], prior["booking_id"], prior["patient_id"], prior["revision"],
                            prior["previous_id"], prior["suggested_at"])
                if original != (visit, booking, patient["id"], revision, previous or None, callback):
                    raise WorkflowError(409, "这次提交已用于另一条时间建议。")
                return {key: prior[key] for key in ("id", "suggested_at", "recorded_at")}
            self.store._plan_open(row, revision)
            self.store._require_recovered_plan(db, row)
            if not row["nurse_id"] or not self.store._can_route_to_nurse(db, row):
                raise WorkflowError(409, "随访待交接，请先查看科室联系方式。")
            at = stamp(datetime.now(UTC))
            active = _open_callback_for_suggestion(db, visit, booking, at)
            if not active:
                raise WorkflowError(409, "原回拨安排已更新或到时，请核对最新进展。")
            current = _latest_suggestion(db, booking)
            if previous != (current["id"] if current else ""):
                raise WorkflowError(409, "已提交的建议有更新，请先核对。")
            if callback <= at or callback == active["next_callback"]:
                raise WorkflowError(400, "请填写另一个未来可接听的时间。")
            if current and current["suggested_at"] == callback:
                raise WorkflowError(400, "这个建议时间已提交。")
            db.execute("INSERT INTO followup_cadence_callback_suggestions VALUES (?,?,?,?,?,?,?)",
                       (request, booking, patient["id"], revision, previous or None, callback, at))
            self.store._audit(db, patient["id"], visit, "suggested_callback_time")
            return {"id": request, "suggested_at": callback, "recorded_at": at}

    def callback_suggestion_receipt(self, token: str, visit: str, request: str, revision: int, booking: str,
                                    previous: str) -> dict:
        with self.store.tx() as db:
            patient = self.store._actor(db, token, "patient")
            row = self.store._visit(db, patient, visit)
            receipt = db.execute(
                """SELECT s.id,s.suggested_at,s.recorded_at,(
                       SELECT live.booking_id FROM followup_cadence_contact_state live
                       JOIN followup_cadence_callback_suggestion_uses used ON used.booking_id=live.booking_id
                       WHERE live.id=task.id AND live.closed_at IS NULL AND live.next_callback IS NOT NULL
                         AND used.suggestion_id=s.id
                   ) AS adopted_booking
                   FROM followup_cadence_callback_suggestions s
                   JOIN followup_cadence_callbacks original ON original.id=s.booking_id
                   JOIN followup_cadence_tasks task ON task.id=original.task_id
                   WHERE s.id=? AND s.patient_id=? AND task.visit_id=?
                     AND s.revision=? AND s.booking_id=? AND coalesce(s.previous_id,'')=?""",
                (request, patient["id"], visit, revision, booking, previous),
            ).fetchone()
            if receipt:
                return {"state": "recorded", "receipt": dict(receipt)}
            at = stamp(datetime.now(UTC))
            open_booking = row["revision"] == revision and not row["withdrawn"] and (
                _open_callback_for_suggestion(db, visit, booking, at)
            )
            latest = _latest_suggestion(db, booking) if open_booking else None
            may_still_commit = open_booking and previous == (latest["id"] if latest else "")
            return {"state": "pending" if may_still_commit else "unrecorded"}

    def plan_callback(self, token: str, visit: str, task_id: str, time_value: str, request: str, basis: str,
                      suggestion_id: str = "") -> None:
        callback = _callback_time(time_value)
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "nurse")
            row = self.store._visit(db, actor, visit)
            task = db.execute(
                "SELECT kind,outcome,closed_at FROM followup_cadence_tasks WHERE visit_id=? AND id=?", (visit, task_id),
            ).fetchone()
            prior = db.execute(
                """SELECT c.task_id,c.nurse_id,c.next_at,coalesce(b.basis,''),coalesce(s.suggestion_id,'')
                   FROM followup_cadence_callbacks c LEFT JOIN followup_cadence_callback_revisions b ON b.callback_id=c.id
                   LEFT JOIN followup_cadence_callback_suggestion_uses s ON s.booking_id=c.id WHERE c.id=?""", (request,),
            ).fetchone()
            if task and prior and tuple(prior) == (task_id, actor["id"], callback, basis, suggestion_id):
                return
            self.store._require_recovered_plan(db, row)
            if task and task["kind"] == "contact" and _contact_request_closed(db, task_id, actor["id"], "booking", request):
                raise ContactRequestClosed()
            if not task or prior or task["kind"] != "contact" or task["outcome"] not in OPEN_CONTACT_OUTCOMES or task["closed_at"]:
                raise WorkflowError(409, "请先登记联系结果，并核对回访仍在处理中。")
            at = stamp(datetime.now(UTC))
            state = self._contact_for_write(db, visit, task_id, at, basis)
            if suggestion_id:
                suggested = _latest_suggestion(db, state["booking_id"]) if state["next_callback"] and not row["withdrawn"] else None
                if not suggested or suggested["id"] != suggestion_id or suggested["suggested_at"] != callback or callback <= at:
                    raise WorkflowError(409, "患者的接听时间建议已更新或过期，请重新核对。")
            if callback <= at:
                raise WorkflowError(400, "请选择未来的回拨时间。")
            db.execute("INSERT INTO followup_cadence_callbacks VALUES (?,?,?,?,?)", (request, task_id, actor["id"], at, callback))
            db.execute("INSERT INTO followup_callback_booking_plans VALUES (?,?,?)", (request, visit, row["revision"]))
            if state["next_callback"] and booking_matches_current_plan(db, visit, state["booking_id"]):
                db.execute("INSERT INTO followup_callback_booking_replacements VALUES (?,?)", (state["booking_id"], request))
            db.execute("INSERT INTO followup_cadence_callback_revisions VALUES (?,?,?)",
                       (request, basis, state["attempt_id"]))
            if suggestion_id:
                db.execute("INSERT INTO followup_cadence_callback_suggestion_uses VALUES (?,?)", (request, suggestion_id))
            self.store._record_callback_handoff_work(db, visit, actor["id"], task_id, booking=request)
            self.store._audit(db, actor["id"], visit, "planned_nurse_callback")

    def contact_receipt(self, token: str, visit: str, task_id: str, operation: str, request: str, *, finish=False) -> dict:
        with self.store.tx(write=finish) as db:
            actor = self.store._actor(db, token, "nurse")
            self.store._visit(db, actor, visit)
            if not db.execute("SELECT 1 FROM followup_cadence_tasks WHERE id=? AND visit_id=? AND kind='contact'",
                              (task_id, visit)).fetchone():
                raise WorkflowError(404, "找不到这次回访。")
            if operation == "attempt":
                row = db.execute(
                    "SELECT at FROM followup_cadence_actions WHERE task_id=? AND actor_id=? AND id=?",
                    (task_id, actor["id"], request),
                ).fetchone()
            elif operation == "booking":
                row = db.execute(
                    "SELECT at FROM followup_cadence_callbacks WHERE task_id=? AND nurse_id=? AND id=?",
                    (task_id, actor["id"], request),
                ).fetchone()
            else:
                raise WorkflowError(400, "请选择要核对的回访操作。")
            if row:
                return {"saved": True, "at": row["at"]}
            if finish:
                inserted = db.execute(
                    "INSERT INTO followup_cadence_contact_closures VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                    (task_id, actor["id"], operation, request),
                ).rowcount
                if inserted:
                    self.store._audit(db, actor["id"], visit, "finished_nurse_contact_request")
                return {"saved": False, "finished": True}
            if _contact_request_closed(db, task_id, actor["id"], operation, request):
                return {"saved": False, "finished": True}
            return {"saved": False}


def match_report(db: sqlite3.Connection, visit: str, revision: int, checkin: str, trend: str, at: str) -> None:
    day = datetime.fromisoformat(at).astimezone(SHANGHAI).date().isoformat()
    FollowupCadence.advance_slots(db, at, elapsed_visit=visit)
    outstanding = db.execute(
        "SELECT id FROM followup_cadence_tasks WHERE visit_id=? AND kind='contact' AND closed_at IS NULL", (visit,),
    ).fetchone()
    if outstanding and db.execute(
        """UPDATE followup_cadence_slots SET resolved_at=coalesce(resolved_at,?),report_id=?
           WHERE contact_task=? AND day=? AND report_id IS NULL AND skipped_at IS NULL""",
        (at, checkin, outstanding["id"], day),
    ).rowcount:
        db.execute(
            """UPDATE followup_cadence_tasks SET closed_at=?,outcome='reported'
               WHERE id=? AND NOT EXISTS (
                   SELECT 1 FROM followup_cadence_slots WHERE contact_task=?
                     AND report_id IS NULL AND skipped_at IS NULL)
                 AND NOT EXISTS (
                   SELECT 1 FROM followup_cadence_actions WHERE task_id=? AND outcome='reached'
                 )""",
            (at, outstanding["id"], outstanding["id"], outstanding["id"]),
        )
    if pause := _active_patient_pause(db, visit, at):
        db.execute("INSERT INTO followup_cadence_voluntary_pause_reports VALUES (?,?)", (checkin, pause["id"]))
        return
    cadence = _latest(db, visit)
    if not cadence or not cadence["enabled"] or cadence["revision"] != revision or at < cadence["signed_at"]:
        return
    slot = db.execute("SELECT * FROM followup_cadence_slots WHERE cadence_id=? AND day=?", (cadence["id"], day)).fetchone()
    if (not slot or slot["skipped_at"] or slot["report_id"] not in {None, checkin}
            or _quiet_slot(db, cadence["id"], day)):
        return
    if not slot["report_id"]:
        db.execute(
            "UPDATE followup_cadence_slots SET resolved_at=coalesce(resolved_at,?),report_id=? WHERE cadence_id=? AND day=?",
            (at, checkin, cadence["id"], day),
        )
    if trend != "worse" or not cadence["threshold"]:
        return
    evidence: list[tuple[str, str, str | None]] = []
    for item in db.execute(
        """SELECT s.day,s.report_id,f.trend,f.amendment_id FROM followup_cadence_slots s
           LEFT JOIN followup_checkin_current f ON f.id=s.report_id AND s.skipped_at IS NULL
             AND NOT EXISTS (SELECT 1 FROM followup_cadence_voluntary_pause_reports p WHERE p.report_id=f.id)
           WHERE s.cadence_id=? AND s.day<=? ORDER BY s.day DESC""", (cadence["id"], day),
    ):
        if item["trend"] != "worse":
            break
        if evidence:
            following = date.fromisoformat(evidence[-1][1])
            skipped_from = date.fromisoformat(item["day"]) + timedelta(days=1)
            if skipped_from < following and db.execute(
                """SELECT 1 FROM followup_checkin_current f
                   WHERE f.visit_id=? AND f.at>=? AND f.at<? AND f.trend!='worse'
                     AND NOT EXISTS (SELECT 1 FROM followup_checkin_submissions s WHERE s.checkin_id=f.id AND s.mode='separate')
                   LIMIT 1""",
                (visit, stamp(datetime.combine(skipped_from, time.min, SHANGHAI)),
                 stamp(datetime.combine(following, time.min, SHANGHAI))),
            ).fetchone():
                break
        evidence.append((item["report_id"], item["day"], item["amendment_id"]))
    if len(evidence) >= cadence["threshold"]:
        _record_trend_evidence(db, visit, cadence, list(reversed(evidence)), at)


def _record_trend_evidence(
    db: sqlite3.Connection, visit: str, cadence: sqlite3.Row, evidence: list[tuple[str, str, str | None]], at: str,
) -> None:
    previous = db.execute(
        """SELECT t.id,t.closed_at,
                  (SELECT max(day) FROM followup_cadence_evidence WHERE task_id=t.id) AS last_day
           FROM followup_cadence_evidence e JOIN followup_cadence_tasks t ON t.id=e.task_id
           WHERE t.cadence_id=? AND t.kind='trend' AND e.checkin_id IN (SELECT value FROM json_each(?))
           ORDER BY e.day DESC,t.rowid DESC LIMIT 1""", (cadence["id"], json.dumps([item[0] for item in evidence])),
    ).fetchone()
    fresh = [item for item in evidence if item[1] > previous["last_day"]] if previous else evidence
    if not fresh:
        return
    if previous and not previous["closed_at"]:
        task = previous["id"]
        rows = [(*item, "added") for item in fresh]
    else:
        # Include only enough earlier observations to show the configured consecutive-day criterion.
        context_size = max(0, cadence["threshold"] - len(fresh))
        earlier_count = len(evidence) - len(fresh)
        context = evidence[earlier_count - context_size:earlier_count]
        rows = [(*item, "context") for item in context] + [(*item, None) for item in fresh]
        task = uuid4().hex
        reason = "continuing_worse" if previous else "consecutive_worse"
        if not db.execute(
            """INSERT INTO followup_cadence_tasks (id,cadence_id,visit_id,kind,day,reason,opened_at)
               VALUES (?,?,?,'trend',?,?,?) ON CONFLICT(cadence_id,kind,day) DO NOTHING""",
            (task, cadence["id"], visit, fresh[0][1], reason, at),
        ).rowcount:
            return
    db.executemany("INSERT INTO followup_cadence_evidence VALUES (?,?,?)",
                   ((task, report_id, day) for report_id, day, _, _ in rows))
    db.executemany("INSERT INTO followup_cadence_amendment_evidence VALUES (?,?,?)",
                   ((task, day, amendment) for _, day, amendment, _ in rows if amendment))
    db.executemany("INSERT INTO followup_cadence_evidence_provenance VALUES (?,?,?,?)",
                   ((task, day, phase, at) for _, day, _, phase in rows if phase))
