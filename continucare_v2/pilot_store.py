"""A small, authenticated clinic workspace, independent of the sample workspaces."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from base64 import urlsafe_b64encode
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Literal, TypedDict, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from .alignment import _markers
from .care import STEPS, CareEvent, Step, project, shared_progress
from .clinic_time import clinic_date
from .discharge import (
    BoundVisit,
    VisitAuthority,
    VisitSlot,
    hospital_plan_fields,
    manual_slot,
    phone,
)
from .handoff import PATIENT_REF
from .harness import EvidenceContext, KnowledgeResult
from .patient_history_proof import projection_proof
from .pilot_appointment_notice import attach_pending_notices, latest_notice
from .pilot_cadence import (
    SHANGHAI,
    SIGNED_REPLIES,
    FollowupCadence,
    match_report,
    require_occurrence,
    routine_occurrence,
    stamp,
)
from .pilot_desk_search import DeskSearch
from .pilot_learning import observe as observe_public_expression
from .pilot_learning import require_current as require_current_guide_release
from .pilot_rebooking import RebookingSignature, attach_signature
from .pilot_rebooking import project as project_rebooking
from .pilot_reply_tasks import ReplyTaskCompletions, require_receipts, task_key
from .pilot_report_drafts import reconcile_submitted_draft, report_draft_summary
from .previsit_profiles import LEGACY_SPECIALTY, PROFILES, pinned_profile
from .previsit_transfer import TransferReview
from .reply_draft import (
    QuestionAssignmentChanged,
    ReplyDraftChanged,
    ReplyPlan,
    ReplyPlanChanged,
    followup_draft,
    followup_draft_basis,
)
from .store import WorkflowError, check_care_action, token_hash, utc_now
from .tool_learning import reset_tool_learning
from .visit_connections import visit_connections

if TYPE_CHECKING:
    from .previsit import Previsit

DOCUMENTS, QUESTIONS = STEPS
APPOINTMENT = Step(
    "check-appointment", "核对复诊安排", "", "nurse", (("place", "核对到诊地点"),),
    "如果预约通知和这份计划有不同的时间或地点，请联系负责此计划的协调员。", "appointment",
)
TEMPLATES = {step.id: step for step in (DOCUMENTS, QUESTIONS, APPOINTMENT)}
SESSION_SECONDS = 12 * 60 * 60
HISTORY_RECEIPT_GRACE = timedelta(minutes=5)
PUBLIC_GUIDE_LOCK_WAIT = 2.0
LIMIT = 120
PUBLISHERS = ("coordinator", "doctor")
CLINICAL_STAFF = (*PUBLISHERS, "nurse")
PERSONNEL = ("doctor", "nurse", "terminal")
STAFF_QUEUE_LANES = ("priority", "pending", "quiet")


class PaperAppointmentBasis(TypedDict):
    slot: VisitSlot | None
    bound: BoundVisit | None
    instruction: str
    provenance: str
    review_options: list[str]


def local_day() -> date:
    return clinic_date(datetime.now(UTC))


def _staff_queue_lane(item: dict, role: str) -> str:
    if item.get("recovery_history"):
        return "pending" if item.get("recovery_reissue_pending") else "quiet"
    if recovery := item.get("recovery"):
        return "quiet" if recovery["decision"] == "keep_stopped" else "pending"
    contact = item["contact_due"] and not item["callback_planned"]
    pending_handoff = item.get("callback_handoff", {}).get("state") == "pending"
    if role == "doctor":
        priority = item["trend_due"]
        pending = item.get("doctor_work") or item.get("ortho_pending")
    elif role == "nurse":
        priority = item["worsening_checkins"] or (contact and item["callback_at"])
        pending = (contact or pending_handoff or item["unread_checkins"] or item.get("callback_suggestion")
                   or item.get("appointment_notice") or item.get("rebooking_phase") == "nurse"
                   or (item["last_request"] == "ask" and not item["escalated"])
                   or item.get("invitation_unopened_since") or (not item["stopped"] and not item["invitation_at"]))
    else:
        priority = item["owner_unavailable"] or item["overdue"] or (contact and item["callback_at"]) or item["trend_due"]
        pending = (contact or pending_handoff or item["last_action"] == "ask" or item["unread_checkins"]
                   or item["referred_checkins"] or item.get("rebooking_phase") or item.get("appointment_notice") or item["ortho_pending"]
                   or (not item["stopped"] and not item["patient_opened_at"]))
    return "priority" if priority else "pending" if pending else "quiet"


def _group_staff_queue(items: list[dict], role: str) -> None:
    for item in items:
        item["queue_lane"] = _staff_queue_lane(item, role)
    items.sort(key=lambda item: STAFF_QUEUE_LANES.index(item["queue_lane"]))


def _staff_queue_order(item: dict, role: str) -> tuple:
    waiting = item["last_request"] == "ask"
    if role == "nurse":
        work = (item["contact_due"] and not item["callback_planned"], item["worsening_checkins"],
                item.get("rebooking_phase") == "nurse", item.get("callback_suggestion"), waiting and not item["escalated"],
                item["amended_checkins"], item["unread_checkins"],
                item["callback_planned"], not item["stopped"] and not item["invitation_at"])
    else:
        work = (item["trend_due"], item["referred_checkins"], item.get("rebooking_phase") == "doctor",
                waiting and item["escalated"], item.get("ortho_pending"))
    if item.get("recovery_history"):
        return (len(work) + 1, 0, "", True, item["appointment"], item["id"])
    first = next((index for index, pending in enumerate(work) if pending), len(work))
    contact_order, time = 0, ""
    if role == "nurse" and first == 0:
        if item["callback_at"]:
            time = item["callback_at"]
        else:
            contact_order = 2 if item["callback_needs_booking"] or item["callback_not_reached"] else 1
            time = item["contact_opened_at"] or ""
    return first, contact_order, time, first == len(work) and item["stopped"], item["appointment"], item["id"]


def _add_checkin_work_versions(db: sqlite3.Connection, visits: list[dict], actor: sqlite3.Row) -> None:
    unread = actor["role"] in {"nurse", "terminal"}
    referred = actor["role"] in {"doctor", "terminal"}
    pending = {row["id"]: row for row in visits if not row.get("recovery_history")
               and ((unread and row["unread_checkins"]) or (referred and row["referred_checkins"]))}
    if not pending:
        return

    rows = db.execute(
        """SELECT f.visit_id, f.id AS checkin_id, f.amendment_id, coalesce(f.amendment_sequence, 0) AS revision,
                  CASE WHEN :unread THEN f.needs_review ELSE 0 END AS unread,
                  CASE WHEN :referred THEN f.doctor_pending ELSE 0 END AS referred
           FROM followup_checkin_work f
           WHERE f.visit_id IN (SELECT value FROM json_each(:visits))
             AND ((:unread AND f.needs_review) OR (:referred AND f.doctor_pending))
           ORDER BY f.at DESC,f.id DESC""",
        {"visits": json.dumps(list(pending)), "unread": unread, "referred": referred},
    )
    for record in rows:
        row = pending[record["visit_id"]]
        for lane in ("unread", "referred"):
            if record[lane]:
                material = f"{actor['id']}:{row['id']}:{lane}:{record['checkin_id']}:{record['revision']}"
                short = hashlib.sha256(material.encode()).digest()[:12]
                row.setdefault(lane + "_checkin_versions", []).append(urlsafe_b64encode(short).decode("ascii"))
        if actor["role"] == "doctor" and record["referred"]:
            row.setdefault("doctor_work", {}).setdefault("report", {
                "id": record["checkin_id"], "amendment": record["amendment_id"],
            })
    for row in pending.values():
        for key in ("unread_checkin_versions", "referred_checkin_versions"):
            if key in row:
                row[key].sort()


class FollowupUnavailable(WorkflowError):
    def __init__(self):
        super().__init__(409, "随访人员暂不可接收，请通过电话联系。")


class CheckinVersionChanged(WorkflowError):
    def __init__(self):
        super().__init__(409, "患者已更正这条近况，请先核对最新版本。")


class CheckinAssignmentChanged(WorkflowError):
    def __init__(self):
        super().__init__(409, "接手授权有变化。请核对当前近况后再办理。")


class RosterPairChanged(WorkflowError):
    def __init__(self):
        super().__init__(409, "所选医护的名册已有变化。请重新核对患者和人员。")


class PilotStore:
    def __init__(self, path: Path, *, enable_routine_checkins: bool = False, reply_task_url: str = ""):
        self.path = path
        self.enable_routine_checkins = enable_routine_checkins
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDONLY, 0o600)
        os.close(fd)
        with closing(self.connect()) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'workspaces'").fetchone():
                raise ValueError("请使用独立的试点数据文件。")
            # On a fresh file another worker may be changing journal mode. SQLite can
            # report BUSY immediately for this lock upgrade despite the connection timeout.
            deadline = time.monotonic() + 5
            while True:
                try:
                    db.execute("PRAGMA journal_mode = WAL").fetchone()
                    break
                except sqlite3.OperationalError as exc:
                    busy = (getattr(exc, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                    if not busy or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.025)
            schema = Path(__file__).with_name("pilot_schema.sql").read_text(encoding="utf-8")
            schema += """
                CREATE TABLE IF NOT EXISTS reply_task_backend (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1), ledger TEXT NOT NULL, source TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS hospital_followup_scope (
                    account_id TEXT NOT NULL REFERENCES accounts(id),
                    namespace TEXT NOT NULL, subject TEXT NOT NULL, label TEXT NOT NULL,
                    PRIMARY KEY(account_id, namespace, subject)
                );
                CREATE TABLE IF NOT EXISTS hospital_followup_grants (
                    account_id TEXT NOT NULL, namespace TEXT NOT NULL, subject TEXT NOT NULL, grant_id TEXT NOT NULL,
                    PRIMARY KEY(account_id, namespace, subject),
                    FOREIGN KEY(account_id, namespace, subject)
                        REFERENCES hospital_followup_scope(account_id, namespace, subject) ON DELETE CASCADE
                );
                INSERT INTO hospital_followup_grants
                    SELECT account_id, namespace, subject, lower(hex(randomblob(16))) FROM hospital_followup_scope WHERE true
                    ON CONFLICT(account_id, namespace, subject) DO NOTHING;
                CREATE TABLE IF NOT EXISTS hospital_scope_versions (
                    account_id TEXT PRIMARY KEY REFERENCES accounts(id), version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS hospital_scope_pair_receipts (
                    operator TEXT NOT NULL REFERENCES accounts(id), request_id TEXT NOT NULL, request_hash TEXT NOT NULL,
                    doctor_grant TEXT NOT NULL, nurse_grant TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    PRIMARY KEY (operator, request_id)
                );
                CREATE TABLE IF NOT EXISTS hospital_plan_sources (
                    visit_id TEXT NOT NULL REFERENCES visits(id), revision INTEGER NOT NULL,
                    namespace TEXT NOT NULL, subject TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(visit_id, revision)
                );
            """
            schema += Path(__file__).with_name("pilot_team.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_appointment_notice.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_cadence.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("ortho_previsit.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_amendments.sql").read_text(encoding="utf-8")
            schema += """
                CREATE TRIGGER IF NOT EXISTS reply_task_external_writer
                BEFORE UPDATE OF completed_at ON followup_checkin_reply_tasks
                WHEN EXISTS (SELECT 1 FROM reply_task_backend)
                BEGIN SELECT RAISE(ABORT, 'external reply task ledger'); END;
            """
            schema += Path(__file__).with_name("pilot_callback_contacts.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_report_drafts.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_bedside.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_push.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_passkeys.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_recovery.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_summary.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_rebooking.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("pilot_learning.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("longitudinal_memory.sql").read_text(encoding="utf-8")
            schema += Path(__file__).with_name("tool_learning.sql").read_text(encoding="utf-8")
            for table in ("reply_task_backend", "actions", "plans", "guide_runs", "access_events", "alignment_drafts", "alignment_events", "hospital_plan_sources",
                          "escalations", "invitation_requests", "followup_staff_transfers", "followup_checkins", "followup_checkin_reviews",
                          "followup_checkin_submissions", "followup_checkin_request_closures", "followup_routine_checkins",
                          "followup_checkin_referrals", "followup_checkin_replies", "followup_cadences",
                          "orthopedic_rounds", "orthopedic_round_events", "orthopedic_prompt_decisions", "orthopedic_handoff_codes",
                          "orthopedic_chart_links", "orthopedic_chart_unlinks", "previsit_transfer_decisions",
                          "previsit_transfer_suspensions",
                          "followup_cadence_actions", "followup_cadence_evidence", "followup_cadence_callbacks",
                          "followup_cadence_contact_notes",
                          "followup_callback_handoffs", "followup_callback_handoff_work", "followup_handoff_signatures",
                          "followup_cadence_evidence_provenance",
                          "followup_cadence_preferences", "followup_cadence_routine_optins", "followup_checkin_amendments", "followup_amendment_actions",
                          "followup_cadence_amendment_evidence", "followup_cadence_review_basis",
                          "followup_cadence_review_snapshots", "followup_cadence_reply_plan_receipts",
                          "followup_cadence_patient_pauses", "followup_cadence_patient_resumes",
                          "followup_cadence_voluntary_pause_reports", "followup_cadence_callback_revisions",
                          "followup_cadence_callback_dispositions", "followup_cadence_contact_closures",
                          "followup_callback_booking_plans", "followup_callback_booking_completions",
                          "followup_callback_booking_replacements",
                          "followup_cadence_callback_suggestions", "followup_cadence_callback_suggestion_uses",
                          "followup_cadence_reply_receipts", "followup_question_replies", "followup_question_reply_opens",
                          "followup_checkin_reply_receipts",
                          "followup_checkin_reply_closures", "followup_checkin_reply_opens",
                          "followup_backup_snapshots", "followup_backup_cases", "followup_recovery_reviews",
                          "followup_backup_archive_holds", "followup_signed_summaries", "followup_summary_requests",
                          "followup_rebooking_events", "followup_guide_improvements", "followup_checkin_reply_context",
                          "hospital_scope_pair_receipts", "followup_appointment_notice_events", "followup_response_windows"):
                for operation in ("UPDATE", "DELETE"):
                    schema += f"""
                        CREATE TRIGGER IF NOT EXISTS frozen_{table}_{operation.lower()}
                        BEFORE {operation} ON {table} BEGIN
                            SELECT RAISE(ABORT, 'immutable record');
                        END;"""
            db.executescript(f"BEGIN IMMEDIATE; {schema} COMMIT;")
            self.reply_tasks = ReplyTaskCompletions.bind(db, reply_task_url)

    def connect(self, *, timeout: float = 5, reusable: bool = False) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=timeout, check_same_thread=not reusable)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA recursive_triggers = ON")
        db.execute("PRAGMA secure_delete = ON")
        return db

    @contextmanager
    def tx(self, *, write: bool = False, timeout: float = 5) -> Iterator[sqlite3.Connection]:
        pool = visit_connections.get() if timeout == 5 else None
        with (pool.lease(self) if pool else closing(self.connect(timeout=timeout))) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def terminal_handoff_receipt(
        self, token: str, visit: str, role: Literal["nurse", "doctor"], recipient: str, basis: str, request_id: str,
    ) -> bool:
        with self.tx() as db:
            terminal = self._actor(db, token, "terminal")
            return db.execute(
                """SELECT 1 FROM followup_staff_transfers
                   WHERE request_id=? AND visit_id=? AND role=? AND actor_id=? AND new_owner=? AND basis=?""",
                (request_id, visit, role, terminal["id"], recipient, basis),
            ).fetchone() is not None

    @staticmethod
    def _audit(db: sqlite3.Connection, actor: str, visit: str | None, operation: str) -> None:
        db.execute(
            "INSERT INTO access_events (actor_id, visit_id, action, occurred_at) VALUES (?, ?, ?, ?)",
            (actor, visit, operation, utc_now()),
        )

    @staticmethod
    def _add_account(db: sqlite3.Connection, name: str, role: str) -> tuple[str, str]:
        account_id, credential = uuid4().hex, secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO accounts VALUES (?, ?, ?, ?, NULL)",
            (account_id, name, role, token_hash(credential)),
        )
        return account_id, credential

    @staticmethod
    def _staff_account(db: sqlite3.Connection, label: str, role: str) -> tuple[str, str]:
        if role not in PERSONNEL or not label.strip() or len(label.strip()) > 80:
            raise WorkflowError(400, "请填写姓名并选择有效角色。")
        account, code = PilotStore._add_account(db, label.strip(), "coordinator")
        db.execute("INSERT INTO staff_roles VALUES (?, ?)", (account, role))
        return account, code

    def issue_staff(self, label: str, role: str, *, token: str | None = None) -> tuple[str, str]:
        with self.tx(write=True) as db:
            operator = self._actor(db, token, "terminal") if token else None
            if operator and role not in {"doctor", "nurse"}:
                raise WorkflowError(403, "终端只能开通医生和护士账号。")
            account, code = self._staff_account(db, label, role)
            self._audit(db, operator["id"] if operator else account, None, "created_" + role)
            return account, code

    @staticmethod
    def _require_nurse(db: sqlite3.Connection, nurse: str, authority: VisitAuthority | None = None) -> None:
        if not db.execute(
            """SELECT 1 FROM staff_roles r JOIN accounts a ON a.id=r.account_id
               WHERE r.account_id=? AND r.kind='nurse' AND a.revoked_at IS NULL""", (nurse,),
        ).fetchone():
            raise WorkflowError(400, "请选择在用的随访护士。")
        if authority:
            PilotStore._hospital_label(db, nurse, authority["namespace"], authority["subject"])

    def nurses(self, token: str) -> list[dict]:
        with self.tx() as db:
            self._actor(db, token, "doctor")
            return [dict(row) for row in db.execute(
                """SELECT a.id, a.label FROM accounts a JOIN staff_roles r ON r.account_id=a.id
                   WHERE r.kind='nurse' AND a.revoked_at IS NULL ORDER BY a.label, a.id"""
            )]

    def coordinator(self, label: str) -> tuple[str, str]:
        if not label.strip() or len(label) > 80:
            raise ValueError("请输入不超过 80 字的协调员姓名。")
        with self.tx(write=True) as db:
            return self._add_account(db, label.strip(), "coordinator")

    def revoke(self, account: str) -> None:
        with self.tx(write=True) as db:
            if not db.execute("UPDATE accounts SET revoked_at = ? WHERE id = ?", (utc_now(), account)).rowcount:
                raise WorkflowError(404, "找不到这个账号。")
            db.execute("DELETE FROM account_sessions WHERE account_id = ?", (account,))
            db.execute("DELETE FROM patient_passkeys WHERE account_id = ?", (account,))
            db.execute("DELETE FROM followup_push_devices WHERE visit_id IN (SELECT id FROM visits WHERE patient_id=?)", (account,))
            self._audit(db, account, None, "operator_revoked")

    def transfer(self, visit: str, coordinator: str) -> None:
        with self.tx(write=True) as db:
            new_owner = db.execute(
                "SELECT 1 FROM accounts a WHERE id=? AND role='coordinator' AND revoked_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM staff_roles r WHERE r.account_id=a.id)",
                (coordinator,),
            ).fetchone()
            if new_owner is None:
                raise WorkflowError(400, "请选择仍在使用的协调员账号。")
            if db.execute("SELECT 1 FROM visit_staffing WHERE visit_id=?", (visit,)).fetchone():
                raise WorkflowError(409, "此计划由医生签署。请通过院内工作台交接随访。")
            changed = db.execute("UPDATE visits SET coordinator_id = ? WHERE id = ?", (coordinator, visit))
            if not changed.rowcount:
                raise WorkflowError(404, "找不到这份计划。")
            self._audit(db, coordinator, visit, "operator_transferred")

    def rotate_coordinator(self, account: str) -> str:
        credential = secrets.token_urlsafe(32)
        with self.tx(write=True) as db:
            updated = db.execute(
                """UPDATE accounts SET credential_hash = ?
                   WHERE id = ? AND role = 'coordinator' AND revoked_at IS NULL""",
                (token_hash(credential), account),
            )
            if not updated.rowcount:
                raise WorkflowError(404, "找不到仍在使用的协调员账号。")
            db.execute("DELETE FROM account_sessions WHERE account_id = ?", (account,))
            self._audit(db, account, None, "operator_rotated_coordinator")
        return credential

    def backup(self, destination: Path) -> None:
        with NamedTemporaryFile(dir=destination.parent, prefix=".continucare-backup-") as export:
            with closing(self.connect()) as source, closing(sqlite3.connect(export.name)) as target:
                # Hold the read snapshot only for the SQLite copy. Cleanup runs on the export.
                source.execute("BEGIN")
                captured_at = utc_now()
                source.execute("SELECT max(rowid) FROM followup_backup_snapshots").fetchone()
                source.backup(target)
                source.rollback()
                target.execute("PRAGMA foreign_keys = ON")
                target.execute("PRAGMA secure_delete = ON")
                with target:
                    snapshot = uuid4().hex
                    previous = target.execute("SELECT id FROM followup_backup_snapshots ORDER BY rowid DESC LIMIT 1").fetchone()
                    target.execute("INSERT INTO followup_backup_snapshots VALUES (?,?)", (snapshot, captured_at))
                    parameters = {"snapshot": snapshot, "previous": previous[0] if previous else None,
                                  "captured_at": captured_at,
                                  "day": datetime.fromisoformat(captured_at).astimezone(SHANGHAI).date().isoformat()}
                    target.execute(
                        """INSERT INTO followup_backup_cases
                           SELECT :snapshot,v.id,v.revision,coalesce(b.evidence_through,:captured_at),coalesce(v.invitation_at,b.invited_at),
                                  coalesce(v.patient_opened_at,b.opened_at),
                                  CASE WHEN r.decision='keep_stopped' THEN r.sequence
                                       WHEN r.sequence IS NULL THEN b.inherited_stop_review END
                           FROM followup_staffing_current v JOIN plans p ON p.visit_id=v.id AND p.revision=v.revision
                           LEFT JOIN followup_backup_cases b ON b.snapshot_id=:previous AND b.visit_id=v.id AND b.revision=v.revision
                           LEFT JOIN followup_recovery_reviews r ON r.sequence=(SELECT r.sequence FROM followup_recovery_reviews r
                               WHERE r.snapshot_id=b.snapshot_id AND r.visit_id=b.visit_id
                               ORDER BY r.sequence DESC LIMIT 1)
                           WHERE (NOT v.withdrawn AND p.appointment>=:day) OR b.visit_id IS NOT NULL
                              OR EXISTS (SELECT 1 FROM followup_rebookings r WHERE r.visit_id=v.id AND r.phase IN ('nurse','doctor'))
                              OR EXISTS (SELECT 1 FROM followup_cadence_tasks t
                                         WHERE t.visit_id=v.id AND t.closed_at IS NULL)
                              OR EXISTS (SELECT 1 FROM followup_appointment_notice_pending n WHERE n.visit_id=v.id)
                              OR EXISTS (SELECT 1 FROM followup_checkin_work f
                                         WHERE f.visit_id=v.id AND (f.needs_review OR f.doctor_pending))
                              OR (SELECT a.action FROM actions a WHERE a.visit_id=v.id AND a.revision=v.revision
                                    AND a.action IN ('ask','answer','withdraw') ORDER BY a.sequence DESC LIMIT 1)='ask'""",
                        parameters,
                    )
                    target.execute(
                        """INSERT INTO followup_backup_archive_holds
                           SELECT b.snapshot_id,b.visit_id FROM followup_backup_cases b
                           JOIN visits v ON v.id=b.visit_id JOIN plans p ON p.visit_id=v.id AND p.revision=v.revision
                           LEFT JOIN followup_backup_cases before
                             ON before.snapshot_id=:previous AND before.visit_id=v.id AND before.revision=v.revision
                           LEFT JOIN followup_backup_archive_holds archived
                             ON archived.snapshot_id=before.snapshot_id AND archived.visit_id=before.visit_id
                           WHERE b.snapshot_id=:snapshot AND (archived.visit_id IS NOT NULL OR
                             (before.visit_id IS NULL AND (v.withdrawn OR p.appointment<:day)))""",
                        parameters,
                    )
                    target.execute("DELETE FROM followup_push_devices")
                    target.execute("DELETE FROM followup_callback_contacts")
                    target.execute("DELETE FROM followup_patient_report_drafts")
                    target.execute("DELETE FROM timeline_progress")
                    reset_tool_learning(target)
                    target.execute("DELETE FROM followup_bedside_codes")
                    target.execute("DELETE FROM followup_push_device_sessions")
                    target.execute("DELETE FROM followup_push_runtime")
                    target.execute("DELETE FROM account_sessions")
                    target.execute("DELETE FROM patient_passkeys")
                    target.execute("DELETE FROM passkey_challenges")
                    target.execute("UPDATE accounts SET credential_hash = lower(hex(randomblob(32)))")
                    target.execute("DELETE FROM hospital_followup_scope")
                    target.execute("UPDATE visit_staffing SET invitation_at=NULL,patient_opened_at=NULL")
                    target.execute("DELETE FROM followup_cadence_runtime")
                    target.execute("DELETE FROM orthopedic_prompt_shape_counts")
                    target.execute("DELETE FROM followup_guide_observations")
                    target.execute("UPDATE followup_guide_observation_seed SET secret=randomblob(32) WHERE id=1")
                    target.execute("UPDATE followup_plan_display_seed SET secret=randomblob(32) WHERE id=1")
                    target.execute(
                        """UPDATE followup_guide_restore_floor
                           SET through_version=(SELECT coalesce(max(version),0) FROM followup_guide_improvements) WHERE id=1""",
                    )
                    target.execute("UPDATE visits SET withdrawn = 1")
                target.execute("VACUUM")
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or target.execute("PRAGMA foreign_key_check").fetchone():
                    raise WorkflowError(500, "备份完整性检查未通过。")
            os.link(export.name, destination)

    def login(self, credential: str, *, role: str | None = None, reminder_device: str = "") -> str:
        with self.tx(write=True) as db:
            account = db.execute(
                """SELECT a.id FROM accounts a LEFT JOIN staff_roles r ON r.account_id=a.id
                   WHERE a.credential_hash=? AND a.revoked_at IS NULL
                   AND (? IS NULL OR COALESCE(r.kind,a.role)=?)
                   AND NOT EXISTS (SELECT 1 FROM visits v JOIN visit_staffing s ON s.visit_id=v.id
                                   WHERE v.patient_id=a.id AND s.invitation_at IS NULL)""",
                (token_hash(credential), role, role),
            ).fetchone()
            if account is None:
                raise WorkflowError(401, "访问码无效。请联系你的随访协调员。")
            return self._issue_session(db, account["id"], reminder_device)

    @classmethod
    def _issue_session(cls, db: sqlite3.Connection, account: str, reminder_device: str) -> str:
        if reminder_device:
            db.execute(
                """DELETE FROM followup_push_devices WHERE device_id=?
                   AND visit_id IN (SELECT id FROM visits WHERE patient_id<>?)""", (reminder_device, account),
            )
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        hashed, expires = token_hash(token), now + SESSION_SECONDS
        db.execute("DELETE FROM account_sessions WHERE expires <= ?", (now,))
        db.execute("DELETE FROM followup_push_device_sessions WHERE expires <= ?", (now,))
        db.execute("INSERT INTO account_sessions VALUES (?, ?, ?)", (hashed, account, expires))
        if reminder_device:
            db.execute(
                """INSERT INTO followup_push_device_sessions VALUES (?,?,?)
                   ON CONFLICT(device_hash) DO UPDATE SET session_hash=excluded.session_hash,expires=excluded.expires""",
                (token_hash(reminder_device), hashed, expires),
            )
        cls._audit(db, account, None, "signed_in")
        return token

    def logout(self, token: str) -> None:
        with self.tx(write=True) as db:
            hashed = token_hash(token)
            db.execute(
                """DELETE FROM followup_push_devices WHERE visit_id IN (
                       SELECT v.id FROM visits v JOIN account_sessions s ON s.account_id=v.patient_id WHERE s.token_hash=?
                   )""", (hashed,),
            )
            db.execute("DELETE FROM account_sessions WHERE token_hash = ?", (hashed,))

    @staticmethod
    def _actor(db: sqlite3.Connection, token: str, role: str | tuple[str, ...] | None = None) -> sqlite3.Row:
        actor = db.execute(
            """SELECT a.id, a.label, COALESCE(r.kind,a.role) AS role
               FROM accounts a JOIN account_sessions s ON a.id = s.account_id
               LEFT JOIN staff_roles r ON a.id=r.account_id
               WHERE s.token_hash = ? AND s.expires > ? AND a.revoked_at IS NULL""",
            (token_hash(token), int(time.time())),
        ).fetchone()
        if actor is None:
            raise WorkflowError(401, "请使用访问码登录。")
        allowed = (role,) if isinstance(role, str) else role
        if allowed and actor["role"] not in allowed:
            raise WorkflowError(403, "该账号没有执行此操作的权限。")
        return actor

    @staticmethod
    def _visit(db: sqlite3.Connection, actor: sqlite3.Row, visit: str) -> sqlite3.Row:
        row = db.execute(
            """SELECT v.*, c.label AS coordinator, c.revoked_at IS NULL AS coordinator_active,
                      d.label AS doctor, d.revoked_at IS NULL AS doctor_active,
                      t.nurse_id, t.invitation_at, t.patient_opened_at,
                      p.instruction, p.provenance, p.kind, p.appointment, p.published_at,
                      EXISTS (
                        SELECT 1 FROM escalations e WHERE e.visit_id=v.id AND e.revision=v.revision
                          AND e.question_sequence=(SELECT max(sequence) FROM actions x
                            WHERE x.visit_id=v.id AND x.revision=v.revision AND x.action IN ('ask','answer','withdraw'))
                      ) AS escalated
               FROM visits v JOIN accounts d ON d.id=v.coordinator_id JOIN plans p
                 ON p.visit_id=v.id AND p.revision=v.revision
               LEFT JOIN visit_staffing t ON t.visit_id=v.id
               JOIN accounts c ON c.id=coalesce(t.nurse_id,v.coordinator_id)
               WHERE v.id=? AND (?=v.coordinator_id OR ?=v.patient_id OR ?=t.nurse_id)
                 AND NOT (?=v.patient_id AND t.nurse_id IS NOT NULL AND t.invitation_at IS NULL)""",
            (visit, actor["id"], actor["id"], actor["id"], actor["id"]),
        ).fetchone()
        if row is None or actor["role"] == "terminal":
            raise WorkflowError(404, "找不到可访问的准备计划。")
        if actor["role"] in {"doctor", "nurse"}:
            bound = PilotStore._bound_source(db, visit, row["revision"])
            if bound is not None:
                PilotStore._hospital_label(db, actor["id"], bound["namespace"], bound["subject"])
            review = PilotStore._recovery_review(db, visit) if row["withdrawn"] else None
            if review and not review["decision"]:
                raise WorkflowError(404, "这份随访正在由医院终端核对恢复。")
        return row

    def role(self, token: str, allowed: str | tuple[str, ...]) -> str:
        with self.tx() as db:
            return self._actor(db, token, allowed)["role"]

    def session_account(self, token: str) -> str:
        with self.tx() as db:
            return self._actor(db, token)["id"]

    @staticmethod
    def _can_route_to_nurse(db: sqlite3.Connection, row: sqlite3.Row) -> bool:
        if not row["coordinator_active"]:
            return False
        bound = PilotStore._bound_source(db, row["id"], row["revision"])
        if not bound or not row["nurse_id"]:
            return True
        return db.execute(
            "SELECT 1 FROM hospital_followup_scope WHERE account_id=? AND namespace=? AND subject=?",
            (row["nurse_id"], bound["namespace"], bound["subject"]),
        ).fetchone() is not None

    @staticmethod
    def _reception(db: sqlite3.Connection, row: sqlite3.Row, day: str) -> dict:
        active = PilotStore._can_route_to_nurse(db, row)
        stopped = bool(row["withdrawn"] or row["appointment"] < day)
        return {"coordinator": row["coordinator"], "active": active, "available": active and not stopped,
                "revision": row["revision"], "stopped": stopped}

    @staticmethod
    def _events(db: sqlite3.Connection, row: sqlite3.Row, *, staff: bool = False) -> list[CareEvent]:
        events = db.execute(
            """SELECT a.sequence AS version,a.action,a.actor,a.detail,a.occurred_at,
                      r.id AS reply_id,r.at AS reply_at,r.message,author.label AS reply_author,
                      s.at AS transfer_at,member.label AS transferred_by,responder.label AS answer_author
               FROM actions a
               LEFT JOIN accounts responder ON responder.id=a.actor_id AND a.action='answer'
               LEFT JOIN followup_question_replies q ON q.visit_id=a.visit_id AND q.revision=a.revision
                 AND q.question_sequence=a.sequence
               LEFT JOIN followup_cadence_actions r ON r.id=q.reply_id AND EXISTS (
                 SELECT 1 FROM followup_cadence_tasks t WHERE t.id=r.task_id AND t.visit_id=a.visit_id)
               LEFT JOIN accounts author ON author.id=r.actor_id
               LEFT JOIN escalations s ON s.visit_id=a.visit_id AND s.revision=a.revision
                 AND s.question_sequence=a.sequence
               LEFT JOIN accounts member ON member.id=s.escalated_by
               WHERE a.visit_id=? AND a.revision=? ORDER BY a.sequence""",
            (row["id"], row["revision"]),
        )
        result = []
        for event in events:
            item = cast(CareEvent, {key: event[key] for key in ("version", "action", "actor", "detail", "occurred_at")})
            if event["reply_id"]:
                item["reply_source"] = {"id": event["reply_id"], "at": event["reply_at"],
                                        "author": event["reply_author"], "message": event["message"]}
            if event["answer_author"]:
                item["answer_author"] = event["answer_author"]
            if staff and event["transfer_at"]:
                item["transfer"] = {"at": event["transfer_at"], "author": event["transferred_by"]}
            result.append(item)
        return result

    @staticmethod
    def _next_days(row: sqlite3.Row, today: date | None = None) -> list[str]:
        today = today or local_day()
        options = [(today + timedelta(days=days)).isoformat() for days in (1, 2)]
        return [day for day in options if day < row["appointment"]]

    @staticmethod
    def _plan_open(row: sqlite3.Row, revision: int) -> None:
        if row["withdrawn"] or row["appointment"] < local_day().isoformat():
            raise WorkflowError(409, "这份计划已停止，请联系随访协调员。")
        if row["revision"] != revision:
            raise WorkflowError(409, "医护已更新这份计划，请重新打开。")

    def overview(self, token: str, *, search: DeskSearch | None = None) -> dict[str, object]:
        with self.tx() as db:
            actor = self._actor(db, token, ("doctor", "nurse") if search else None)
            today = local_day().isoformat()
            matched = ""
            if search:
                db.create_function("desk_label_matches", 1, search.matches_label, deterministic=True)
                matched = """), assigned(id) AS (
                       SELECT v.id FROM assigned_staff a JOIN visits v ON v.id=a.id
                       WHERE v.id GLOB :desk_prefix OR desk_label_matches(v.label)"""
            source = "assigned_staff" if search else "assigned"
            visits = db.execute(
                f"""WITH {source}(id) AS (
                       SELECT id FROM visits WHERE coordinator_id=:actor
                       UNION SELECT id FROM visits WHERE patient_id=:actor
                       UNION SELECT visit_id FROM visit_staffing WHERE nurse_id=:actor
                       {matched}
                   ), report_counts AS (
                       SELECT f.visit_id,
                              count(*) FILTER (WHERE f.needs_review) AS unread,
                              count(*) FILTER (WHERE f.needs_review AND f.trend='worse') AS worsening,
                              count(*) FILTER (WHERE f.needs_review AND f.amendment_id IS NOT NULL) AS amended,
                              count(*) FILTER (WHERE f.routine AND f.at>=:routine_since) AS routine,
                              count(*) FILTER (WHERE f.doctor_pending) AS referred
                       FROM assigned a CROSS JOIN followup_checkin_work f ON f.visit_id=a.id
                       GROUP BY f.visit_id
                   ), upcoming_suggestions AS (
                       SELECT w.visit_id,max(s.id) AS marker,min(s.suggested_at) AS suggested_at
                       FROM followup_cadence_callback_suggestions s
                       JOIN followup_cadence_callbacks booking ON booking.id=s.booking_id
                       JOIN followup_cadence_contact_state w ON w.id=booking.task_id AND w.booking_id=booking.id
                       JOIN assigned a ON a.id=w.visit_id
                       WHERE :nurse AND w.closed_at IS NULL AND w.next_callback IS NOT NULL AND s.suggested_at>:now
                         AND s.id=(SELECT latest.id FROM followup_cadence_callback_suggestions latest
                                   WHERE latest.booking_id=s.booking_id ORDER BY latest.rowid DESC LIMIT 1)
                       GROUP BY w.visit_id
                   )
                   SELECT v.id, v.label, v.revision, v.withdrawn, p.appointment, t.nurse_id, t.invitation_at,
                          CASE WHEN :nurse AND t.nurse_id=:actor AND NOT v.withdrawn AND p.appointment>=:today
                               AND t.patient_opened_at IS NULL
                               AND EXISTS (SELECT 1 FROM accounts pa WHERE pa.id=v.patient_id AND pa.revoked_at IS NULL)
                               THEN t.invitation_at END AS invitation_unopened_since,
                          h.visit_id IS NOT NULL AS has_hospital_source,
                          b.visit_id IS NOT NULL AS backed_up,
                          EXISTS (SELECT 1 FROM escalations e WHERE e.visit_id=v.id AND e.revision=v.revision
                            AND e.question_sequence=(SELECT max(sequence) FROM actions x WHERE x.visit_id=v.id
                               AND x.revision=v.revision AND x.action IN ('ask','answer','withdraw'))) AS escalated,
                          coalesce(reports.unread,0) AS unread_checkins,
                          coalesce(reports.worsening,0) AS worsening_checkins,
                          coalesce(reports.amended,0) AS amended_checkins,
                          coalesce(reports.routine,0) AS routine_checkins,
                          coalesce(reports.referred,0) AS referred_checkins,
                          (SELECT count(*) FROM followup_cadence_tasks w
                            WHERE w.visit_id=v.id AND w.kind='contact' AND w.closed_at IS NULL) AS contact_due,
                          (SELECT w.id FROM followup_cadence_tasks w
                            WHERE w.visit_id=v.id AND w.kind='contact' AND w.closed_at IS NULL) AS contact_task,
                          (SELECT w.opened_at FROM followup_cadence_tasks w
                            WHERE w.visit_id=v.id AND w.kind='contact' AND w.closed_at IS NULL) AS contact_opened_at,
                          (SELECT w.next_callback FROM followup_cadence_contact_state w
                            WHERE w.visit_id=v.id AND w.closed_at IS NULL) AS callback_at,
                          (SELECT coalesce(w.next_callback>:now,0) FROM followup_cadence_contact_state w
                            WHERE w.visit_id=v.id AND w.closed_at IS NULL) AS callback_planned,
                          EXISTS (SELECT 1 FROM followup_cadence_contact_state w WHERE w.visit_id=v.id
                            AND w.closed_at IS NULL AND w.next_callback IS NULL
                            AND w.last_attempt_outcome='reached') AS callback_needs_booking,
                          EXISTS (SELECT 1 FROM followup_cadence_contact_state w WHERE :nurse AND w.visit_id=v.id
                            AND w.closed_at IS NULL AND w.next_callback IS NULL
                            AND w.last_attempt_outcome='no_answer') AS callback_not_reached,
                          CASE WHEN t.nurse_id=:actor AND NOT v.withdrawn THEN suggestions.marker END AS callback_suggestion,
                          CASE WHEN t.nurse_id=:actor AND NOT v.withdrawn THEN suggestions.suggested_at END AS callback_suggested_at,
                          (SELECT count(*) FROM followup_cadence_tasks w
                            WHERE w.visit_id=v.id AND w.kind='trend' AND w.closed_at IS NULL) AS trend_due,
                          CASE WHEN :doctor THEN (SELECT w.id FROM followup_cadence_tasks w
                            WHERE w.visit_id=v.id AND w.kind='trend' AND w.closed_at IS NULL
                            ORDER BY w.opened_at DESC,w.id DESC LIMIT 1) END AS trend_task,
                          CASE WHEN :doctor THEN (SELECT a.sequence FROM actions a
                            WHERE a.visit_id=v.id AND a.revision=v.revision AND a.action IN ('ask','answer','withdraw')
                            ORDER BY a.sequence DESC LIMIT 1) END AS question_sequence,
                          CASE WHEN :clinical THEN (SELECT r.phase FROM followup_rebookings r
                            WHERE r.visit_id=v.id AND r.phase IN ('nurse','doctor')) END AS rebooking_phase,
                          CASE WHEN :clinical THEN (SELECT r.id FROM followup_rebookings r
                            WHERE r.visit_id=v.id AND r.phase IN ('nurse','doctor')) END AS rebooking_task,
                          CASE WHEN :doctor THEN (SELECT CASE WHEN e.operation='submit' THEN o.specialty END FROM previsit_rounds o
                            JOIN orthopedic_round_events e ON e.round_id=o.id WHERE o.visit_id=v.id
                            ORDER BY o.sequence DESC,e.version DESC LIMIT 1) END AS ortho_pending,
                          (SELECT a.action FROM actions a WHERE a.visit_id = v.id AND a.revision = v.revision
                               AND a.action IN ('ask','answer','withdraw') ORDER BY a.sequence DESC LIMIT 1) AS last_request
                   FROM assigned a JOIN visits v ON v.id=a.id
                   JOIN plans p ON p.visit_id=v.id AND p.revision=v.revision
                   LEFT JOIN visit_staffing t ON t.visit_id=v.id
                   LEFT JOIN report_counts reports ON reports.visit_id=v.id
                   LEFT JOIN upcoming_suggestions suggestions ON suggestions.visit_id=v.id
                   LEFT JOIN hospital_plan_sources h ON h.visit_id=v.id AND h.revision=v.revision
                   LEFT JOIN hospital_followup_scope scope
                     ON :clinical AND scope.account_id=:actor AND scope.namespace=h.namespace AND scope.subject=h.subject
                     AND CASE WHEN json_valid(h.data) THEN json_extract(h.data,'$.namespace')=h.namespace
                           AND json_extract(h.data,'$.subject')=h.subject END
                   LEFT JOIN followup_backup_current b ON :clinical AND v.withdrawn AND b.visit_id=v.id AND b.revision=v.revision
                   WHERE NOT :terminal
                     AND NOT (v.patient_id=:actor AND t.nurse_id IS NOT NULL AND t.invitation_at IS NULL)
                     AND (NOT :clinical OR h.visit_id IS NULL OR scope.account_id IS NOT NULL)
                   ORDER BY trend_due DESC, worsening_checkins DESC, referred_checkins DESC, escalated DESC,
                      CASE WHEN contact_due>0 AND NOT callback_planned THEN 0 ELSE 1 END,
                      v.withdrawn, CASE WHEN last_request='ask' THEN 0 ELSE 1 END,
                      unread_checkins DESC,p.appointment,v.id""",
                {"now": utc_now(), "today": today, "routine_since": (datetime.now(UTC) - timedelta(days=7)).isoformat(),
                 "desk_prefix": search.prefix if search else "",
                 "actor": actor["id"], "doctor": actor["role"] == "doctor", "nurse": actor["role"] == "nurse",
                 "clinical": actor["role"] in ("doctor", "nurse"), "terminal": actor["role"] == "terminal"},
            )
            items = []
            for item in visits:
                visible = dict(item)
                if visible.pop("backed_up"):
                    review = self._recovery_review(db, item["id"])
                    if review and not review["decision"]:
                        continue
                    visible["recovery_history"] = True
                    if actor["role"] == "doctor" and review and review["decision"] == "resume":
                        visible["recovery_reissue_pending"] = True
                trend, question = visible.pop("trend_task"), visible.pop("question_sequence")
                if actor["role"] in {"nurse", "doctor"}:
                    visible["stopped"] = bool(item["withdrawn"] or item["appointment"] < today)
                if not visible.get("recovery_history"):
                    work = {}
                    if trend:
                        work["trend"] = trend
                    if question and visible["escalated"] and visible["last_request"] == "ask":
                        work["question"] = question
                    if actor["role"] == "doctor" and visible["rebooking_phase"] == "doctor" and not visible["withdrawn"]:
                        work["rebooking"] = visible["rebooking_task"]
                    if work:
                        visible["doctor_work"] = work
                if actor["role"] != "nurse":
                    visible.pop("contact_task")
                    visible.pop("callback_needs_booking")
                    visible.pop("callback_not_reached")
                    visible.pop("callback_suggestion")
                    visible.pop("routine_checkins")
                if not visible.get("callback_suggestion"):
                    visible.pop("callback_suggested_at")
                if not visible["invitation_unopened_since"]:
                    visible.pop("invitation_unopened_since")
                if not visible["rebooking_phase"] or visible.get("recovery_history"):
                    visible.pop("rebooking_phase")
                    visible.pop("rebooking_task")
                if visible["withdrawn"] or visible.get("recovery_history") or not visible.get("ortho_pending"):
                    visible.pop("ortho_pending")
                else:
                    visible["previsit_specialty"] = PROFILES[visible["ortho_pending"]].label
                    visible["ortho_pending"] = True
                items.append(visible)
            if actor["role"] in {"nurse", "doctor"}:
                items.sort(key=lambda item: _staff_queue_order(item, actor["role"]))
                _add_checkin_work_versions(db, items, actor)
            if actor["role"] == "nurse":
                self._add_callback_handoffs(db, items)
                attach_pending_notices(db, items)
            if actor["role"] in {"nurse", "doctor"}:
                _group_staff_queue(items, actor["role"])
            for item in items:
                item.pop("contact_opened_at")
                hospital = item.pop("has_hospital_source")
                if actor["role"] == "patient":
                    for key in ("nurse_id", "invitation_at", "unread_checkins", "worsening_checkins", "amended_checkins", "referred_checkins",
                                "contact_due", "trend_due", "callback_at", "callback_planned"):
                        item.pop(key)
                    if item["withdrawn"] or item["appointment"] < today or hospital:
                        item.pop("appointment")
            return {
                "actor": {"id": actor["id"], "label": actor["label"], "role": actor["role"]},
                "visits": items,
                "templates": [{"id": t.id, "title": t.title} for t in TEMPLATES.values()],
                **({"report_receipt_owner": self._report_receipt_owner(db, actor["id"])}
                   if actor["role"] == "patient" else {}),
            }

    @staticmethod
    def _report_receipt_owner(db: sqlite3.Connection, patient: str) -> str:
        credential = db.execute("SELECT credential_hash FROM accounts WHERE id=?", (patient,)).fetchone()[0]
        return token_hash(f"report-receipt-owner:{patient}:{credential}")[:32]

    def _patient_receipt_scope(self, db: sqlite3.Connection, patient: str, visit: str) -> str:
        owner = self._report_receipt_owner(db, patient)
        return owner + "." + token_hash(f"report-receipt-visit:{owner}:{visit}")[:32]

    def _require_patient_receipt_scope(self, db: sqlite3.Connection, patient: str, visit: str, scope: str) -> None:
        if scope and not secrets.compare_digest(scope.encode(), self._patient_receipt_scope(db, patient, visit).encode()):
            raise WorkflowError(409, "患者入口已更新，请重新打开随访。")

    def _task_projection(self, db: sqlite3.Connection, row: sqlite3.Row, role: str, today: date) -> dict[str, object]:
        events = self._events(db, row, staff=role in CLINICAL_STAFF)
        task = project(TEMPLATES[row["kind"]], events, today)
        for placeholder in ("source", "instruction", "plan_version"):
            task.pop(placeholder)
        if role in CLINICAL_STAFF:
            status, public = shared_progress(events)
            task.update({"status": status, "events": public})
            for key in ("checklist", "review_on"):
                task.pop(key)
            if status != "waiting":
                task.pop("version")
        return task

    def _question_inbox(
        self, db: sqlite3.Connection, row: sqlite3.Row, role: str, today: date, *, reception: dict | None = None,
    ) -> dict:
        counts = db.execute(
            """SELECT coalesce(max(sequence),0) AS version,
                      max(CASE WHEN action='ask' THEN sequence END) AS question
               FROM actions WHERE visit_id=? AND revision=?""", (row["id"], row["revision"]),
        ).fetchone()
        reception = reception if reception is not None else self._reception(db, row, today.isoformat())
        try:
            self._require_referral_doctor(db, row)
            doctor_available = True
        except WorkflowError:
            doctor_available = False
        inbox = {
            "revision": row["revision"], "question": counts["question"], "stopped": reception["stopped"],
            "escalated": bool(row["escalated"]), "coordinator": reception["coordinator"],
            "coordinator_active": reception["active"], "doctor_available": doctor_available,
        }
        if role in CLINICAL_STAFF:
            inbox["doctor"] = row["doctor"]
        elif role == "patient":
            inbox["opened_answer"] = db.execute(
                """SELECT max(answer_sequence) FROM followup_question_reply_opens
                   WHERE visit_id=? AND revision=? AND patient_id=?""", (row["id"], row["revision"], row["patient_id"]),
            ).fetchone()[0]
        raw = [counts["version"], today.isoformat(), inbox]
        inbox["marker"] = hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return inbox

    @staticmethod
    def previsit_cursor(db: sqlite3.Connection, visit: str, *, editable: bool = False,
                        event: sqlite3.Row | None = None) -> dict | None:
        row = event or db.execute("""SELECT r.id,e.version,e.operation,r.specialty,r.specialty_version FROM previsit_rounds r
                            JOIN orthopedic_round_events e ON e.round_id=r.id WHERE r.visit_id=?
                            ORDER BY r.sequence DESC,e.version DESC LIMIT 1""", (visit,)).fetchone()
        if not row:
            return None
        profile = pinned_profile(row["specialty"], row["specialty_version"])
        cursor = {"round": row["id"], "version": row["version"], "chart": PilotStore.previsit_chart_marker(db, visit),
                  "specialty": profile.code, "specialty_label": profile.label}
        if editable and row["operation"] != "sign":
            cursor["suggestions"] = TransferReview.suggestions(db, profile)
        return cursor

    @staticmethod
    def previsit_chart_marker(db: sqlite3.Connection, visit: str) -> str:
        row = db.execute(
            """SELECT l.id,coalesce((SELECT group_concat(u.link_id) FROM orthopedic_chart_unlinks u
                    JOIN json_each(l.ancestors) a ON a.value=u.link_id),'') AS revoked
               FROM orthopedic_chart_links l WHERE l.target_visit=?
               AND NOT EXISTS(SELECT 1 FROM orthopedic_chart_unlinks u WHERE u.link_id=l.id)""", (visit,),
        ).fetchone()
        return hashlib.sha256((row["id"] + row["revoked"]).encode()).hexdigest() if row else ""

    @staticmethod
    def _response_window(db: sqlite3.Connection, visit: str, revision: int) -> dict:
        saved = db.execute(
            """SELECT version,days,opens,closes FROM followup_response_windows
               WHERE visit_id=? AND revision=? ORDER BY version DESC LIMIT 1""",
            (visit, revision),
        ).fetchone()
        return dict(saved) if saved else {"version": 0, "days": "unset", "opens": "", "closes": ""}

    def set_response_window(
        self, token: str, visit: str, revision: int, version: int, assignment: str, days: str, opens: str, closes: str,
    ) -> dict:
        clock = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
        if days not in {"unset", "daily", "weekdays"} or (days == "unset" and (opens or closes)) or (
            days != "unset" and (not re.fullmatch(clock, opens) or not re.fullmatch(clock, closes) or opens >= closes)
        ):
            raise WorkflowError(400, "请选择有效的处理时段，结束时间要晚于开始时间。")
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "doctor")
            row = self._visit(db, actor, visit)
            self._require_recovered_plan(db, row)
            self._plan_open(row, revision)
            if not row["nurse_id"] or assignment != self._reply_draft_scope(db, actor, visit, self._bound_source(db, visit, revision)):
                raise WorkflowError(409, "随访接手安排已变化，请更新计划后再设置。")
            current = self._response_window(db, visit, revision)
            if (days, opens, closes) == (current["days"], current["opens"], current["closes"]):
                return current
            if current["version"] != version:
                raise WorkflowError(409, "处理时段已更新，请重新读取后再设置。")
            db.execute("INSERT INTO followup_response_windows VALUES (?,?,?,?,?,?,?,?)",
                       (visit, revision, version + 1, actor["id"], days, opens, closes, utc_now()))
            self._audit(db, actor["id"], visit, "signed_followup_response_window")
            return self._response_window(db, visit, revision)

    def detail(
        self, token: str, visit: str, *, record_open: bool = True, history_namespace: str | None = None,
    ) -> dict[str, object]:
        with self.tx(write=record_open) as db:
            actor = self._actor(db, token)
            row = self._visit(db, actor, visit)
            if record_open:
                self._audit(db, actor["id"], visit, "opened_plan")
            if record_open and actor["role"] == "patient" and row["nurse_id"] and not row["patient_opened_at"]:
                at = utc_now()
                FollowupCadence.advance_slots(db, at, elapsed_visit=visit)
                db.execute("UPDATE visit_staffing SET patient_opened_at=? WHERE visit_id=?", (at, visit))
            detail = {key: row[key] for key in (
                "id", "label", "coordinator", "coordinator_active", "revision", "appointment",
                "contact", "withdrawn", "kind",
            )}
            today = local_day()
            inbox = None
            if row["nurse_id"]:
                inbox = self._question_inbox(db, row, actor["role"], today)
                detail["inbox"] = inbox
                if actor["role"] in {"doctor", "patient"} and (round_info := self.previsit_cursor(db, visit)):
                    detail["previsit_specialty"] = round_info["specialty_label"]
                    if round_info["specialty"] == LEGACY_SPECIALTY:
                        detail["ortho_previsit"] = True
                if rebooking := project_rebooking(self, db, actor, row):
                    detail["rebooking"] = rebooking
                for key in ("escalated", "coordinator_active", "doctor_available"):
                    detail[key] = inbox[key]
                if actor["role"] in CLINICAL_STAFF:
                    detail.update({"doctor": row["doctor"], "invitation_at": row["invitation_at"],
                                   "patient_opened_at": row["patient_opened_at"]})
                    bound = self._bound_source(db, visit, row["revision"])
                    if bound:
                        detail["hospital_patient_ref"] = bound["subject"]
                    if actor["role"] in {"doctor", "nurse"}:
                        detail["reply_draft_scope"] = self._reply_draft_scope(db, actor, visit, bound)
                        if actor["role"] == "nurse":
                            detail["invitation_version"] = self._invitation_version(db, row)
                            if notice := latest_notice(db, visit):
                                key = "appointment_notice" if notice["action"] in {"open", "unreached"} else "appointment_notice_result"
                                detail[key] = notice
                        if row["withdrawn"] and (review := self._recovery_review(db, visit)):
                            detail["recovery"] = {key: review[key] for key in ("captured_at", "decision", "basis")}
                elif actor["role"] == "patient":
                    detail["report_receipt_scope"] = self._patient_receipt_scope(db, actor["id"], visit)
                    window = db.execute(
                        "SELECT evidence_through FROM followup_backup_current WHERE visit_id=? AND revision<?",
                        (visit, row["revision"]),
                    ).fetchone()
                    if window:
                        detail["recovered_history_at"] = window["evidence_through"]
                    if draft := report_draft_summary(db, visit):
                        detail["report_draft"] = draft
            source = {key: row[key] for key in ("instruction", "provenance", "published_at")}
            stopped = bool(row["withdrawn"]) or row["appointment"] < today.isoformat()
            if stopped:
                if actor["role"] == "patient":
                    detail.pop("appointment")
                if not row["nurse_id"]:
                    return {**detail, "stopped": True, **(source if actor["role"] in CLINICAL_STAFF else {})}
            task = self._task_projection(db, row, actor["role"], today)
            if actor["role"] == "patient" and inbox is not None and history_namespace is not None:
                self._add_question_open_proof(db, row, token, history_namespace, task, inbox)
            guide = self._guide_entries(db, visit, row["revision"]) if actor["role"] == "patient" and not stopped else []
            if stopped:
                return {**detail, "stopped": True, "task": task, "guide": [],
                        **(source if actor["role"] in CLINICAL_STAFF else {})}
            if row["nurse_id"]:
                detail["response_window"] = self._response_window(db, visit, row["revision"])
            return {
                **detail, **source, "stopped": False, "task": task,
                "review_options": self._next_days(row, today) if actor["role"] == "patient" else [],
                "guide": guide,
            }

    @staticmethod
    def _reply_draft_scope(
        db: sqlite3.Connection, actor: sqlite3.Row, visit: str, bound: VisitAuthority | None,
    ) -> str:
        transfer = db.execute(
            """SELECT coalesce(max(sequence),0) FROM followup_staff_transfers
               WHERE visit_id=? AND role=? AND previous_owner<>new_owner""",
            (visit, actor["role"]),
        ).fetchone()[0]
        grant = db.execute(
            "SELECT grant_id FROM hospital_followup_grants WHERE account_id=? AND namespace=? AND subject=?",
            (actor["id"], bound["namespace"], bound["subject"]),
        ).fetchone() if bound else None
        return f"{transfer}:{grant['grant_id'] if grant else ''}"

    @staticmethod
    def _invitation_version(db: sqlite3.Connection, row: sqlite3.Row) -> str | None:
        if not row["invitation_at"]:
            return None
        issued = db.execute("SELECT request_id FROM invitation_requests WHERE visit_id=? ORDER BY rowid DESC LIMIT 1",
                            (row["id"],)).fetchone()
        return issued["request_id"] if issued else None

    def _question_history_scope(
        self, db: sqlite3.Connection, row: sqlite3.Row, namespace: str,
    ) -> tuple[str, str | None] | None:
        invitation = self._invitation_version(db, row)
        if invitation is None:
            return None
        bound = self._bound_source(db, row["id"], row["revision"])
        if bound and (bound["namespace"] != namespace or not self._bound_granted(db, row, bound)):
            return None
        return invitation, bound["subject"] if bound else None

    def _add_question_open_proof(
        self, db: sqlite3.Connection, row: sqlite3.Row, token: str, namespace: str,
        task: dict[str, object], inbox: dict,
    ) -> None:
        if inbox["stopped"]:
            return
        events = cast(list[CareEvent], task["events"])
        answer = next((event for event in reversed(events) if event["action"] == "answer"), None)
        if answer and answer["actor"] in {"doctor", "nurse"} and (scope := self._question_history_scope(db, row, namespace)):
            inbox["answer_open_proof"] = projection_proof(
                db, token, row["id"], row["revision"], scope[0], answer=answer["version"],
            )

    def _require_history_source(
        self, db: sqlite3.Connection, row: sqlite3.Row, revision: int, namespace: str, subject: str | None,
    ) -> None:
        if revision < 1 or revision > row["revision"]:
            raise WorkflowError(409, "找不到可核对的原随访版次。")
        if revision == row["revision"]:
            return
        original = self._bound_source(db, row["id"], revision)
        if original is None and subject is None:
            return
        if original is None or original["namespace"] != namespace or original["subject"] != subject:
            raise WorkflowError(409, "原随访与当前院内安排无法对应，请联系随访科室。")

    @staticmethod
    def _require_history_receipt_window(db: sqlite3.Connection, row: sqlite3.Row, revision: int, at: str) -> None:
        successor = db.execute(
            "SELECT published_at FROM plans WHERE visit_id=? AND revision=?",
            (row["id"], revision + 1),
        ).fetchone()
        if successor is None or datetime.fromisoformat(at) - datetime.fromisoformat(
            successor["published_at"],
        ) > HISTORY_RECEIPT_GRACE:
            raise WorkflowError(409, "这次查看已超过可补记时间，请核对当前随访安排。")

    def set_hospital_scope(
        self, account: str, namespace: str, subject: str, label: str, *, token: str | None = None,
    ) -> None:
        if not PATIENT_REF.fullmatch(subject) or len(label) > 80:
            raise WorkflowError(400, "请提供有效的院内标识和患者称呼。")
        with self.tx(write=True) as db:
            operator = self._actor(db, token, "terminal") if token else None
            if not db.execute(
                """SELECT 1 FROM accounts a LEFT JOIN staff_roles r ON r.account_id=a.id
                   WHERE a.id=? AND a.revoked_at IS NULL AND COALESCE(r.kind,a.role) IN ('doctor','nurse','coordinator')""",
                (account,),
            ).fetchone():
                raise WorkflowError(404, "该账号不可用，请更新名册后重新选择。")
            if label:
                self._add_hospital_scope(db, account, namespace, subject, label)
            else:
                db.execute("DELETE FROM hospital_followup_scope WHERE account_id=? AND namespace=? AND subject=?",
                           (account, namespace, subject))
            self._bump_roster_version(db, account)
            self._audit(db, operator["id"] if operator else account, None, "hospital_scope_added" if label else "hospital_scope_removed")

    @staticmethod
    def _add_hospital_scope(db: sqlite3.Connection, account: str, namespace: str, subject: str, label: str) -> str:
        db.execute("INSERT INTO hospital_followup_scope VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(account_id, namespace, subject) DO UPDATE SET label=excluded.label",
                   (account, namespace, subject, label))
        db.execute("INSERT INTO hospital_followup_grants VALUES (?, ?, ?, ?) "
                   "ON CONFLICT(account_id, namespace, subject) DO NOTHING",
                   (account, namespace, subject, uuid4().hex))
        return db.execute(
            "SELECT grant_id FROM hospital_followup_grants WHERE account_id=? AND namespace=? AND subject=?",
            (account, namespace, subject),
        ).fetchone()["grant_id"]

    @staticmethod
    def _bump_roster_version(db: sqlite3.Connection, account: str) -> None:
        db.execute("INSERT INTO hospital_scope_versions VALUES (?, 1) "
                   "ON CONFLICT(account_id) DO UPDATE SET version=version+1", (account,))

    @staticmethod
    def _roster_basis(db: sqlite3.Connection, namespace: str) -> str:
        point = db.execute("SELECT id FROM followup_backup_snapshots ORDER BY rowid DESC LIMIT 1").fetchone()
        return token_hash(namespace + "/" + (point["id"] if point else "")) if namespace else ""

    def grant_hospital_team(self, token: str, namespace: str, fields: dict[str, str]) -> dict:
        subject, label, request_id = (fields[key] for key in ("subject", "label", "request_id"))
        if not PATIENT_REF.fullmatch(subject) or not label or len(label) > 80 or fields["doctor"] == fields["nurse"]:
            raise WorkflowError(400, "请核对院内患者标识、显示名及两名医护。")
        fingerprint = token_hash(json.dumps([namespace, fields], sort_keys=True))
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "terminal")
            targets = {row["role"]: row for row in db.execute(
                """SELECT a.id, r.kind AS role, g.grant_id, s.label, coalesce(v.version,0) AS version
                   FROM accounts a JOIN staff_roles r ON r.account_id=a.id
                   LEFT JOIN hospital_followup_scope s
                     ON s.account_id=a.id AND s.namespace=:namespace AND s.subject=:subject
                   LEFT JOIN hospital_followup_grants g
                     ON g.account_id=s.account_id AND g.namespace=s.namespace AND g.subject=s.subject
                   LEFT JOIN hospital_scope_versions v ON v.account_id=a.id
                   WHERE a.revoked_at IS NULL AND ((a.id=:doctor AND r.kind='doctor') OR (a.id=:nurse AND r.kind='nurse'))""",
                {**fields, "namespace": namespace},
            )}
            saved = db.execute("SELECT * FROM hospital_scope_pair_receipts WHERE operator=? AND request_id=?",
                               (actor["id"], request_id)).fetchone()
            if saved:
                if saved["request_hash"] != fingerprint:
                    raise WorkflowError(409, "此提交编号已用于一次授权。请核对原结果。")
                current = all(role in targets and targets[role]["grant_id"] == saved[role + "_grant"]
                              for role in ("doctor", "nurse"))
                return {"recorded_at": saved["recorded_at"], "current": current}
            if fields["basis"] != self._roster_basis(db, namespace) or any(
                role not in targets or str(targets[role]["version"]) != fields[role + "_version"] for role in ("doctor", "nurse")
            ):
                raise RosterPairChanged()
            if any(target["label"] is not None and target["label"] != label for target in targets.values()):
                raise WorkflowError(409, "该院内标识已有不同的患者显示名。请核对输入后再保存。")
            grants = []
            for role in ("doctor", "nurse"):
                target = targets[role]
                grant = target["grant_id"]
                if not grant:
                    grant = self._add_hospital_scope(db, target["id"], namespace, subject, label)
                    self._bump_roster_version(db, target["id"])
                grants.append(grant)
            recorded_at = utc_now()
            db.execute("INSERT INTO hospital_scope_pair_receipts VALUES (?,?,?,?,?,?)",
                       (actor["id"], request_id, fingerprint, *grants, recorded_at))
            self._audit(db, actor["id"], None, "hospital_scope_team_saved")
            return {"recorded_at": recorded_at, "current": True}

    def hospital_roster(self, token: str, namespace: str) -> list[dict]:
        with self.tx() as db:
            actor = self._actor(db, token, PUBLISHERS)
            rows = db.execute("SELECT subject, label FROM hospital_followup_scope WHERE account_id=? AND namespace=? "
                              "ORDER BY label, subject", (actor["id"], namespace))
            return [dict(row) for row in rows]

    @staticmethod
    def _hospital_label(db: sqlite3.Connection, account: str, namespace: str, subject: str) -> str:
        row = db.execute("SELECT label FROM hospital_followup_scope WHERE account_id=? AND namespace=? AND subject=?",
                         (account, namespace, subject)).fetchone()
        if row is None:
            raise WorkflowError(404, "该患者未纳入你的随访名册。")
        return row["label"]

    def hospital_patient(self, token: str, namespace: str, subject: str) -> str:
        with self.tx() as db:
            actor = self._actor(db, token, PUBLISHERS)
            return self._hospital_label(db, actor["id"], namespace, subject)

    @staticmethod
    def _bound_source(db: sqlite3.Connection, visit: str, revision: int) -> VisitAuthority | None:
        source = db.execute("SELECT data FROM hospital_plan_sources WHERE visit_id=? AND revision=?", (visit, revision))
        row = source.fetchone()
        return cast(VisitAuthority, json.loads(row["data"])) if row else None

    @staticmethod
    def _bound_granted(db: sqlite3.Connection, row: sqlite3.Row, bound: VisitAuthority) -> bool:
        scope = "SELECT 1 FROM hospital_followup_scope WHERE account_id=? AND namespace=? AND subject=?"
        doctor = db.execute(scope, (row["coordinator_id"], bound["namespace"], bound["subject"])).fetchone()
        nurse = not row["nurse_id"] or db.execute(scope, (row["nurse_id"], bound["namespace"], bound["subject"])).fetchone()
        return bool(doctor and nurse and row["coordinator_active"] and row["doctor_active"])

    def paper_appointment_basis(
        self, token: str, visit: str, revision: int,
    ) -> PaperAppointmentBasis:
        with self.tx() as db:
            actor = self._actor(db, token, "patient")
            row = self._visit(db, actor, visit)
            self._plan_open(row, revision)
            bound = self._bound_source(db, visit, revision)
            return {
                "slot": None if bound else manual_slot(row["appointment"], row["instruction"]),
                "bound": {**bound, "granted": self._bound_granted(db, row, bound)} if bound else None,
                "instruction": row["instruction"],
                "provenance": row["provenance"],
                "review_options": self._next_days(row),
            }

    def hospital_binding(self, token: str, visit: str, revision: int) -> BoundVisit | None:
        with self.tx() as db:
            actor = self._actor(db, token)
            row = self._visit(db, actor, visit)
            if row["revision"] != revision:
                raise WorkflowError(409, "计划已更新。请重新打开。")
            bound = self._bound_source(db, visit, revision)
            if bound is None:
                return None
            return {**bound, "granted": self._bound_granted(db, row, bound),
                    "stopped": bool(row["withdrawn"]) or row["appointment"] < local_day().isoformat()}

    def patient_contact_phone(self, token: str, visit: str, revision: int) -> dict:
        with self.tx() as db:
            actor = self._actor(db, token, "patient")
            row = self._visit(db, actor, visit)
            if row["revision"] != revision or row["withdrawn"]:
                raise WorkflowError(409, "联系方式有更新，请先打开最新随访。")
            return {"revision": revision, "telephone": phone(row["contact"])}

    @staticmethod
    def _recovery_review(db: sqlite3.Connection, visit: str) -> dict | None:
        row = db.execute(
            """SELECT b.snapshot_id,b.evidence_through AS captured_at,b.inherited_stop_review,
                      held.visit_id IS NOT NULL AS archive,
                      v.doctor_basis,v.nurse_basis,v.doctor_id,v.nurse_id,
                      d.revoked_at AS doctor_revoked,n.revoked_at AS nurse_revoked,a.revoked_at AS patient_revoked,
                      h.visit_id IS NOT NULL AS hospital,gd.grant_id AS doctor_grant,gn.grant_id AS nurse_grant
               FROM followup_backup_current b
               JOIN followup_staffing_current v ON v.id=b.visit_id AND v.revision=b.revision AND v.withdrawn
               JOIN visits w ON w.id=v.id JOIN accounts a ON a.id=w.patient_id
               JOIN accounts d ON d.id=v.doctor_id JOIN accounts n ON n.id=v.nurse_id
               LEFT JOIN hospital_plan_sources h ON h.visit_id=v.id AND h.revision=v.revision
               LEFT JOIN hospital_followup_grants gd ON gd.account_id=v.doctor_id AND gd.namespace=h.namespace AND gd.subject=h.subject
               LEFT JOIN hospital_followup_grants gn ON gn.account_id=v.nurse_id AND gn.namespace=h.namespace AND gn.subject=h.subject
               LEFT JOIN followup_backup_archive_holds held ON held.snapshot_id=b.snapshot_id AND held.visit_id=b.visit_id
               WHERE b.visit_id=?""", (visit,),
        ).fetchone()
        if row is None:
            return None
        review = db.execute(
            """SELECT sequence,assignment,decision FROM followup_recovery_reviews
               WHERE snapshot_id=? AND visit_id=? ORDER BY sequence DESC LIMIT 1""",
            (row["snapshot_id"], visit),
        ).fetchone()
        assignment = hashlib.sha256(json.dumps(list(row), ensure_ascii=False).encode()).hexdigest()
        basis = hashlib.sha256(f"{assignment}:{review['sequence'] if review else ''}".encode()).hexdigest()
        ready = not (row["archive"] or row["doctor_revoked"] or row["nurse_revoked"] or row["patient_revoked"]) and (
            not row["hospital"] or bool(row["doctor_grant"] and row["nurse_grant"]))
        stopped = review["decision"] == "keep_stopped" if review else row["inherited_stop_review"] is not None
        decision = ("keep_stopped" if stopped else
                    "resume" if review and review["assignment"] == assignment and ready else "")
        return {"snapshot_id": row["snapshot_id"], "captured_at": row["captured_at"], "decision": decision,
                "ready": ready, "archive": bool(row["archive"]), "basis": basis, "assignment": assignment}

    def review_recovery(
        self, token: str, visit: str, basis: str, decision: str, request_id: str,
    ) -> None:
        if decision not in {"resume", "keep_stopped"}:
            raise WorkflowError(400, "请选择处理这份恢复记录的方式。")
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "terminal")
            existing = db.execute(
                """SELECT visit_id,actor_id,observed,decision FROM followup_recovery_reviews
                   WHERE request_id=?""", (request_id,),
            ).fetchone()
            if existing:
                if tuple(existing) != (visit, actor["id"], basis, decision):
                    raise WorkflowError(409, "此请求已用于另一项恢复核对。")
                return
            view = self._recovery_review(db, visit)
            if not view or basis != view["basis"]:
                raise WorkflowError(409, "恢复记录或接手人已有变化，请重新核对。")
            if decision == "resume" and not view["ready"]:
                raise WorkflowError(409, "请先核对当前患者入口和医护授权。")
            db.execute(
                """INSERT INTO followup_recovery_reviews
                   (request_id,snapshot_id,visit_id,actor_id,assignment,observed,decision,at) VALUES (?,?,?,?,?,?,?,?)""",
                (request_id, view["snapshot_id"], visit, actor["id"], view["assignment"], basis, decision, utc_now()),
            )
            self._audit(db, actor["id"], visit, "backup_recovery_" + decision)

    @staticmethod
    def _verify_new_hospital_plan(db: sqlite3.Connection, authority: VisitAuthority, *, own_visit: str = "") -> None:
        active = db.execute(
            """SELECT b.visit_id IS NOT NULL AS recovering
               FROM hospital_plan_sources s JOIN visits v ON v.id=s.visit_id AND v.revision=s.revision
               JOIN plans p ON p.visit_id=v.id AND p.revision=v.revision
               LEFT JOIN followup_backup_current b ON b.visit_id=v.id AND b.revision=v.revision
               WHERE s.namespace=? AND s.subject=? AND v.id!=? AND
                 ((NOT v.withdrawn AND p.appointment>=?) OR (b.visit_id IS NOT NULL AND
                   coalesce((SELECT r.decision FROM followup_recovery_reviews r
                     WHERE r.visit_id=b.visit_id AND r.snapshot_id=b.snapshot_id ORDER BY r.sequence DESC LIMIT 1),
                     CASE WHEN b.inherited_stop_review IS NOT NULL THEN 'keep_stopped' ELSE '' END)
                    <>'keep_stopped')) LIMIT 1""",
            (authority["namespace"], authority["subject"], own_visit, local_day().isoformat()),
        ).fetchone()
        if active:
            raise WorkflowError(409, "这位患者已有一份待恢复的随访。请在医院终端按原编号核对。"
                                if active["recovering"] else "这位患者已有一份在用的随访安排。请更新原计划。")

    @staticmethod
    def _require_recovered_plan(db: sqlite3.Connection, row: sqlite3.Row) -> None:
        if row["withdrawn"] and db.execute(
            "SELECT 1 FROM followup_backup_current WHERE visit_id=? AND revision=?",
            (row["id"], row["revision"]),
        ).fetchone():
            raise WorkflowError(409, "这条记录来自已停止的备份。请先核对实际联络情况和当前随访安排。")

    @staticmethod
    def _carry_open_question(db: sqlite3.Connection, row: sqlite3.Row) -> None:
        last = db.execute(
            """SELECT actor_id, actor, action, detail, occurred_at, sequence FROM actions
               WHERE visit_id=? AND revision=? AND action IN ('ask','answer','withdraw','finish')
               ORDER BY sequence DESC LIMIT 1""", (row["id"], row["revision"]),
        ).fetchone()
        if last and last["action"] == "ask":
            db.execute("INSERT INTO actions VALUES (?, ?, 1, ?, ?, ?, 'ask', ?, ?)",
                       (row["id"], row["revision"] + 1, uuid4().hex, last["actor_id"], last["actor"],
                        last["detail"], last["occurred_at"]))
            db.execute(
                """INSERT INTO escalations SELECT visit_id,revision+1,1,escalated_by,at FROM escalations
                   WHERE visit_id=? AND revision=? AND question_sequence=?""",
                (row["id"], row["revision"], last["sequence"]),
            )
            db.execute(
                """INSERT INTO followup_question_replies
                   SELECT visit_id,revision+1,1,reply_id FROM followup_question_replies
                   WHERE visit_id=? AND revision=? AND question_sequence=?""",
                (row["id"], row["revision"], last["sequence"]),
            )

    @staticmethod
    def _write_source(
        db: sqlite3.Connection, visit: str, revision: int, authority: VisitAuthority | None,
    ) -> None:
        if authority is not None:
            db.execute("INSERT INTO hospital_plan_sources VALUES (?, ?, ?, ?, ?)",
                       (visit, revision, authority["namespace"], authority["subject"],
                        json.dumps(authority, ensure_ascii=False)))

    @staticmethod
    def _append_plan(
        db: sqlite3.Connection, visit: str, revision: int, fields: dict[str, str], *,
        authority: VisitAuthority | None = None,
    ) -> None:
        if authority is None and PilotStore._bound_source(db, visit, revision - 1):
            raise WorkflowError(409, "请从医院系统重读，再更新这份复诊计划。")
        kind, day = fields["kind"], fields["appointment"]
        if kind not in TEMPLATES:
            raise WorkflowError(400, "请选择一个准备事项。")
        try:
            appointment = date.fromisoformat(day)
            if appointment.isoformat() != day or appointment < local_day():
                raise ValueError
        except ValueError:
            raise WorkflowError(400, "请选择今天或之后的复诊日期。") from None
        dates = _markers(fields["instruction"], "date")
        if any(item["value"] != (day if len(item["value"]) == 10 else day[5:]) for item in dates):
            raise WorkflowError(400, "计划日期与原文中的复诊日期不同，请先核对。")
        if authority:
            labels = {"time": "报到时间", "place": "到诊地点"}
            for key in ("time", "place"):
                expected = _markers(f"{labels[key]}：{authority['slot'][key]}", key)
                written = _markers(fields["instruction"], key)
                if written and (not expected or any(item["value"] != expected[0]["value"] for item in written)):
                    raise WorkflowError(400, "准备说明和院内预约的时间或地点不同，请核对后再签发。")
        db.execute(
            "INSERT INTO plans VALUES (?, ?, ?, ?, ?, ?, ?)",
            (visit, revision, fields["instruction"], fields["provenance"], kind, day, utc_now()),
        )

    @staticmethod
    def _publish_fingerprint(
        role: str, fields: dict[str, str], authority: VisitAuthority | None, nurse: str,
    ) -> str:
        material = [fields, authority, nurse] if role == "doctor" else [fields, authority] if authority else fields
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _publication(db: sqlite3.Connection, actor: str, request_id: str) -> sqlite3.Row | None:
        return db.execute(
            "SELECT id,label,publish_hash FROM visits WHERE issued_by=? AND publish_key=?",
            (actor, request_id),
        ).fetchone()

    def hospital_publish_receipt(
        self, token: str, request_id: str, namespace: str, subject: str, expected: str,
        fields: dict[str, str], *, nurse: str, reference: str = "",
    ) -> dict[str, str | None] | None:
        with self.tx() as db:
            actor = self._actor(db, token, PUBLISHERS)
            existing = self._publication(db, actor["id"], request_id)
            if existing is None:
                return None
            visit = existing["id"]
            self._visit(db, actor, visit)
            source = self._bound_source(db, visit, 1)
            conflict = "此次签发请求已用于另一份计划。"
            if not source or (namespace, subject, expected) != (
                source["namespace"], source["subject"], source["fingerprint"],
            ) or (source["reference"] if source.get("pinned") else "") != reference:
                raise WorkflowError(409, conflict)
            self._hospital_label(db, actor["id"], namespace, subject)
            plan = hospital_plan_fields({**fields, "label": existing["label"]}, source)
            if existing["publish_hash"] != self._publish_fingerprint(actor["role"], plan, source, nurse):
                raise WorkflowError(409, conflict)
            return {"id": visit, "access_code": None}

    def publish(
        self, token: str, fields: dict[str, str], request_id: str, authority: VisitAuthority | None = None,
        *, nurse: str = "",
    ) -> dict[str, str | None]:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, PUBLISHERS)
            if authority:
                fields = {**fields, "label": self._hospital_label(
                    db, actor["id"], authority["namespace"], authority["subject"],
                )}
            if actor["role"] == "doctor":
                self._require_nurse(db, nurse, authority)
            elif nurse:
                raise WorkflowError(403, "请使用医生账号分派到护士工作台。")
            fingerprint = self._publish_fingerprint(actor["role"], fields, authority, nurse)
            existing = self._publication(db, actor["id"], request_id)
            if existing is not None:
                if authority:
                    self._visit(db, actor, existing["id"])
                if existing["publish_hash"] != fingerprint:
                    raise WorkflowError(409, "此次签发请求已用于另一份计划。")
                return {"id": existing["id"], "access_code": None}
            if authority:
                self._verify_new_hospital_plan(db, authority)
            patient, credential = self._add_account(db, fields["label"], "patient")
            visit = uuid4().hex
            db.execute(
                "INSERT INTO visits VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)",
                (visit, fields["label"], actor["id"], actor["id"], patient, fields["contact"],
                 utc_now(), request_id, fingerprint),
            )
            self._append_plan(db, visit, 1, fields, authority=authority)
            self._write_source(db, visit, 1, authority)
            if actor["role"] == "doctor":
                db.execute("INSERT INTO visit_staffing (visit_id,nurse_id) VALUES (?,?)", (visit, nurse))
                self._audit(db, actor["id"], visit, "doctor_signed")
                return {"id": visit, "access_code": None}
            self._audit(db, actor["id"], visit, "published")
            return {"id": visit, "access_code": credential}

    def replace(
        self, token: str, visit: str, revision: int, was_withdrawn: bool, fields: dict[str, str],
        authority: VisitAuthority | None = None, *, recovery_basis: str = "", rebooking: RebookingSignature | None = None,
    ) -> dict | None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, PUBLISHERS)
            row = self._visit(db, actor, visit)
            if row["revision"] != revision or bool(row["withdrawn"]) != was_withdrawn:
                raise WorkflowError(409, "计划已更新。请重新打开。")
            recovery = self._recovery_review(db, visit) if row["withdrawn"] else None
            if recovery and (recovery["decision"] != "resume" or recovery["basis"] != recovery_basis):
                raise WorkflowError(409, "请在医院终端核对恢复记录和当前接手人后，再签发原随访。")
            before = self._bound_source(db, visit, revision)
            if authority:
                if not before or (before["namespace"], before["subject"]) != (authority["namespace"], authority["subject"]):
                    raise WorkflowError(409, "只能更新同一位患者原来的院内预约。")
                self._hospital_label(db, actor["id"], authority["namespace"], authority["subject"])
                self._verify_new_hospital_plan(db, authority, own_visit=visit)
                if row["nurse_id"]:
                    self._require_nurse(db, row["nurse_id"], authority)
            FollowupCadence.advance_slots(db, utc_now(), elapsed_visit=visit)
            self._append_plan(db, visit, revision + 1, fields, authority=authority)
            self._write_source(db, visit, revision + 1, authority)
            signed_request = None
            if rebooking:
                if before and not authority:
                    raise WorkflowError(409, "这份改约需要在院内核对后签发。")
                slot = authority["slot"] if authority else manual_slot(fields["appointment"], fields["instruction"])
                signed_request = attach_signature(self, db, actor, row, rebooking, slot)
            self._carry_open_question(db, row)
            db.execute(
                "UPDATE visits SET revision = ?, contact = ?, withdrawn = 0 WHERE id = ?",
                (revision + 1, fields["contact"], visit),
            )
            self._audit(db, actor["id"], visit, "updated_plan")
            return signed_request

    def withdraw(self, token: str, visit: str, revision: int) -> None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, PUBLISHERS)
            row = self._visit(db, actor, visit)
            if row["revision"] != revision:
                raise WorkflowError(409, "计划已更新。请重新打开。")
            if not row["withdrawn"]:
                FollowupCadence.advance_slots(db, utc_now(), elapsed_visit=visit)
                db.execute("UPDATE visits SET withdrawn = 1 WHERE id = ?", (visit,))
                db.execute("DELETE FROM followup_push_devices WHERE visit_id=?", (visit,))
                self._audit(db, actor["id"], visit, "withdrew_plan")

    def reissue(self, token: str, visit: str) -> str:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "coordinator")
            row = self._visit(db, actor, visit)
            credential = secrets.token_urlsafe(32)
            updated = db.execute(
                "UPDATE accounts SET credential_hash = ? WHERE id = ? AND revoked_at IS NULL",
                (token_hash(credential), row["patient_id"]),
            )
            if not updated.rowcount:
                raise WorkflowError(409, "患者账号已由管理员停用。请联系管理员。")
            db.execute("DELETE FROM account_sessions WHERE account_id = ?", (row["patient_id"],))
            db.execute("DELETE FROM patient_passkeys WHERE account_id = ?", (row["patient_id"],))
            db.execute("DELETE FROM followup_push_devices WHERE visit_id=?", (visit,))
            self._audit(db, actor["id"], visit, "reissued_patient_access")
            return credential

    def advance(
        self, token: str, visit: str, revision: int, version: int, request_id: str,
        action: str, detail: str, reply_id: str = "", *, requires_active_plan: bool = False,
        assignment: str | None = None,
    ) -> None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, CLINICAL_STAFF if action == "answer" else "patient")
            row = self._visit(db, actor, visit)
            if reply_id and action != "ask":
                raise WorkflowError(400, "只有留言可以关联医生回复。")
            if row["nurse_id"] and action == "withdraw":
                if row["revision"] != revision:
                    raise WorkflowError(409, "医护已更新这份计划，请重新打开。")
            elif action not in {"ask", "answer"}:
                self._plan_open(row, revision)
            replay = db.execute(
                """SELECT a.revision,a.sequence,a.actor_id,a.action,a.detail,coalesce(q.reply_id,'')
                   FROM actions a LEFT JOIN followup_question_replies q ON q.visit_id=a.visit_id
                     AND q.revision=a.revision AND q.question_sequence=a.sequence
                   WHERE a.visit_id=? AND a.request_id=?""",
                (visit, request_id),
            ).fetchone()
            if replay is not None:
                if tuple(replay) != (revision, version + 1, actor["id"], action, detail, reply_id):
                    raise WorkflowError(409, "请求已用于另一个操作。")
                return
            if action == "ask":
                self._plan_open(row, revision)
                if reply_id and not db.execute(
                    SIGNED_REPLIES + " AND a.id=:reply", {"visit": visit, "reply": reply_id},
                ).fetchone():
                    raise WorkflowError(404, "找不到这条医生回复。")
            if action == "answer":
                self._require_recovered_plan(db, row)
                self._answer_scope(row, actor, revision)
                self._question_assignment(db, row, actor, assignment)
                if requires_active_plan:
                    self._plan_open(row, revision)
                    bound = self._bound_source(db, visit, revision)
                    if bound and not self._bound_granted(db, row, bound):
                        raise WorkflowError(409, "原拟稿的院内依据暂时无法核对。请重新核对后再发。")
            if action == "ask" and not self._can_route_to_nurse(db, row):
                raise FollowupUnavailable()
            template = TEMPLATES[row["kind"]]
            events = self._events(db, row)
            if version != len(events):
                raise WorkflowError(409, "事项已更新，请重新打开。")
            status = project(template, events, local_day())["status"]
            check_care_action(template, "open" if action == "ask" and status == "done" else status,
                              action, detail, self._next_days(row))
            if version >= LIMIT:
                raise WorkflowError(409, "事项历史已满，请联系随访协调员。")
            db.execute(
                "INSERT INTO actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (visit, revision, version + 1, request_id, actor["id"], actor["role"], action, detail, utc_now()),
            )
            if reply_id:
                db.execute("INSERT INTO followup_question_replies VALUES (?,?,?,?)",
                           (visit, revision, version + 1, reply_id))

    def _answer_scope(self, row: sqlite3.Row, actor: sqlite3.Row, revision: int) -> None:
        if row["nurse_id"]:
            if row["revision"] != revision:
                raise WorkflowError(409, "医护已更新这份计划，请重新打开。")
        else:
            self._plan_open(row, revision)
        if actor["role"] in {"doctor", "nurse"}:
            expected = "doctor" if row["escalated"] else "nurse"
            if actor["role"] != expected:
                raise WorkflowError(409, "此问题由当前接单角色回复。")

    def _question_assignment(
        self, db: sqlite3.Connection, row: sqlite3.Row, actor: sqlite3.Row, expected: str | None,
    ) -> str:
        if actor["role"] not in {"nurse", "doctor"}:
            return "0:"
        current = self._staff_assignment(db, row, actor)
        if expected is not None and expected != current:
            raise QuestionAssignmentChanged()
        return current

    def _staff_assignment(self, db: sqlite3.Connection, row: sqlite3.Row, actor: sqlite3.Row) -> str:
        bound = self._bound_source(db, row["id"], row["revision"])
        return self._reply_draft_scope(db, actor, row["id"], bound)

    def _require_nurse_checkin_assignment(
        self, db: sqlite3.Connection, row: sqlite3.Row, actor: sqlite3.Row, expected: str | None,
    ) -> None:
        if expected is not None and actor["role"] == "nurse" and expected != self._staff_assignment(db, row, actor):
            raise CheckinAssignmentChanged()

    def answer_draft_question(
        self, token: str, visit: str, revision: int, version: int, assignment: str,
    ) -> tuple[str, bool, str]:
        with self.tx() as db:
            actor = self._actor(db, token, CLINICAL_STAFF)
            row = self._visit(db, actor, visit)
            self._answer_scope(row, actor, revision)
            current_assignment = self._question_assignment(db, row, actor, assignment)
            events = self._events(db, row)
            question = next((item for item in reversed(events) if item["action"] == "ask"), None)
            if not question or version != len(events) or shared_progress(events)[0] != "waiting":
                raise WorkflowError(409, "问单已更新，请重新读取。")
            stopped = bool(row["withdrawn"] or row["appointment"] < local_day().isoformat())
            bound = self._bound_source(db, visit, revision)
            plan_available = not stopped and (not bound or self._bound_granted(db, row, bound))
            return question["detail"], plan_available, current_assignment

    def open_question_answer(
        self, token: str, visit: str, revision: int, version: int, *, namespace: str = "", receipt_scope: str = "",
        proof: str = "",
    ) -> None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "patient")
            row = self._visit(db, actor, visit)
            self._require_patient_receipt_scope(db, actor["id"], visit, receipt_scope)
            if not row["nurse_id"] or (not proof and row["revision"] != revision):
                raise WorkflowError(404, "找不到当前安排的这条留言回复。")
            at = utc_now()
            archive_cycle = None
            if proof:
                self._plan_open(row, row["revision"])
                scope = self._question_history_scope(db, row, namespace)
                if scope is None:
                    raise WorkflowError(409, "当前患者入口无法核对这条留言回复。")
                archive_cycle, subject = scope
                expected = projection_proof(db, token, visit, revision, archive_cycle, answer=version)
                if not secrets.compare_digest(proof.encode(), expected.encode()):
                    raise WorkflowError(409, "请从当前患者入口重新查看这条留言回复。")
                self._require_history_source(db, row, revision, namespace, subject)
                if revision < row["revision"]:
                    saved = db.execute(
                        """SELECT 1 FROM followup_question_history_opens
                           WHERE visit_id=? AND patient_id=? AND invitation_id=? AND revision=? AND answer_sequence=?""",
                        (visit, actor["id"], archive_cycle, revision, version),
                    ).fetchone()
                    if saved:
                        return
                    self._require_history_receipt_window(db, row, revision, at)
            answer = db.execute(
                """SELECT actor FROM actions WHERE visit_id=? AND revision=? AND sequence=? AND action='answer'""",
                (visit, revision, version),
            ).fetchone()
            if not answer or (proof and answer["actor"] not in {"doctor", "nurse"}):
                raise WorkflowError(404, "找不到这条留言回复。")
            inserted = db.execute(
                "INSERT INTO followup_question_reply_opens VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                (visit, revision, version, actor["id"], at),
            ).rowcount
            if inserted:
                self._audit(db, actor["id"], visit, "opened_followup_question_answer")
            if archive_cycle:
                db.execute(
                    """INSERT INTO followup_question_history_opens
                       (visit_id,patient_id,invitation_id,revision,answer_sequence,opened_at)
                       VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                    (visit, actor["id"], archive_cycle, revision, version, at),
                )

    def patient_question_receipt(self, token: str, visit: str, request_id: str) -> dict:
        with self.tx() as db:
            actor = self._actor(db, token, "patient")
            self._visit(db, actor, visit)
            saved = db.execute(
                """SELECT occurred_at AS at FROM actions
                   WHERE visit_id=? AND request_id=? AND actor_id=? AND action='ask'""",
                (visit, request_id, actor["id"]),
            ).fetchone()
            return {"saved": True, **dict(saved)} if saved else {"saved": False}

    def answer_receipt(self, token: str, visit: str, request_id: str, *, assignment: str | None = None) -> dict:
        with self.tx() as db:
            actor = self._actor(db, token, CLINICAL_STAFF)
            case = self._visit(db, actor, visit)
            saved = db.execute(
                """SELECT revision,sequence,occurred_at AS at FROM actions
                   WHERE visit_id=? AND request_id=? AND actor_id=? AND action='answer'""",
                (visit, request_id, actor["id"]),
            ).fetchone()
            if saved:
                return {"saved": True, **dict(saved)}
            if assignment is not None and assignment != self._question_assignment(db, case, actor, None):
                return {"saved": False, "assignment_changed": True}
            return {"saved": False}

    def release_invitation(
        self, token: str, visit: str, revision: int, request_id: str, *, first_only: bool = False, can_issue: bool = True,
    ) -> str | None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "nurse")
            row = self._visit(db, actor, visit)
            self._plan_open(row, revision)
            previous = db.execute("SELECT revision,actor_id FROM invitation_requests WHERE visit_id=? AND request_id=?",
                                  (visit, request_id)).fetchone()
            if not can_issue and not previous:
                raise WorkflowError(409, "请先由医生确认当前安排，再生成患者入口。")
            self._require_referral_doctor(db, row)
            if previous:
                if tuple(previous) != (revision, actor["id"]):
                    raise WorkflowError(409, "该请求已用于其他版本。")
                return None
            if first_only and row["invitation_at"]:
                raise WorkflowError(409, "患者入口已经生成。请等预约核对后再更换链接。")
            credential = secrets.token_urlsafe(32)
            if not db.execute("UPDATE accounts SET credential_hash=? WHERE id=? AND revoked_at IS NULL",
                              (token_hash(credential), row["patient_id"])).rowcount:
                raise WorkflowError(409, "患者入口已停用，请联系医院终端。")
            db.execute("DELETE FROM account_sessions WHERE account_id=?", (row["patient_id"],))
            db.execute("DELETE FROM patient_passkeys WHERE account_id=?", (row["patient_id"],))
            db.execute("DELETE FROM followup_push_devices WHERE visit_id=?", (visit,))
            at = utc_now()
            FollowupCadence.advance_slots(db, at, elapsed_visit=visit)
            db.execute("UPDATE visit_staffing SET invitation_at=?, patient_opened_at=NULL WHERE visit_id=?", (at, visit))
            db.execute("INSERT INTO invitation_requests VALUES (?,?,?,?)", (visit, request_id, revision, actor["id"]))
            self._audit(db, actor["id"], visit,
                        "nurse_generated_first_invitation" if first_only else "nurse_generated_invitation")
            return credential

    def escalate(
        self, token: str, visit: str, revision: int, version: int, *, assignment: str | None = None,
    ) -> None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "nurse")
            row = self._visit(db, actor, visit)
            self._require_recovered_plan(db, row)
            if row["revision"] != revision:
                raise WorkflowError(409, "医护已更新这份计划，请重新打开。")
            self._question_assignment(db, row, actor, assignment)
            events = self._events(db, row)
            if version != len(events):
                raise WorkflowError(409, "患者留言已更新，请刷新后再转交。")
            if shared_progress(events)[0] != "waiting":
                raise WorkflowError(409, "当前没有待处理的留言。")
            self._require_referral_doctor(db, row)
            question = next(event for event in reversed(events) if event["action"] == "ask")
            if db.execute("INSERT OR IGNORE INTO escalations VALUES (?,?,?,?,?)",
                          (visit, revision, question["version"], actor["id"], utc_now())).rowcount:
                self._audit(db, actor["id"], visit, "escalated_to_doctor")

    @staticmethod
    def _terminal_visits(
        db: sqlite3.Connection, now: datetime, *, search: DeskSearch | None = None, revoking: str = "",
    ) -> list[dict]:
        match = "v.id GLOB :desk_prefix AND " if search else ""
        pending_revocation_cutoffs = ""
        if revoking:
            match += "(v.doctor_id=:owner OR v.nurse_id=:owner) AND "
            pending_revocation_cutoffs = """
                      OR EXISTS (SELECT 1 FROM followup_cadence_pending_slots s
                                 WHERE s.visit_id=v.id AND s.cutoff_at<=:at)
            """
        return [dict(row) for row in db.execute(
            f"""SELECT v.id,p.appointment,v.invitation_at,v.patient_opened_at,v.withdrawn,
                          bkp.evidence_through AS recovery_at,
                          (v.withdrawn OR p.appointment<:today) AS stopped,
                          d.label AS doctor,n.label AS nurse,
                          v.doctor_id,v.nurse_id,v.doctor_basis,v.nurse_basis,
                          (SELECT count(*) FROM followup_checkin_work f
                            WHERE f.visit_id=v.id AND f.needs_review) AS unread_checkins,
                          (SELECT count(*) FROM followup_checkin_current f
                            WHERE f.visit_id=v.id AND f.doctor_pending) AS referred_checkins,
                          (SELECT CASE WHEN EXISTS (
                              SELECT 1 FROM followup_checkin_reply_opens o
                              WHERE o.checkin_id=f.id AND o.amendment_id IS f.amendment_id
                            ) THEN 'opened' ELSE 'awaiting' END
                            FROM followup_checkin_current f
                            LEFT JOIN followup_amendment_actions a ON a.amendment_id=f.amendment_id AND a.kind='reply'
                            WHERE f.visit_id=v.id AND bkp.visit_id IS NULL
                              AND (a.at IS NOT NULL OR (f.amendment_id IS NULL AND f.original_replied_at IS NOT NULL))
                            ORDER BY coalesce(a.at,f.original_replied_at) DESC, f.id DESC LIMIT 1
                          ) AS report_reply_state,
                          (SELECT count(*) FROM followup_cadence_tasks w
                            WHERE w.visit_id=v.id AND w.kind='contact' AND w.closed_at IS NULL) AS contact_due,
                          (SELECT w.next_callback FROM followup_cadence_contact_state w
                            WHERE w.visit_id=v.id AND w.closed_at IS NULL) AS callback_at,
                          EXISTS (SELECT 1 FROM followup_cadence_contact_state w WHERE w.visit_id=v.id
                            AND w.closed_at IS NULL AND w.next_callback IS NULL
                            AND w.last_attempt_outcome='reached') AS callback_needs_booking,
                          EXISTS (SELECT 1 FROM followup_cadence_contact_state w WHERE w.visit_id=v.id
                            AND w.closed_at IS NULL AND w.next_callback IS NULL
                            AND w.last_attempt_outcome='no_answer') AS callback_not_reached,
                          (SELECT count(*) FROM followup_cadence_tasks w
                            WHERE w.visit_id=v.id AND w.kind='trend' AND w.closed_at IS NULL) AS trend_due,
                          n.revoked_at IS NULL AND (b.visit_id IS NULL OR sn.account_id IS NOT NULL) AS nurse_available,
                          d.revoked_at IS NULL AND (b.visit_id IS NULL OR sd.account_id IS NOT NULL) AS doctor_available,
                          CASE WHEN b.visit_id IS NOT NULL THEN (
                            SELECT json_group_array(r.account_id) FROM staff_roles r JOIN accounts a ON a.id=r.account_id
                            WHERE r.kind IN ('doctor','nurse') AND a.revoked_at IS NULL AND EXISTS (
                                SELECT 1 FROM hospital_followup_scope s
                                WHERE s.account_id=a.id AND s.namespace=b.namespace AND s.subject=b.subject
                            )) END AS eligible_owner_ids,
                          (SELECT a.action FROM actions a WHERE a.visit_id=v.id AND a.revision=v.revision
                            AND a.action IN ('ask','answer','withdraw') ORDER BY a.sequence DESC LIMIT 1) AS last_action,
                          (SELECT max(a.occurred_at) FROM actions a WHERE a.visit_id=v.id AND a.revision=v.revision
                            AND a.action='ask') AS last_question_at,
                          (SELECT r.phase FROM followup_rebookings r WHERE r.visit_id=v.id
                            AND r.phase IN ('nurse','doctor')) AS rebooking_phase,
                          CASE WHEN NOT v.withdrawn THEN (SELECT CASE WHEN e.operation='submit' THEN o.specialty END FROM previsit_rounds o
                            JOIN orthopedic_round_events e ON e.round_id=o.id WHERE o.visit_id=v.id
                            ORDER BY o.sequence DESC,e.version DESC LIMIT 1) END AS ortho_pending,
                          EXISTS (SELECT 1 FROM escalations e WHERE e.visit_id=v.id AND e.revision=v.revision
                            AND e.question_sequence=(SELECT max(a.sequence) FROM actions a WHERE a.visit_id=v.id
                                  AND a.revision=v.revision AND a.action IN ('ask','answer','withdraw'))) AS escalated
                   FROM followup_staffing_current v JOIN plans p ON v.id=p.visit_id AND v.revision=p.revision
                   JOIN accounts d ON d.id=v.doctor_id JOIN accounts n ON n.id=v.nurse_id
                   LEFT JOIN hospital_plan_sources b ON b.visit_id=v.id AND b.revision=v.revision
                   LEFT JOIN hospital_followup_scope sn ON sn.account_id=n.id AND sn.namespace=b.namespace AND sn.subject=b.subject
                   LEFT JOIN hospital_followup_scope sd ON sd.account_id=d.id AND sd.namespace=b.namespace AND sd.subject=b.subject
                   LEFT JOIN followup_backup_current bkp ON bkp.visit_id=v.id AND bkp.revision=v.revision AND v.withdrawn
                   WHERE {match}((NOT v.withdrawn AND p.appointment>=:today) OR last_action='ask'
                      OR unread_checkins>0 OR referred_checkins>0 OR contact_due>0 OR trend_due>0 OR bkp.visit_id IS NOT NULL
                      OR rebooking_phase IS NOT NULL OR ortho_pending IS NOT NULL
                      OR EXISTS (SELECT 1 FROM followup_appointment_notice_pending n WHERE n.visit_id=v.id)
                      {pending_revocation_cutoffs})
                   ORDER BY (nurse_available AND doctor_available), escalated DESC, p.appointment, v.created_at, v.id""",
            {"today": clinic_date(now).isoformat(), "at": stamp(now),
             "desk_prefix": search.prefix if search else "", "owner": revoking},
        )]

    def terminal_status(
        self, token: str, namespace: str = "", *, search: DeskSearch | None = None, compact_roster: bool = False,
    ) -> dict:
        with self.tx() as db:
            actor = self._actor(db, token, "terminal")
            at = utc_now()
            now = datetime.fromisoformat(at)
            people = [dict(row) for row in db.execute(
                """SELECT a.id,a.label,r.kind AS role,a.revoked_at IS NOT NULL AS revoked,coalesce(v.version,0) AS scope_version,
                          (SELECT count(*) FROM hospital_followup_scope s WHERE s.account_id=a.id) AS scope_count
                   FROM accounts a JOIN staff_roles r ON r.account_id=a.id
                   LEFT JOIN hospital_scope_versions v ON v.account_id=a.id
                   WHERE r.kind IN ('doctor','nurse') ORDER BY a.label,a.id"""
            )]
            shared_owner_ids = sorted(person["id"] for person in people if not person["revoked"])
            events = self._terminal_visits(db, now, search=search)
            threshold = now - timedelta(hours=24)
            for row in events:
                if row["ortho_pending"]:
                    row["previsit_specialty"] = PROFILES[row["ortho_pending"]].label
                    row["ortho_pending"] = True
                row["owner_unavailable"] = not (row["nurse_available"] and row["doctor_available"])
                eligible = row["eligible_owner_ids"]
                if eligible is not None:
                    row["eligible_owner_ids"] = sorted(json.loads(eligible))
                elif not compact_roster:
                    row["eligible_owner_ids"] = shared_owner_ids.copy()
                if row.pop("recovery_at") and (review := self._recovery_review(db, row["id"])):
                    row["recovery"] = {key: review[key] for key in ("captured_at", "basis", "decision", "ready", "archive")}
                question_at = row["last_question_at"]
                row["overdue"] = bool(question_at and row["last_action"] == "ask" and datetime.fromisoformat(question_at) < threshold)
                callback = row["callback_at"]
                row["callback_planned"] = int(bool(callback and callback > at)) if row["contact_due"] else None
            tick = db.execute("SELECT last_tick_at FROM followup_cadence_runtime WHERE id=1").fetchone()
            _add_checkin_work_versions(db, events, actor)
            self._add_callback_handoffs(db, events)
            attach_pending_notices(db, events)
            _group_staff_queue(events, "terminal")
            last_tick = tick["last_tick_at"] if tick else None
            stalled = last_tick is None or now - datetime.fromisoformat(last_tick) > timedelta(seconds=90)
            status = {"terminal_account": actor["id"], "as_of": at, "staff": people, "visits": events,
                      "scope_basis": self._roster_basis(db, namespace),
                      "cadence_health": {"last_tick": last_tick, "stalled": stalled}}
            if compact_roster:
                status["shared_owner_ids"] = shared_owner_ids
            return status

    def _revocation_impact(self, db: sqlite3.Connection, account: str) -> dict:
        person = db.execute(
            """SELECT r.kind FROM staff_roles r JOIN accounts a ON a.id=r.account_id
               WHERE r.account_id=? AND r.kind IN ('doctor','nurse') AND a.revoked_at IS NULL""", (account,),
        ).fetchone()
        if not person:
            raise WorkflowError(404, "找不到在用的医护账号，请更新名册。")
        role = person["kind"]
        others = {row[0] for row in db.execute(
            """SELECT r.account_id FROM staff_roles r JOIN accounts a ON a.id=r.account_id
               WHERE r.kind=? AND r.account_id<>? AND a.revoked_at IS NULL""", (role, account),
        )}
        now = datetime.fromisoformat(utc_now())
        cases = []
        for item in self._terminal_visits(db, now, revoking=account):
            eligible = item["eligible_owner_ids"]
            missing = not others if eligible is None else others.isdisjoint(json.loads(eligible))
            cases.append((item["id"], item[role + "_basis"], missing))
        cases.sort()
        basis = hashlib.sha256(json.dumps([account, cases]).encode()).hexdigest()
        return {"assigned": len(cases), "uncovered": sum(missing for _, _, missing in cases), "basis": basis}

    def terminal_revocation_impact(self, token: str, account: str) -> dict:
        with self.tx() as db:
            self._actor(db, token, "terminal")
            return self._revocation_impact(db, account)

    def terminal_revoke(self, token: str, account: str, *, basis: str | None = None) -> None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "terminal")
            if basis is not None:
                if self._revocation_impact(db, account)["basis"] != basis:
                    raise WorkflowError(409, "随访负责人或接手条件已变化，账号未停用。请重新核对。")
            elif not db.execute("SELECT 1 FROM staff_roles WHERE account_id=? AND kind IN ('doctor','nurse')",
                                (account,)).fetchone():
                raise WorkflowError(404, "找不到可管理的医护账号。")
            if db.execute("UPDATE accounts SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                          (utc_now(), account)).rowcount:
                db.execute("DELETE FROM account_sessions WHERE account_id=?", (account,))
                self._audit(db, actor["id"], None, "staff_revoked:" + account)

    def terminal_reassign(
        self, token: str, visit: str, role: Literal["nurse", "doctor"], recipient: str,
        basis: str, request_id: str,
    ) -> None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "terminal")
            row = db.execute("SELECT * FROM followup_staffing_current WHERE id=?", (visit,)).fetchone()
            if not row:
                raise WorkflowError(404, "找不到可交接的随访计划。")
            if not basis or not request_id:
                raise WorkflowError(409, "交接表单需要更新，请重新打开工作台。")
            prior = db.execute(
                "SELECT visit_id,role,actor_id,new_owner,basis FROM followup_staff_transfers WHERE request_id=?", (request_id,),
            ).fetchone()
            if prior:
                if tuple(prior) == (visit, role, actor["id"], recipient, basis):
                    return
                raise WorkflowError(409, "本次交接请求已使用，请重新核对。")
            if basis != row[role + "_basis"]:
                raise WorkflowError(409, "交接依据有更新，请核对当前责任人后再交接。")
            bound = self._bound_source(db, visit, row["revision"])
            if role == "nurse":
                self._require_nurse(db, recipient, bound)
            else:
                if not db.execute(
                    "SELECT 1 FROM staff_roles r JOIN accounts a ON a.id=r.account_id "
                    "WHERE r.account_id=? AND r.kind='doctor' AND a.revoked_at IS NULL", (recipient,),
                ).fetchone():
                    raise WorkflowError(400, "请选择仍在使用的医生账号。")
                if bound:
                    self._hospital_label(db, recipient, bound["namespace"], bound["subject"])
            previous = row[role + "_id"]
            if previous != recipient:
                change = ("UPDATE visit_staffing SET nurse_id=? WHERE visit_id=?" if role == "nurse"
                          else "UPDATE visits SET coordinator_id=? WHERE id=?")
                db.execute(change, (recipient, visit))
                self._audit(db, actor["id"], visit, "reassigned_" + role + ":" + recipient)
            transfer = db.execute(
                """INSERT INTO followup_staff_transfers (request_id,visit_id,role,actor_id,previous_owner,new_owner,basis)
                   VALUES (?,?,?,?,?,?,?) RETURNING sequence""",
                (request_id, visit, role, actor["id"], previous, recipient, basis),
            ).fetchone()["sequence"]
            if previous == recipient:
                return
            at = utc_now()
            db.execute(
                """INSERT INTO followup_handoff_signatures
                   (transfer_sequence,assigned_at,actor_label,previous_owner_label,new_owner_label)
                   SELECT ?,?,?,p.label,n.label FROM accounts p JOIN accounts n ON n.id=? WHERE p.id=?""",
                (transfer, at, actor["label"], recipient, previous),
            )
            if role == "nurse":
                # Include callbacks whose cutoff elapsed before the worker could open them.
                FollowupCadence.advance_slots(db, at, elapsed_visit=visit)
                db.execute(
                    """INSERT INTO followup_callback_handoffs
                       SELECT ?,id,? FROM followup_cadence_tasks
                       WHERE visit_id=? AND kind='contact' AND closed_at IS NULL""",
                    (transfer, at, visit),
                )

    @staticmethod
    def _add_callback_handoffs(db: sqlite3.Connection, visits: list[dict]) -> None:
        visible = {item["id"]: item for item in visits if not item.get("recovery") and not item.get("recovery_history")}
        if not visible:
            return
        rows = db.execute(
            """SELECT v.value AS visit, h.assigned_at,t.closed_at,w.attempt_id,w.booking_id,
                      coalesce(a.at,b.at) AS started_at
               FROM json_each(?) v
               JOIN followup_callback_handoffs h ON h.transfer_sequence=(
                   SELECT s.sequence FROM followup_staff_transfers s
                   WHERE s.visit_id=v.value AND s.role='nurse' AND s.previous_owner<>s.new_owner
                   ORDER BY s.sequence DESC LIMIT 1
               )
               JOIN followup_cadence_tasks t ON t.id=h.task_id
               LEFT JOIN followup_callback_handoff_work w ON w.transfer_sequence=h.transfer_sequence
               LEFT JOIN followup_cadence_actions a ON a.id=w.attempt_id
               LEFT JOIN followup_cadence_callbacks b ON b.id=w.booking_id
               WHERE t.closed_at IS NULL OR NOT EXISTS (
                   SELECT 1 FROM followup_cadence_tasks newer
                   WHERE newer.visit_id=v.value AND newer.kind='contact' AND newer.closed_at IS NULL
               )""",
            (json.dumps(list(visible)),),
        )
        for row in rows:
            handoff = {"assigned_at": row["assigned_at"], "state": "pending"}
            if row["started_at"]:
                handoff.update(state="started", started_at=row["started_at"],
                               first_action="attempt" if row["attempt_id"] else "booking")
            elif row["closed_at"]:
                handoff["state"] = "closed_without_work"
            visible[row["visit"]]["callback_handoff"] = handoff

    @staticmethod
    def _record_callback_handoff_work(
        db: sqlite3.Connection, visit: str, actor: str, task: str, *, attempt: str | None = None, booking: str | None = None,
    ) -> None:
        db.execute(
            """INSERT INTO followup_callback_handoff_work(transfer_sequence,attempt_id,booking_id)
               SELECT h.transfer_sequence,?,?
               FROM followup_callback_handoffs h
               JOIN followup_staff_transfers s ON s.sequence=h.transfer_sequence
               WHERE h.task_id=? AND s.new_owner=? AND h.transfer_sequence=(
                   SELECT latest.sequence FROM followup_staff_transfers latest
                   WHERE latest.visit_id=? AND latest.role='nurse' AND latest.previous_owner<>latest.new_owner
                   ORDER BY latest.sequence DESC LIMIT 1
               )
               ON CONFLICT(transfer_sequence) DO NOTHING""",
            (attempt, booking, task, actor, visit),
        )

    @staticmethod
    def _checkin_memory(db: sqlite3.Connection, actor: str, visit: str, checkin: str) -> dict | None:
        target = db.execute(
            """SELECT f.id FROM followup_checkins f WHERE f.visit_id=:visit AND f.by_patient=:actor
               AND (f.id=:id OR (:id='' AND NOT EXISTS (
                   SELECT 1 FROM followup_checkin_reply_context x WHERE x.checkin_id=f.id)))
               ORDER BY f.at DESC,f.rowid DESC LIMIT 1""",
            {"visit": visit, "actor": actor, "id": checkin},
        ).fetchone()
        if target is None:
            if checkin:
                raise WorkflowError(404, "找不到可查看的近况记录。")
            return None
        current = db.execute(
            """SELECT f.id,f.body,f.trend,f.at,f.amendment_id AS amendment,f.amended_at,f.reviewed_at,f.routine,
                      CASE WHEN f.amendment_id IS NULL THEN f.original_referred_at ELSE q.at END AS referred_at,
                      CASE WHEN f.amendment_id IS NULL THEN f.original_replied_at ELSE r.at END AS replied_at,
                      EXISTS (SELECT 1 FROM followup_checkin_reply_context x WHERE x.checkin_id=f.id) AS reply_followup
               FROM followup_checkin_work f
               LEFT JOIN followup_amendment_actions q ON q.amendment_id=f.amendment_id AND q.kind='refer'
               LEFT JOIN followup_amendment_actions r ON r.amendment_id=f.amendment_id AND r.kind='reply'
               WHERE f.id=?""",
            (target["id"],),
        ).fetchone()
        status = next((key for key in ("replied", "referred", "reviewed") if current[key + "_at"]), "recorded")
        facts = {key: current[key] for key in ("id", "body", "trend", "at", "amendment", "amended_at")}
        if current["reply_followup"]:
            facts["reply_followup"] = True
        if current["routine"]:
            facts["routine"] = True
        status_at = (current["amended_at"] or current["at"]) if status == "recorded" else current[status + "_at"]
        return {**facts, "status": status, "status_at": status_at}

    @staticmethod
    def _checkin_memories_for_day(db: sqlite3.Connection, actor: str, visit: str, day: date) -> list[dict]:
        midnight = datetime.min.time()
        first = stamp(datetime.combine(day, midnight, SHANGHAI))
        next_day = stamp(datetime.combine(day + timedelta(days=1), midnight, SHANGHAI))
        choices = [dict(row) for row in db.execute(
            """SELECT f.id,f.at FROM followup_checkins f WHERE f.visit_id=? AND f.by_patient=? AND f.at>=? AND f.at<?
               AND NOT EXISTS (SELECT 1 FROM followup_checkin_reply_context x WHERE x.checkin_id=f.id)
               ORDER BY f.at DESC,f.rowid DESC""", (visit, actor, first, next_day),
        )]
        if len(choices) == 1:
            memory = PilotStore._checkin_memory(db, actor, visit, choices[0]["id"])
            return [memory] if memory else []
        return choices

    def checkin_memories(
        self, token: str, visit: str, revision: int, checkins: tuple[str | date, ...],
    ) -> dict[str | date, dict | list[dict] | None]:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "patient")
            self._plan_open(self._visit(db, actor, visit), revision)
            result = {
                checkin: self._checkin_memory(db, actor["id"], visit, checkin) if isinstance(checkin, str)
                else self._checkin_memories_for_day(db, actor["id"], visit, checkin)
                for checkin in checkins
            }
            if any(result.values()):
                self._audit(db, actor["id"], visit, "opened_checkin_memory")
            return result

    def reply_task_receipts(self, token: str, visit: str, roles: str | tuple[str, ...]) -> dict[str, str] | None:
        """Fetch once per visit outside the SQLite write transaction. Callers recheck access before returning data."""
        if self.reply_tasks is None:
            return {}
        with self.tx() as db:
            actor = self._actor(db, token, roles)
            plan = self._visit(db, actor, visit)
            if not db.execute("SELECT 1 FROM followup_checkin_reply_tasks WHERE visit_id=? AND completed_at IS NULL",
                              (visit,)).fetchone():
                return {}
        try:
            return self.reply_tasks.receipts(plan)
        except WorkflowError:
            # Keep signed replies readable, but never present an unknown result as a pending task.
            return None

    def checkins(
        self, token: str, visit: str, *, include: str = "", contact: str = "", previsit: "Previsit | None" = None,
    ) -> dict:
        receipts = self.reply_task_receipts(token, visit, CLINICAL_STAFF + ("patient",))
        with self.tx(write=True) as db:
            actor = self._actor(db, token, CLINICAL_STAFF + ("patient",))
            if include and actor["role"] != "patient" and not contact:
                raise WorkflowError(403, "只有患者可以直接打开本人近况。")
            row = self._visit(db, actor, visit)
            if contact and (actor["role"] not in CLINICAL_STAFF or not include or not db.execute(
                """SELECT 1 FROM followup_cadence_tasks t JOIN followup_cadence_slots s ON s.contact_task=t.id
                   WHERE t.id=? AND t.visit_id=? AND t.kind='contact' AND t.outcome='reported' AND s.report_id=?""",
                (contact, visit, include),
            ).fetchone()):
                raise WorkflowError(403, "暂时无法确认这条近况与当前回访的关联。")
            now = datetime.now(UTC)
            summary_since = (now - timedelta(days=7)).isoformat()
            is_patient = actor["role"] == "patient"
            self._audit(db, actor["id"], visit, "opened_checkins")
            counts = dict(db.execute(
                """SELECT trend,count(*) FROM followup_checkin_current f WHERE f.visit_id=? AND f.at>=?
                   AND NOT EXISTS (SELECT 1 FROM followup_checkin_reply_context x WHERE x.checkin_id=f.id)
                   GROUP BY trend""",
                (visit, summary_since),
            ))
            entries = [dict(entry) for entry in db.execute(
                """SELECT f.id,f.trend,f.body,f.at,f.revision,f.reviewed_at,f.doctor_pending,f.routine,
                          f.original_referred_at AS referred_at,f.original_replied_at AS replied_at,
                          f.original_reply AS reply,f.original_reply_by AS reply_by,
                          f.original_reviewed_at,f.original_trend,f.original_body,f.amendment_id,f.amended_at,
                          EXISTS (SELECT 1 FROM followup_checkin_submissions s
                            WHERE s.checkin_id=f.id AND s.mode='separate') AS separate,
                          (SELECT s.day FROM followup_checkin_submissions s
                            WHERE s.checkin_id=f.id AND s.mode='separate') AS draft_day
                   FROM followup_checkin_work f
                   WHERE f.visit_id=:visit AND (NOT :patient OR EXISTS (
                     SELECT 1 FROM followup_checkins original WHERE original.id=f.id AND original.by_patient=:actor))
                     AND (f.id=:include
                     OR f.at>=:since OR f.original_replied_at>=:since OR f.amended_at>=:since
                     OR (:patient AND f.original_replied_at IS NOT NULL)
                     OR EXISTS (SELECT 1 FROM followup_checkin_amendments c
                       JOIN followup_amendment_actions h ON h.amendment_id=c.id AND h.kind='reply'
                       WHERE c.checkin_id=f.id AND (:patient OR h.at>=:since))
                     OR f.doctor_pending OR (:staff AND f.needs_review))
                   ORDER BY CASE WHEN f.id=:include THEN 0
                                 WHEN :doctor AND f.doctor_pending THEN 0
                                 WHEN :nurse AND f.needs_review THEN CASE WHEN f.trend='worse' THEN 0 ELSE 1 END
                                 ELSE 2 END,
                            f.at DESC,f.id DESC LIMIT :limit""",
                {"visit": visit, "since": summary_since, "patient": is_patient, "staff": actor["role"] in CLINICAL_STAFF,
                 "doctor": actor["role"] == "doctor", "nurse": actor["role"] == "nurse", "limit": LIMIT,
                 "actor": actor["id"], "include": include},
            )]
            contexts = self._signed_reply_contexts(db, visit, row["patient_id"], [entry["id"] for entry in entries])
            tasks = {(item["checkin_id"], item["amendment"]): item for item in db.execute(
                """SELECT * FROM followup_checkin_reply_tasks
                   WHERE checkin_id IN (SELECT value FROM json_each(?))""",
                (json.dumps([entry["id"] for entry in entries]),),
            )}
            today = now.astimezone(SHANGHAI).date().isoformat()
            for entry in entries:
                if reply_context := contexts.get(entry["id"]):
                    entry["reply_context"] = reply_context
                if task := tasks.get((entry["id"], "")):
                    entry["reply_task"] = self._project_checkin_reply_task(task, row, entry["amendment_id"], today, receipts)
                if entry["amendment_id"]:
                    entry["amendments"] = [dict(item) for item in db.execute(
                        """SELECT c.id,c.trend,c.body,c.at,r.body AS reply,r.at AS replied_at,d.label AS reply_by
                           FROM followup_checkin_amendments c
                           LEFT JOIN followup_amendment_actions r ON r.amendment_id=c.id AND r.kind='reply'
                           LEFT JOIN accounts d ON d.id=r.actor_id
                           WHERE c.checkin_id=? ORDER BY c.sequence DESC""", (entry["id"],),
                    )]
                    for amendment in entry["amendments"]:
                        if task := tasks.get((entry["id"], amendment["id"])):
                            amendment["reply_task"] = self._project_checkin_reply_task(task, row, entry["amendment_id"], today, receipts)
            day = today
            reception = self._reception(db, row, day)
            cadence = None
            if row["nurse_id"]:
                cadence = FollowupCadence.project(db, row, actor["role"], now, reception if is_patient else None,
                                                 previsit=previsit)
                if is_patient and entries:
                    cadence["checkin_version"] = FollowupCadence.checkin_version(db, visit)
                if receipts and "checkin_version" in cadence:
                    cadence["checkin_version"] += len(receipts)
            context = {}
            if row["nurse_id"] and actor["role"] in {"doctor", "nurse"}:
                bound = self._bound_source(db, visit, row["revision"])
                context = {"reply_draft_scope": self._reply_draft_scope(db, actor, visit, bound), "revision": row["revision"]}
            return {"days": 7, "date": day, "counts": counts, "entries": entries, "updated_at": utc_now(),
                    "available": reception["available"], "can_amend": reception["active"], "cadence": cadence, **context}

    @staticmethod
    def _require_signed_checkin_reply(db: sqlite3.Connection, visit: str, patient: str, checkin: str,
                                      amendment: str | None) -> None:
        signed = db.execute(
            """SELECT 1 FROM followup_checkins f WHERE f.id=:checkin AND f.visit_id=:visit AND f.by_patient=:patient
                   AND ((:amendment IS NULL AND EXISTS (
                         SELECT 1 FROM followup_checkin_replies r WHERE r.checkin_id=f.id))
                     OR EXISTS (
                         SELECT 1 FROM followup_checkin_amendments c
                         JOIN followup_amendment_actions a ON a.amendment_id=c.id AND a.kind='reply'
                         WHERE c.checkin_id=f.id AND c.id=:amendment))""",
            {"checkin": checkin, "visit": visit, "patient": patient, "amendment": amendment},
        ).fetchone()
        if not signed:
            raise WorkflowError(404, "找不到这条近况的署名回复。")

    def open_checkin_reply(self, token: str, visit: str, checkin: str, amendment: str | None) -> None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "patient")
            self._visit(db, actor, visit)
            self._require_signed_checkin_reply(db, visit, actor["id"], checkin, amendment)
            inserted = db.execute(
                "INSERT INTO followup_checkin_reply_opens VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                (checkin, amendment, actor["id"], utc_now()),
            ).rowcount
            if inserted:
                self._audit(db, actor["id"], visit, "opened_followup_checkin_reply")

    @staticmethod
    def _project_checkin_reply_task(
        task: sqlite3.Row, plan: sqlite3.Row, latest_amendment: str | None, today: str,
        receipts: dict[str, str] | None,
    ) -> dict:
        completed = task["completed_at"] or (receipts.get(task_key(task)) if receipts else None)
        if completed:
            state = "completed"
        elif receipts is None:
            state = "unavailable"
        elif task["revision"] != plan["revision"] or task["amendment"] != (latest_amendment or ""):
            state = "superseded"
        elif plan["withdrawn"] or task["due_day"] < today or plan["appointment"] < today:
            state = "expired"
        else:
            state = "pending"
        return {"due_day": task["due_day"], "state": state, "completed_at": completed}

    @staticmethod
    def _record_checkin_reply_task(
        db: sqlite3.Connection, plan: sqlite3.Row, checkin: str, amendment: str | None, due_day: str,
    ) -> None:
        if not due_day:
            return
        try:
            if (date.fromisoformat(due_day).isoformat() != due_day or plan["withdrawn"]
                or not local_day().isoformat() <= due_day <= plan["appointment"]):
                raise ValueError
        except ValueError:
            raise WorkflowError(400, "请选择今天至复诊日之间的准备期限。") from None
        db.execute("INSERT INTO followup_checkin_reply_tasks VALUES (?,?,?,?,?,NULL)",
                   (plan["id"], plan["revision"], checkin, amendment or "", due_day))

    def _patient_reply_task(self, db: sqlite3.Connection, token: str, visit: str, checkin: str,
                            amendment: str | None, receipts: dict[str, str] | None) -> tuple[sqlite3.Row, sqlite3.Row, dict]:
        actor = self._actor(db, token, "patient")
        plan = self._visit(db, actor, visit)
        self._require_signed_checkin_reply(db, visit, actor["id"], checkin, amendment)
        current = self._current_checkin(db, visit, checkin)
        task = db.execute(
            "SELECT * FROM followup_checkin_reply_tasks WHERE visit_id=? AND checkin_id=? AND amendment=?",
            (visit, checkin, amendment or ""),
        ).fetchone()
        if task is None:
            raise WorkflowError(404, "找不到这项复诊准备。")
        if not task["completed_at"]:
            require_receipts(receipts)
        result = self._project_checkin_reply_task(task, plan, current["amendment_id"], local_day().isoformat(), receipts)
        return plan, task, result

    def checkin_reply_task(
        self, token: str, visit: str, checkin: str, amendment: str | None, *, complete: bool = False,
    ) -> dict:
        receipts = self.reply_task_receipts(token, visit, "patient")
        args = (token, visit, checkin, amendment)
        conflict = "这项准备已过期或需要核对新安排，请重新读取。"
        with self.tx(write=complete and self.reply_tasks is None) as db:
            plan, task, result = self._patient_reply_task(db, *args, receipts)
            if not complete or result["state"] == "completed":
                return result
            if result["state"] != "pending":
                raise WorkflowError(409, conflict)
            if self.reply_tasks is None:
                # Another worker might have enabled the service since this process opened the file.
                if db.execute("SELECT 1 FROM reply_task_backend").fetchone():
                    raise WorkflowError(503, "复诊准备回执库已切换，请重新启动服务。")
                at = utc_now()
                db.execute("UPDATE followup_checkin_reply_tasks SET completed_at=? WHERE checkin_id=? AND amendment=?",
                           (at, checkin, amendment or ""))
                self._audit(db, plan["patient_id"], visit, "patient_completed_reply_task")
                return {**result, "state": "completed", "completed_at": at}
            bound = self._bound_source(db, visit, task["revision"])
            if bound and not self._bound_granted(db, plan, bound):
                raise WorkflowError(409, conflict)

        # The receipt can only belong to the exact signed version authorized above. No SQLite lock spans the POST.
        key = task_key(task)
        saved = self.reply_tasks.receipts(plan, complete=key)
        with self.tx() as db:
            latest, current, state = self._patient_reply_task(db, *args, {})
            if (state["state"] != "pending" or task_key(current) != key or latest["patient_id"] != plan["patient_id"]
                    or (bound and not self._bound_granted(db, latest, bound))):
                raise WorkflowError(409, conflict)
        return {**result, "state": "completed", "completed_at": saved[key]}

    def archived_checkin_reply(self, token: str, visit: str, checkin: str, amendment: str | None) -> dict:
        receipts = self.reply_task_receipts(token, visit, "doctor")
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "doctor")
            row = self._visit(db, actor, visit)
            signed = self._signed_checkin_reply(db, visit, row["patient_id"], checkin, amendment)
            self._add_checkin_reply_task(db, row, signed, receipts)
            self._audit(db, actor["id"], visit, "opened_archived_checkin_reply")
            return signed

    def patient_signed_checkin_reply(self, token: str, visit: str, checkin: str, amendment: str | None) -> dict:
        receipts = self.reply_task_receipts(token, visit, "patient")
        with self.tx() as db:
            actor = self._actor(db, token, "patient")
            row = self._visit(db, actor, visit)
            signed = self._signed_checkin_reply(db, visit, actor["id"], checkin, amendment)
            self._add_checkin_reply_task(db, row, signed, receipts)
            return signed

    def _add_checkin_reply_task(self, db: sqlite3.Connection, plan: sqlite3.Row, signed: dict,
                                receipts: dict[str, str] | None) -> None:
        task = db.execute(
            "SELECT * FROM followup_checkin_reply_tasks WHERE checkin_id=? AND amendment=?",
            (signed["checkin"], signed["amendment"] or ""),
        ).fetchone()
        if task is not None:
            current = self._current_checkin(db, plan["id"], signed["checkin"])
            signed["reply_task"] = self._project_checkin_reply_task(
                task, plan, current["amendment_id"], local_day().isoformat(), receipts,
            )

    @staticmethod
    def _signed_reply_contexts(
        db: sqlite3.Connection, visit: str, patient: str, checkins: list[str],
    ) -> dict[str, dict]:
        if not checkins:
            return {}
        return {
            row["child"]: {
                **{key: row[key] for key in ("checkin", "amendment", "body", "at", "author")},
                "signed_source": {"body": row["source"], "at": row["source_at"], "trend": row["trend"]},
            }
            for row in db.execute(
                """SELECT x.checkin_id AS child,s.checkin,s.amendment,s.body,s.at,s.author,s.source,s.source_at,
                          CASE WHEN EXISTS (SELECT 1 FROM followup_checkin_reply_context extra WHERE extra.checkin_id=s.checkin)
                               THEN NULL ELSE s.trend END AS trend
                   FROM followup_checkin_reply_context x
                   JOIN followup_checkins child ON child.id=x.checkin_id
                   JOIN followup_signed_checkin_versions s
                     ON s.visit_id=child.visit_id AND s.by_patient=child.by_patient
                     AND s.checkin=x.source_checkin_id AND s.amendment IS x.source_amendment_id
                   WHERE child.visit_id=:visit AND child.by_patient=:patient
                     AND x.checkin_id IN (SELECT value FROM json_each(:checkins))""",
                {"visit": visit, "patient": patient, "checkins": json.dumps(checkins)},
            )
        }

    @staticmethod
    def _signed_checkin_reply(
        db: sqlite3.Connection, visit: str, patient: str, checkin: str, amendment: str | None,
    ) -> dict:
        signed = db.execute(
            """SELECT checkin,amendment,source,trend,source_at,body,at,author
               FROM followup_signed_checkin_versions
               WHERE checkin=:checkin AND visit_id=:visit AND by_patient=:patient AND amendment IS :amendment""",
            {"checkin": checkin, "amendment": amendment, "visit": visit, "patient": patient},
        ).fetchone()
        if not signed:
            raise WorkflowError(404, "找不到这条近况的署名回复。")
        return dict(signed)

    def archived_checkin_replies(self, token: str, visit: str, before: tuple[str, str]) -> dict:
        page_size = 12
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "doctor")
            row = self._visit(db, actor, visit)
            receipts = [dict(item) for item in db.execute(
                """WITH cursor AS (
                       SELECT at,checkin,coalesce(amendment,'') AS version FROM followup_signed_checkin_versions
                       WHERE visit_id=:visit AND by_patient=:patient AND checkin=:checkin AND coalesce(amendment,'')=:amendment
                   )
                   SELECT checkin,amendment,at,author FROM followup_signed_checkin_versions
                   WHERE visit_id=:visit AND by_patient=:patient AND (:checkin='' OR (
                       at,checkin,coalesce(amendment,'')
                   ) < (SELECT at,checkin,version FROM cursor))
                   ORDER BY at DESC,checkin DESC,coalesce(amendment,'') DESC LIMIT :limit""",
                {"visit": visit, "patient": row["patient_id"], "checkin": before[0], "amendment": before[1],
                 "limit": page_size + 1},
            )]
            self._audit(db, actor["id"], visit, "opened_checkin_reply_archive_index")
            cursor = None
            if len(receipts) > page_size:
                receipts.pop()
                last = receipts[-1]
                cursor = last["checkin"] + ":" + (last["amendment"] or "")
            return {"replies": receipts, "before": cursor}

    def checkin_receipt(self, token: str, visit: str, request_id: str, *, finish: bool = False) -> dict:
        with self.tx(write=finish) as db:
            actor = self._actor(db, token, "patient")
            self._visit(db, actor, visit)
            entry = db.execute(
                """SELECT c.id,c.at,s.day FROM followup_checkins c
                   LEFT JOIN followup_checkin_submissions s ON s.checkin_id=c.id AND s.mode='scheduled'
                   WHERE c.visit_id=? AND c.request_id=?""",
                (visit, request_id),
            ).fetchone()
            if entry:
                return {"state": "recorded", **dict(entry)}
            if finish:
                db.execute("INSERT INTO followup_checkin_request_closures VALUES (?,?) ON CONFLICT DO NOTHING",
                           (visit, request_id))
                return {"state": "closed"}
            closed = self._checkin_request_closed(db, visit, request_id)
            return {"state": "closed" if closed else "unknown"}

    @staticmethod
    def _checkin_request_closed(db: sqlite3.Connection, visit: str, request_id: str) -> bool:
        return db.execute("SELECT 1 FROM followup_checkin_request_closures WHERE visit_id=? AND request_id=?",
                          (visit, request_id)).fetchone() is not None

    def record_checkin(
        self, token: str, visit: str, revision: int, trend: str, body: str, request_id: str,
        occurrence: tuple[int, str] | None = None, *, separate: bool = False, prepared_day: str = "",
        reply_source: tuple[str, str | None] | None = None, draft_generation: int | None = None, draft_request: str = "",
    ) -> str:
        if trend not in {"better", "same", "worse", "unsure"}:
            raise WorkflowError(400, "请选择和上一次相比的变化。")
        if not body and occurrence is None:
            raise WorkflowError(400, "请写下要告诉护士的变化。")
        if reply_source and (occurrence is not None or prepared_day or not separate or trend != "unsure"):
            raise WorkflowError(400, "补充回复请从原医生回复打开。")
        if prepared_day:
            try:
                if date.fromisoformat(prepared_day).isoformat() != prepared_day:
                    raise ValueError
            except ValueError:
                raise WorkflowError(400, "近况的填写日期有误。") from None
        mode = "scheduled" if occurrence else "separate" if separate else "ordinary"
        schedule, day = occurrence or (None, prepared_day or None)
        submission = (mode, schedule, day)
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "patient")
            row = self._visit(db, actor, visit)
            existing = db.execute(
                """SELECT c.id,c.revision,c.trend,c.body,s.mode,s.schedule_id,s.day,
                          x.source_checkin_id,x.source_amendment_id
                   FROM followup_checkins c LEFT JOIN followup_checkin_submissions s ON s.checkin_id=c.id
                   LEFT JOIN followup_checkin_reply_context x ON x.checkin_id=c.id
                   WHERE c.visit_id=? AND c.request_id=?""",
                (visit, request_id),
            ).fetchone()
            if existing:
                if (tuple(existing)[1:4] != (revision, trend, body)
                        or tuple(existing)[7:] != (reply_source or (None, None))):
                    raise WorkflowError(409, "本次请求已用于其他近况。")
                if existing["mode"] is None and mode == "ordinary":
                    return existing["id"]
                if tuple(existing)[4:7] != submission:
                    raise WorkflowError(409, "本次提交的签到依据不同。请打开近况记录核对。")
                return existing["id"]
            if self._checkin_request_closed(db, visit, request_id):
                raise WorkflowError(409, "这次提交已结束。请打开近况记录核对。")
            self._plan_open(row, revision)
            if reply_source:
                self._require_signed_checkin_reply(db, visit, actor["id"], *reply_source)
            if not self._can_route_to_nurse(db, row):
                raise FollowupUnavailable()
            count = db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (visit,)).fetchone()[0]
            if count >= LIMIT:
                raise WorkflowError(409, "此随访的记录已满，请联系随访人员。")
            checkin = uuid4().hex
            at = utc_now()
            recorded_day = datetime.fromisoformat(at).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
            if prepared_day and (prepared_day > recorded_day or (not separate and prepared_day != recorded_day)):
                raise WorkflowError(409, "填写日期已变化。请核对原草稿后再继续。")
            if occurrence is not None:
                require_occurrence(db, visit, revision, occurrence, at)
            db.execute("INSERT INTO followup_checkins VALUES (?,?,?,?,?,?,?,?)",
                       (checkin, visit, revision, request_id, actor["id"], trend, body, at))
            db.execute("INSERT INTO followup_checkin_submissions VALUES (?,?,?,?)", (checkin, *submission))
            if (self.enable_routine_checkins and occurrence is not None and not separate
                    and trend in {"better", "same"} and not body.strip()
                    and routine_occurrence(db, visit, revision, occurrence, at)):
                db.execute("INSERT INTO followup_routine_checkins VALUES (?)", (checkin,))
            if reply_source:
                db.execute("INSERT INTO followup_checkin_reply_context VALUES (?,?,?)", (checkin, *reply_source))
            if not separate:
                match_report(db, visit, revision, checkin, trend, at)
            if (draft_generation is not None or draft_request) and not reply_source:
                reconcile_submitted_draft(db, visit, draft_generation, draft_request, at,
                                          revision=revision, mode=mode, schedule=schedule, day=day)
            self._audit(db, actor["id"], visit, "patient_followed_up_on_reply" if reply_source else "patient_reported_checkin")
            return checkin

    def amend_checkin(
        self, token: str, visit: str, checkin: str, previous: str, trend: str, body: str, request: str,
    ) -> str:
        if trend not in {"better", "same", "worse", "unsure"}:
            raise WorkflowError(400, "请选择更正后的变化。")
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "patient")
            row = self._visit(db, actor, visit)
            report = self._current_checkin(db, visit, checkin)
            if (trend != "unsure" or not body.strip()) and db.execute(
                "SELECT 1 FROM followup_checkin_reply_context WHERE checkin_id=?", (checkin,),
            ).fetchone():
                raise WorkflowError(400, "请填写更正后的补充说明。")
            replay = db.execute(
                "SELECT checkin_id,parent_id,by_patient,trend,body FROM followup_checkin_amendments WHERE id=?", (request,),
            ).fetchone()
            payload = (checkin, previous or None, actor["id"], trend, body)
            if replay:
                if tuple(replay) != payload:
                    raise WorkflowError(409, "本次请求已用于其他更正。")
                return request
            if (report["amendment_id"] or "") != previous:
                raise WorkflowError(409, "这条近况已有新的更正，请核对后再提交。")
            if (trend, body) == (report["trend"], report["body"]):
                raise WorkflowError(400, "请先填写需要更正的内容。")
            if not self._can_route_to_nurse(db, row):
                raise FollowupUnavailable()
            sequence = (report["amendment_sequence"] or 0) + 1
            if sequence > LIMIT:
                raise WorkflowError(409, "这条记录的更正已达上限，请联系随访人员。")
            db.execute("INSERT INTO followup_checkin_amendments VALUES (?,?,?,?,?,?,?,?)", (
                request, payload[0], sequence, *payload[1:], utc_now(),
            ))
            self._audit(db, actor["id"], visit, "patient_amended_checkin")
            return request

    def act_on_amendment(
        self, token: str, visit: str, checkin: str, amendment: str, kind: str, body: str, draft_basis: str = "",
        *, request_id: str = "", expected_plan: ReplyPlan | None = None, assignment: str | None = None, task_due: str = "",
    ) -> dict | None:
        roles = {"review": ("coordinator", "nurse"), "refer": ("nurse",), "reply": ("doctor",)}
        if kind not in roles or bool(body) != (kind == "reply") or (
            (draft_basis or request_id or expected_plan or task_due) and kind != "reply"
        ):
            raise WorkflowError(400, "请选择有效的更正操作。")
        if task_due and not (request_id and expected_plan):
            raise WorkflowError(400, "请按当前安排一并签发准备事项。")
        with self.tx(write=True) as db:
            actor = self._actor(db, token, roles[kind])
            row = self._visit(db, actor, visit)
            fingerprint = self._report_reply_fingerprint(body, draft_basis, expected_plan, task_due) if request_id else ""
            if request_id and (replay := self._report_reply_replay(
                db, request_id, visit, actor["id"], checkin, amendment, fingerprint,
            )):
                return replay
            current = self._current_checkin(db, visit, checkin)
            previous = db.execute(
                """SELECT a.actor_id,a.body FROM followup_amendment_actions a JOIN followup_checkin_amendments c
                   ON c.id=a.amendment_id WHERE a.amendment_id=? AND a.kind=? AND c.checkin_id=?""",
                (amendment, kind, checkin),
            ).fetchone()
            if previous and not request_id and tuple(previous) == (actor["id"], body):
                return None
            self._require_recovered_plan(db, row)
            if kind == "reply":
                self._require_reply_plan(db, row, actor, expected_plan)
            else:
                self._require_nurse_checkin_assignment(db, row, actor, assignment)
            if current["amendment_id"] != amendment:
                raise CheckinVersionChanged()
            if previous:
                raise WorkflowError(409, "这次更正已有处理记录，请核对当前状态。")
            if kind == "refer":
                if db.execute(
                    "SELECT 1 FROM followup_amendment_actions WHERE amendment_id=? AND kind='reply'", (amendment,),
                ).fetchone():
                    raise WorkflowError(409, "医生已回复这次更正。")
                self._require_referral_doctor(db, row)
            if kind == "reply" and not current["doctor_pending"]:
                raise WorkflowError(409, "这条更正尚未转给医生。")
            if draft_basis and draft_basis != self._report_draft_basis(db, actor, row, current):
                raise ReplyDraftChanged()
            at = utc_now()
            db.execute("INSERT INTO followup_amendment_actions VALUES (?,?,?,?,?)",
                       (amendment, kind, actor["id"], at, body))
            self._record_checkin_reply_task(db, row, checkin, amendment, task_due)
            self._audit(db, actor["id"], visit, "amendment_" + kind)
            if request_id:
                return self._add_report_reply_receipt(db, request_id, visit, actor["id"], checkin, amendment, fingerprint, at)
            return None

    def review_checkin(self, token: str, visit: str, checkin: str, *, assignment: str | None = None) -> None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, ("coordinator", "nurse"))
            row = self._visit(db, actor, visit)
            self._require_recovered_plan(db, row)
            current = self._current_checkin(db, visit, checkin)
            previous = db.execute("SELECT nurse_id FROM followup_checkin_reviews WHERE checkin_id=?", (checkin,)).fetchone()
            if previous and previous["nurse_id"] == actor["id"]:
                return
            self._require_nurse_checkin_assignment(db, row, actor, assignment)
            if current["amendment_id"]:
                raise CheckinVersionChanged()
            if previous:
                raise WorkflowError(409, "这条近况已由另一位护士核对。请重新读取。")
            db.execute("INSERT INTO followup_checkin_reviews VALUES (?,?,?)", (checkin, actor["id"], utc_now()))
            self._audit(db, actor["id"], visit, "staff_reviewed_checkin")

    def refer_checkin(self, token: str, visit: str, checkin: str, *, assignment: str | None = None) -> None:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "nurse")
            row = self._visit(db, actor, visit)
            self._require_recovered_plan(db, row)
            current = self._current_checkin(db, visit, checkin)
            previous = db.execute("SELECT nurse_id FROM followup_checkin_referrals WHERE checkin_id=?", (checkin,)).fetchone()
            if previous and previous["nurse_id"] == actor["id"]:
                return
            self._require_nurse_checkin_assignment(db, row, actor, assignment)
            if current["amendment_id"]:
                raise CheckinVersionChanged()
            if previous:
                raise WorkflowError(409, "这条近况已由另一位护士转交。请重新读取。")
            self._require_referral_doctor(db, row)
            at = utc_now()
            db.execute("INSERT INTO followup_checkin_referrals VALUES (?,?,?)", (checkin, actor["id"], at))
            db.execute("INSERT OR IGNORE INTO followup_checkin_reviews VALUES (?,?,?)", (checkin, actor["id"], at))
            self._audit(db, actor["id"], visit, "checkin_referred_to_doctor")

    def require_checkin_reply(self, token: str, visit: str, revision: int, checkin: str, amendment: str) -> str:
        with self.tx() as db:
            actor = self._actor(db, token, "doctor")
            row = self._visit(db, actor, visit)
            self._pending_report(db, row, revision, checkin, amendment)
            assignment = self._doctor_assignment(db, visit, actor["id"])
            material = f"checkin-reply:{visit}:{actor['id']}:{assignment}"
            return hashlib.sha256(material.encode()).hexdigest()

    @staticmethod
    def _doctor_assignment(db: sqlite3.Connection, visit: str, doctor: str) -> str:
        row = db.execute(
            "SELECT doctor_basis FROM followup_staffing_current WHERE id=? AND doctor_id=?", (visit, doctor),
        ).fetchone()
        if row is None:
            raise WorkflowError(404, "找不到可访问的随访交接记录。")
        return row["doctor_basis"]

    def _pending_report(self, db: sqlite3.Connection, row: sqlite3.Row, revision: int,
                        checkin: str, amendment: str) -> sqlite3.Row:
        self._require_recovered_plan(db, row)
        if row["revision"] != revision:
            raise WorkflowError(409, "随访计划已更新，请重新打开后核对。")
        current = self._current_checkin(db, row["id"], checkin)
        if (current["amendment_id"] or "") != amendment:
            raise CheckinVersionChanged()
        if not current["doctor_pending"]:
            raise WorkflowError(409, "这条近况当前没有待医生处理的回复。")
        return current

    def _report_draft_basis(self, db: sqlite3.Connection, actor: sqlite3.Row, row: sqlite3.Row,
                            report: sqlite3.Row) -> str:
        assignment = self._doctor_assignment(db, row["id"], actor["id"])
        return followup_draft_basis("report", actor["id"], row["id"], assignment,
                                    [row["revision"], report["id"], report["amendment_id"]])

    def checkin_reply_draft(self, token: str, visit: str, revision: int, checkin: str, amendment: str) -> dict:
        with self.tx() as db:
            actor = self._actor(db, token, "doctor")
            row = self._visit(db, actor, visit)
            current = self._pending_report(db, row, revision, checkin, amendment)
            source = {"label": "患者最新更正" if amendment else "患者提交的近况",
                      "at": current["amended_at"] if amendment else current["at"]}
            return followup_draft(self._report_draft_basis(db, actor, row, current), source,
                                  detailed=bool(current["body"].strip()))

    def reply_checkin(self, token: str, visit: str, checkin: str, body: str, draft_basis: str = "",
                      *, request_id: str = "", expected_plan: ReplyPlan | None = None, task_due: str = "") -> dict | None:
        if task_due and not (request_id and expected_plan):
            raise WorkflowError(400, "请按当前安排一并签发准备事项。")
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "doctor")
            row = self._visit(db, actor, visit)
            fingerprint = self._report_reply_fingerprint(body, draft_basis, expected_plan, task_due) if request_id else ""
            if request_id and (replay := self._report_reply_replay(
                db, request_id, visit, actor["id"], checkin, None, fingerprint,
            )):
                return replay
            self._require_recovered_plan(db, row)
            self._require_reply_plan(db, row, actor, expected_plan)
            self._require_checkin(db, visit, checkin)
            if not db.execute("SELECT 1 FROM followup_checkin_referrals WHERE checkin_id=?", (checkin,)).fetchone():
                raise WorkflowError(409, "这条近况尚未转给医生。")
            previous = db.execute("SELECT doctor_id,body FROM followup_checkin_replies WHERE checkin_id=?",
                                  (checkin,)).fetchone()
            if previous:
                if request_id or tuple(previous) != (actor["id"], body):
                    raise WorkflowError(409, "这条近况已收到医生回复。")
                return None
            current = self._current_checkin(db, visit, checkin)
            if current["amendment_id"]:
                raise CheckinVersionChanged()
            if draft_basis and draft_basis != self._report_draft_basis(db, actor, row, current):
                raise ReplyDraftChanged()
            at = utc_now()
            db.execute("INSERT INTO followup_checkin_replies VALUES (?,?,?,?)", (checkin, actor["id"], body, at))
            self._record_checkin_reply_task(db, row, checkin, None, task_due)
            self._audit(db, actor["id"], visit, "doctor_replied_to_checkin")
            if request_id:
                return self._add_report_reply_receipt(db, request_id, visit, actor["id"], checkin, None, fingerprint, at)
            return None

    def checkin_reply_receipt(self, token: str, visit: str, request_id: str,
                              *, close: tuple[str, str | None] | None = None) -> dict:
        with self.tx(write=close is not None) as db:
            actor = self._actor(db, token, "doctor")
            self._visit(db, actor, visit)
            saved = db.execute("SELECT * FROM followup_checkin_reply_receipts WHERE request_id=?", (request_id,)).fetchone()
            closed = self._report_reply_closed(db, visit, actor["id"], request_id)
            owned = saved is not None and (saved["visit_id"], saved["doctor_id"]) == (visit, actor["id"])
            prior = saved if owned else closed
            if prior is not None:
                if close is not None and (prior["checkin"], prior["amendment"]) != close:
                    raise WorkflowError(409, "该请求已用于其他回复。")
                if owned:
                    return {"saved": True, **{key: prior[key] for key in ("request_id", "checkin", "amendment", "at")}}
                return {"saved": False, "closed": True}
            if close is None:
                return {"saved": False}
            if saved:
                raise WorkflowError(409, "该请求已用于其他回复。")
            checkin, amendment = close
            self._require_checkin(db, visit, checkin)
            if amendment and not db.execute(
                "SELECT 1 FROM followup_checkin_amendments WHERE id=? AND checkin_id=?", (amendment, checkin),
            ).fetchone():
                raise WorkflowError(404, "找不到可核对的患者更正。")
            db.execute("INSERT INTO followup_checkin_reply_closures VALUES (?,?,?,?,?)",
                       (request_id, visit, actor["id"], checkin, amendment))
            self._audit(db, actor["id"], visit, "closed_checkin_reply_request")
            return {"saved": False, "closed": True}

    @staticmethod
    def _report_reply_closed(db: sqlite3.Connection, visit: str, doctor: str, request_id: str) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM followup_checkin_reply_closures WHERE visit_id=? AND doctor_id=? AND request_id=?",
            (visit, doctor, request_id),
        ).fetchone()

    def _require_reply_plan(
        self, db: sqlite3.Connection, row: sqlite3.Row, actor: sqlite3.Row, expected: ReplyPlan | None,
    ) -> None:
        if expected is None:
            return
        stopped = bool(row["withdrawn"] or row["appointment"] < local_day().isoformat())
        bound = self._bound_source(db, row["id"], row["revision"])
        if expected[2] != self._reply_draft_scope(db, actor, row["id"], bound):
            raise WorkflowError(404, "找不到当前授权的随访回复。")
        if expected[:2] != (row["revision"], stopped):
            raise ReplyPlanChanged()

    @staticmethod
    def _report_reply_fingerprint(body: str, draft_basis: str, expected_plan: ReplyPlan | None,
                                  task_due: str = "") -> str:
        material = [body, draft_basis] if expected_plan is None else [body, draft_basis, expected_plan]
        if task_due:
            material.append(task_due)
        return hashlib.sha256(json.dumps(material, ensure_ascii=False).encode()).hexdigest()

    @staticmethod
    def _report_reply_replay(db: sqlite3.Connection, request_id: str, visit: str, doctor: str,
                             checkin: str, amendment: str | None, fingerprint: str) -> dict | None:
        saved = db.execute("SELECT * FROM followup_checkin_reply_receipts WHERE request_id=?", (request_id,)).fetchone()
        if saved is None:
            if closed := PilotStore._report_reply_closed(db, visit, doctor, request_id):
                if (closed["checkin"], closed["amendment"]) == (checkin, amendment):
                    raise WorkflowError(409, "这次提交已结束，请查看近况后再写回复。")
                raise WorkflowError(409, "该请求已用于其他回复。")
            return None
        if (saved["visit_id"], saved["doctor_id"], saved["checkin"], saved["amendment"], saved["fingerprint"]) != (
            visit, doctor, checkin, amendment, fingerprint,
        ):
            raise WorkflowError(409, "该请求已用于其他回复。")
        return {"saved": True, "request_id": request_id, "checkin": checkin, "amendment": amendment, "at": saved["at"]}

    @staticmethod
    def _add_report_reply_receipt(db: sqlite3.Connection, request_id: str, visit: str, doctor: str,
                                  checkin: str, amendment: str | None, fingerprint: str, at: str) -> dict:
        db.execute(
            "INSERT INTO followup_checkin_reply_receipts VALUES (?,?,?,?,?,?,?)",
            (request_id, visit, doctor, checkin, amendment, fingerprint, at),
        )
        return {"saved": True, "request_id": request_id, "checkin": checkin, "amendment": amendment, "at": at}

    @staticmethod
    def _current_checkin(db: sqlite3.Connection, visit: str, checkin: str) -> sqlite3.Row:
        report = db.execute("SELECT * FROM followup_checkin_current WHERE id=? AND visit_id=?", (checkin, visit)).fetchone()
        if not report:
            raise WorkflowError(404, "找不到可查看的近况记录。")
        return report

    @staticmethod
    def _require_checkin(db: sqlite3.Connection, visit: str, checkin: str) -> None:
        if not db.execute("SELECT 1 FROM followup_checkins WHERE id=? AND visit_id=?", (checkin, visit)).fetchone():
            raise WorkflowError(404, "找不到可查看的近况记录。")

    @staticmethod
    def _require_referral_doctor(db: sqlite3.Connection, row: sqlite3.Row) -> None:
        if not row["doctor_active"]:
            raise WorkflowError(409, "负责医生账号暂不可用，请联系医院终端。")
        bound = PilotStore._bound_source(db, row["id"], row["revision"])
        if bound:
            PilotStore._hospital_label(db, row["coordinator_id"], bound["namespace"], bound["subject"])

    def require_patient(self, token: str, visit: str, revision: int) -> Step:
        with self.tx() as db:
            actor = self._actor(db, token, "patient")
            row = self._visit(db, actor, visit)
            self._plan_open(row, revision)
            return TEMPLATES[row["kind"]]

    @staticmethod
    def _guide_entries(db: sqlite3.Connection, visit: str, revision: int) -> list[dict]:
        rows = db.execute(
            """SELECT request_id, question, result, recorded_at FROM guide_runs WHERE visit_id = ? AND revision = ?
               ORDER BY rowid DESC LIMIT 8""", (visit, revision),
        )
        return [{"id": row["request_id"], "question": row["question"], "result": json.loads(row["result"]),
                 "at": row["recorded_at"]} for row in rows]

    def patient_guide_window(self, token: str, visit: str, revision: int) -> dict:
        with self.tx() as db:
            actor = self._actor(db, token, "patient")
            row = self._visit(db, actor, visit)
            today = local_day()
            reception = self._reception(db, row, today.isoformat())
            if reception["stopped"] or reception["revision"] != revision:
                return {"reception": reception, "entries": [], "preparation": None}
            task = self._task_projection(db, row, actor["role"], today)
            return {"reception": reception, "entries": self._guide_entries(db, visit, revision),
                    "preparation": {key: task[key] for key in ("version", "status", "checklist")}}

    @staticmethod
    def _check_guide_capacity(db: sqlite3.Connection, visit: str) -> None:
        total = db.execute("SELECT count(*) FROM guide_runs WHERE visit_id = ?", (visit,)).fetchone()[0]
        if total >= LIMIT:
            raise WorkflowError(409, "该计划的问答历史已满。可以继续查看已保存的资料。")

    @staticmethod
    def _guide_source_context(
        db: sqlite3.Connection, visit: str, revision: int, reference: tuple[str, str],
    ) -> EvidenceContext:
        run, card_id = reference
        row = db.execute(
            "SELECT result FROM guide_runs WHERE visit_id=? AND revision=? AND request_id=?", (visit, revision, run),
        ).fetchone()
        if row:
            saved = cast(KnowledgeResult, json.loads(row["result"]))
            learning = require_current_guide_release(db, saved, local_day())
            for answer in saved["answers"]:
                for card in answer["citations"]:
                    if card["id"] == card_id:
                        return EvidenceContext(card_id, card["digest"], learning)
        raise WorkflowError(404, "找不到这次提问用到的资料。请从当前随访重新选择出处。")

    def guide_source_context(self, token: str, visit: str, revision: int, reference: tuple[str, str]) -> EvidenceContext:
        with self.tx() as db:
            actor = self._actor(db, token, "patient")
            self._plan_open(self._visit(db, actor, visit), revision)
            return self._guide_source_context(db, visit, revision, reference)

    @contextmanager
    def public_guide_lock(self, visit: str, request_id: str) -> Iterator[None]:
        """Coordinate organizers sharing one database without locking patient records during inference."""
        location = self.path.resolve()
        directory = location.with_name(location.name + ".guide-locks")
        # Separate SQLite files give portable process-scoped locks. The directory holds at most 256 empty files.
        bucket = hashlib.sha256((visit + request_id).encode("ascii")).hexdigest()[:2]
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            connection = sqlite3.connect(directory / bucket, timeout=PUBLIC_GUIDE_LOCK_WAIT)
        except (OSError, sqlite3.Error) as exc:
            raise WorkflowError(503, "联网整理暂不可用。资料原文仍可查看。") from exc
        with closing(connection):
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise WorkflowError(503, "联网整理正在处理，请稍后重试。资料原文仍可查看。") from exc
                raise WorkflowError(503, "联网整理暂不可用。资料原文仍可查看。") from exc
            yield  # Closing the connection or exiting the worker releases the reservation.

    def prepare_guide(
        self, token: str, visit: str, revision: int, request_id: str, question: str, mode: str,
        reference: tuple[str, str] | None,
    ) -> tuple[KnowledgeResult | None, EvidenceContext | None]:
        with self.tx() as db:
            actor = self._actor(db, token, "patient")
            self._plan_open(self._visit(db, actor, visit), revision)
            previous = self._guide_replay(db, visit, revision, request_id, question, mode, reference)
            if previous is not None:
                return previous, None
            self._check_guide_capacity(db, visit)
            return None, self._guide_source_context(db, visit, revision, reference) if reference else None

    @staticmethod
    def _guide_replay(
        db: sqlite3.Connection, visit: str, revision: int, request_id: str, question: str, mode: str,
        reference: tuple[str, str] | None,
    ) -> KnowledgeResult | None:
        cached = db.execute(
            "SELECT revision, question, mode, result FROM guide_runs WHERE visit_id = ? AND request_id = ?",
            (visit, request_id),
        ).fetchone()
        if cached is None:
            return None
        if (cached["revision"], cached["question"], cached["mode"]) != (revision, question, mode):
            raise WorkflowError(409, "请求已用于另一个问题。")
        result = cast(KnowledgeResult, json.loads(cached["result"]))
        if result.get("source_reference") != (list(reference) if reference else None):
            raise WorkflowError(409, "这次请求的续问出处已经改变，请重新提问。")
        require_current_guide_release(db, result, local_day())
        return result

    def save_guide(
        self, token: str, visit: str, revision: int, request_id: str, question: str, mode: str,
        result: KnowledgeResult, reference: tuple[str, str] | None = None, *, observed_expression: str = "",
    ) -> KnowledgeResult:
        with self.tx(write=True) as db:
            actor = self._actor(db, token, "patient")
            row = self._visit(db, actor, visit)
            self._plan_open(row, revision)
            previous = self._guide_replay(db, visit, revision, request_id, question, mode, reference)
            if previous is not None:
                return previous
            self._check_guide_capacity(db, visit)
            if reference:
                context = self._guide_source_context(db, visit, revision, reference)
                result = {**result, "source_reference": list(reference)}
                if context.guide_improvement and result["context_card"] == context.card_id:
                    result["guide_improvement"] = context.guide_improvement
            require_current_guide_release(db, result, local_day())
            db.execute(
                "INSERT INTO guide_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                (visit, revision, request_id, question, mode, json.dumps(result, ensure_ascii=False), utc_now()),
            )
            if observed_expression:
                observe_public_expression(db, visit, observed_expression, local_day())
            return result
