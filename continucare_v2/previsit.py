import hashlib
import http.client
import json
import sqlite3
from datetime import date, datetime
from typing import Literal, Protocol
from uuid import uuid4

from .agent import URGENT, education_urgent_notice
from .discharge import VisitAuthority, hospital_namespace
from .handoff import HospitalDataError, HospitalReader
from .pilot_previsit_review import PaperPromptReview
from .pilot_store import SHANGHAI, PilotStore, local_day
from .previsit_continuity import (
    HISTORY_LIMIT,
    ChartContinuity,
    ReplacementLookup,
    require_round,
    signed_history,
)
from .previsit_profiles import (
    LEGACY_SPECIALTY,
    OBSERVATIONS,
    PROFILES,
    REQUIRED,
    Specialty,
    pinned_profile,
)
from .previsit_reports import read_previsit_reports
from .previsit_skill import PAPER_PROMPTS, checked_fields, paper_step
from .previsit_transfer import TransferReview
from .store import WorkflowError, utc_now

PATIENT_FIELDS = {"reason": 320, "changes": 800, "daily": 400, "questions": 500,
                  "paper_title": 120, "paper_date": 10, "paper_text": 3000, "remember": 1}
SELF_REPORT_FIELDS = (*REQUIRED, "questions", *OBSERVATIONS)
DOCTOR_FIELDS = {"note": 1200, "carry": 400, "source": 90, "report_basis": 64, "confirmed": 1, "same_appointment": 1}
Operation = Literal["start", "save", "submit", "sign"]


class IntakePlanner(Protocol):
    def next_prompt(self, missing: tuple[str, ...], *, has_previous: bool) -> str:
        """Select one allowed prompt. The application supplies field names only."""
        ...


def _fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def next_prompt(intake: dict, previous: bool, planner: IntakePlanner | None = None) -> str:
    missing = [key for key in REQUIRED if not intake.get(key, "").strip()]
    if not missing:
        return ""
    if planner and len(missing) > 1:
        try:
            suggested = planner.next_prompt(tuple(missing), has_previous=previous)
            if isinstance(suggested, str) and suggested in missing:
                return suggested
        except (OSError, ValueError, TypeError, RuntimeError, http.client.HTTPException):
            pass
    return missing[0]


def _intake_notice(intake: dict) -> dict[str, str] | None:
    for field in SELF_REPORT_FIELDS:
        if notice := education_urgent_notice(intake.get(field, "")):
            return notice
    return None


def _draft_step(profile: Specialty, intake: dict, suggestions: list[dict], paper_fields: tuple[str, ...], *,
                previous: bool = False, planner: IntakePlanner | None = None) -> tuple[str, str]:
    step = next_prompt(intake, previous, planner) or paper_step(intake, paper_fields)
    if step:
        return step, profile.prompts.get(step) or PAPER_PROMPTS[step]
    if suggestions and not paper_step(intake, tuple(PAPER_PROMPTS)):
        for rule in suggestions:
            if all(map(intake.get, rule["present"])) and not any(map(intake.get, rule["absent"])):
                field = next(field for field in profile.fields if field.name == rule["ask"])
                return field.name, field.prompt
    return "confirm_submission", "请核对填写内容，确认后提交给接诊医生。"


def _rehearsal_shape(intake: dict) -> int | None:
    # A paper prompt is reachable only after the required intake and any urgent notice.
    if next_prompt(intake, False) or _intake_notice(intake):
        return None
    return sum(1 << bit for bit, key in enumerate(PAPER_PROMPTS) if intake.get(key, "").strip())


def _can_rate(profile: Specialty, intake: dict) -> bool:
    return any(intake.get(field.name) for field in profile.fields) and not _intake_notice(intake)


class Previsit:
    def __init__(self, store: PilotStore, hospital: HospitalReader | None, planner: IntakePlanner | None = None,
                 *, paper_fields: tuple[str, ...] = (), paper_review: PaperPromptReview | None = None):
        self.transfer = TransferReview(store)
        self.paper_review = paper_review
        self.paper_fields = checked_fields(paper_fields) if paper_fields else ()
        self.store = store
        self.hospital = hospital
        self.namespace = hospital_namespace(hospital.base) if hospital else ""
        self.planner = planner
        self.continuity = ChartContinuity(store, hospital)

    @staticmethod
    def _latest_event(db: sqlite3.Connection, visit: str) -> sqlite3.Row | None:
        return db.execute("""SELECT r.id,r.sequence,r.specialty,r.specialty_version,e.version,e.revision,
                                    e.operation,e.payload,e.at
                             FROM previsit_rounds r JOIN orthopedic_round_events e ON e.round_id=r.id
                             WHERE r.visit_id=? ORDER BY r.sequence DESC,e.version DESC LIMIT 1""", (visit,)).fetchone()

    def _current(self, db: sqlite3.Connection, token: str, visit: str, role: str | tuple[str, ...]):
        actor = self.store._actor(db, token, role)
        plan = self.store._visit(db, actor, visit)
        self.store._require_recovered_plan(db, plan)
        if not plan["nurse_id"]:
            raise WorkflowError(404, "这份随访没有接诊团队。")
        bound = self.store._bound_source(db, visit, plan["revision"])
        if bound and not self.store._bound_granted(db, plan, bound):
            raise WorkflowError(403, "请由医院核对当前患者与接诊团队。")
        row = self._latest_event(db, visit)
        event = {**dict(row), **json.loads(row["payload"])} if row else None
        if event:
            event["profile"] = pinned_profile(event["specialty"], event["specialty_version"])
        return actor, plan, bound, event

    def _paper_fields(self, db: sqlite3.Connection) -> tuple[str, ...]:
        return self.paper_fields if self.paper_review is None or self.paper_review.enabled(db) else ()

    def patient_progress(self, db: sqlite3.Connection, plan: sqlite3.Row, *,
                         with_cursor: bool = False) -> tuple[dict | None, dict | None]:
        event = self._latest_event(db, plan["id"])
        if not event:
            return None, None
        cursor = self.store.previsit_cursor(db, plan["id"], editable=True, event=event) if with_cursor else None
        return self._draft_action(db, plan, event, cursor), cursor

    def _draft_action(self, db: sqlite3.Connection, plan: sqlite3.Row, event: sqlite3.Row, cursor: dict | None) -> dict | None:
        if event["operation"] not in {"start", "save"}:
            return None
        bound = self.store._bound_source(db, plan["id"], plan["revision"])
        if bound and not self.store._bound_granted(db, plan, bound):
            return None
        draft = json.loads(event["payload"])
        if self._appointment_changed(draft, plan, bound):
            return None
        try:
            profile = pinned_profile(event["specialty"], event["specialty_version"])
        except WorkflowError:
            return None
        intake = draft["intake"]
        notice = _intake_notice(intake)
        started = event["operation"] == "start"
        label = "开始填写诊前资料" if started else "继续填写诊前资料"
        if notice:
            step, answer, label = "urgent_help", notice["text"], "查看诊前紧急提示"
        elif self.planner and sum(not intake.get(key, "").strip() for key in REQUIRED) > 1:
            # The full editor can check authorized history and ask the planner. Polling cannot.
            step, answer = "resume_intake", "打开诊前资料，查看本次还需要补充的内容。"
        else:
            suggestions = cursor["suggestions"] if cursor else self.transfer.suggestions(db, profile)
            step, answer = _draft_step(profile, intake, suggestions, self._paper_fields(db))
            if step == "confirm_submission":
                label = "核对诊前资料"
                if paper_step(intake, tuple(PAPER_PROMPTS)):
                    step, answer = "review_paper", "纸面资料还没填全，请打开草稿核对。"
            elif step in OBSERVATIONS:
                answer = "此项可跳过。" + answer
        day = datetime.fromisoformat(event["at"]).astimezone(SHANGHAI).date()
        origin = f"预问诊 · {day} 发起" if started else f"诊前草稿 · {day} 保存"
        return {"answer": answer, "source": f"{origin} · {profile.label}",
                "target": "#orthopedic-previsit", "target_label": label, "previsit_step": step,
                "previsit_round": event["id"], "previsit_version": event["version"], "previsit_revision": plan["revision"],
                "previsit_specialty": profile.label,
                **({"notice": notice} if notice else {})}

    @staticmethod
    def _appointment_basis(plan: sqlite3.Row, bound: VisitAuthority | None) -> str:
        return bound["namespace"] + "/" + bound["reference"] if bound else plan["appointment"]

    def _appointment_changed(self, current: dict | None, plan: sqlite3.Row, bound: VisitAuthority | None) -> bool:
        if not current or current.get("signed"):
            return False
        basis = self._appointment_basis(plan, bound)
        return current.get("appointment_basis", basis) != basis

    def _can_restart(self, db, current, plan, bound) -> bool:
        if (plan["withdrawn"] or plan["appointment"] < local_day().isoformat()
                or not self._appointment_changed(current, plan, bound)):
            return False
        return not db.execute(
            """SELECT 1 FROM orthopedic_rounds r JOIN orthopedic_round_events e ON e.round_id=r.id
               WHERE r.visit_id=? AND e.operation='start' AND json_extract(e.payload,'$.appointment_basis')=?""",
            (plan["id"], self._appointment_basis(plan, bound)),
        ).fetchone()

    @staticmethod
    def _superseded(db, visit: str, doctor: bool, profile: Specialty) -> list[dict]:
        rows = db.execute(
            """SELECT prior.operation,prior.revision,prior.payload,p.appointment FROM orthopedic_rounds r
               JOIN orthopedic_round_events started ON started.round_id=r.id AND started.operation='start'
               JOIN orthopedic_round_events prior ON prior.round_id=json_extract(started.payload,'$.supersedes.round')
                   AND prior.version=json_extract(started.payload,'$.supersedes.version')
               JOIN previsit_rounds old ON old.id=prior.round_id
               JOIN plans p ON p.visit_id=r.visit_id AND p.revision=prior.revision
               WHERE r.visit_id=? AND old.specialty=? ORDER BY r.sequence DESC LIMIT ?""", (visit, profile.code, HISTORY_LIMIT),
        )
        return [{"appointment": stored.get("appointment_day", row["appointment"]), "revision": row["revision"],
                 "specialty": profile.code, "specialty_label": profile.label, "submitted": row["operation"] == "submit",
                 "intake": stored["intake"] if not doctor or row["operation"] == "submit" else {}}
                for row in rows if (stored := json.loads(row["payload"]))]

    @staticmethod
    def _next_round(db: sqlite3.Connection, plan: sqlite3.Row, bound: VisitAuthority | None, current: dict | None) -> bool:
        if plan["withdrawn"] or plan["appointment"] < local_day().isoformat():
            return False
        if not current:
            return True
        signed = current.get("signed")
        if not signed or plan["appointment"] <= signed["appointment"]:
            return False
        return not bound or not db.execute(
            """SELECT 1 FROM orthopedic_rounds r JOIN orthopedic_round_events e ON e.round_id=r.id
               WHERE r.visit_id=? AND e.operation='sign' AND json_extract(e.payload,'$.signed.appointment_ref')=?""",
            (plan["id"], bound["reference"]),
        ).fetchone()

    def prior_rounds(self, db: sqlite3.Connection, plan: sqlite3.Row, bound: VisitAuthority | None,
                     current: dict | None, lookup: ReplacementLookup) -> tuple[str, Specialty, list[dict]]:
        visit = plan["id"]
        linked = self.continuity.linked_specialty(db, visit)
        profile = current["profile"] if current else PROFILES[linked or LEGACY_SPECIALTY]
        local = signed_history(db, visit, specialty=profile.code, through=current["sequence"] - 1) if current else []
        carried = (self.continuity.history(db, plan, bound, lookup, specialty=profile.code)
                   if linked and len(local) < HISTORY_LIMIT else [])
        return linked, profile, (local + carried)[:HISTORY_LIMIT]

    def read(self, token: str, visit: str) -> dict:
        return self.continuity.read_with_replacement(lambda lookup: self._read(token, visit, lookup))

    def recall(self, token: str, visit: str, revision: int) -> dict | None:
        return self.continuity.read_with_replacement(
            lambda lookup: self._read(token, visit, lookup, recall_revision=revision)
        )["previous"]

    def _read(self, token: str, visit: str, lookup: ReplacementLookup, *, recall_revision: int | None = None) -> dict:
        with self.store.tx() as db:
            actor, plan, bound, current = self._current(
                db, token, visit, "patient" if recall_revision is not None else ("patient", "doctor")
            )
            if recall_revision is not None:
                self.store._plan_open(plan, recall_revision)
            doctor = actor["role"] == "doctor"
            linked, profile, older = self.prior_rounds(db, plan, bound, current, lookup)
            scope = {"specialty": profile.code, "specialty_label": profile.label}
            previous = None
            history = []
            for old in older:
                record = old["signed"]
                history.append({**scope, "round": old["id"], "version": old["version"], "at": record["at"],
                                "appointment": record["appointment"], "note": record["note"],
                                "author": record["author"], "report": record["report"]})
            if older and older[0]["intake"].get("remember") == "1" and older[0]["signed"]["carry"]:
                previous = {**scope, **{key: history[0][key] for key in ("round", "version", "at", "appointment", "author")},
                            "text": older[0]["signed"]["carry"]}
            if recall_revision is not None:
                return {"previous": previous}
            signed = current.get("signed") if current else None
            cadence = None
            if signed:
                signed = {**signed, **scope}
                timer = db.execute("""SELECT id,starts,enabled FROM followup_cadences WHERE visit_id=? AND revision=?
                                       ORDER BY id DESC LIMIT 1""", (visit, plan["revision"])).fetchone()
                if timer and timer["enabled"] and timer["id"] > signed["cadence_floor"] and not plan["withdrawn"]:
                    cadence = {"id": timer["id"], "starts": timer["starts"]}
            stage = {"start": "draft", "save": "draft", "submit": "submitted", "sign": "signed"}[current["operation"]] if current else "inactive"
            intake = current.get("intake", {}) if current and (not doctor or stage != "draft") else {}
            result = {"stage": stage, "revision": plan["revision"], "appointment": plan["appointment"],
                      "round": current["id"] if current else "", "version": current["version"] if current else 0,
                      "hospital": bool(bound), "intake": intake, "previous": previous, "signed": signed, "history": history,
                      "chart": self.store.previsit_chart_marker(db, visit),
                      "specialty": profile.code if current else "", "profile": profile.describe() if current else None,
                      "profiles": [p.describe() for p in PROFILES.values() if not linked or linked == p.code] if doctor else [],
                      "appointment_changed": self._appointment_changed(current, plan, bound),
                      "superseded": self._superseded(db, visit, doctor, profile),
                      "paper_handoff": not doctor and not bound and bool(signed_history(db, visit, specialty=profile.code)),
                      "intake_revision": current["revision"] if current else plan["revision"],
                      "followup": cadence, "can_start": doctor and self._next_round(db, plan, bound, current),
                      "can_restart": doctor and self._can_restart(db, current, plan, bound),
                      "can_sign": doctor and stage == "submitted" and not plan["withdrawn"]
                      and plan["appointment"] <= local_day().isoformat(),
                      "can_edit": not doctor and stage in {"draft", "submitted"} and not plan["withdrawn"]
                      and plan["appointment"] >= local_day().isoformat()}
            suggestions = self.transfer.suggestions(db, profile) if result["can_edit"] else []
            paper_fields = self._paper_fields(db) if result["can_edit"] else ()
        result["feedback_allowed"] = bool(result["can_sign"] and _can_rate(profile, intake))
        notice = None if doctor else _intake_notice(intake)
        next_action = "open_followup" if signed else "wait_for_clinician"
        summary = "请核对本次就诊进度。"
        if result["can_edit"] and notice:
            next_action, summary = "urgent_help", notice["text"]
        elif result["can_edit"] and stage == "draft":
            next_action, summary = _draft_step(profile, intake, suggestions, paper_fields,
                                               previous=bool(previous), planner=self.planner)
        elif stage == "submitted" and not doctor:
            summary = "本次资料已提交，请等待接诊医生核对。"
        result["agent"] = {"status": "warning" if notice else "success", "summary": summary,
                           "next_action": next_action, "artifact": result["round"], "notice": notice}
        if result["can_edit"] and not notice:
            result["agent"]["suggestions"] = suggestions
            result["agent"]["suppress_pattern"] = URGENT.pattern
        if paper_fields and not notice:
            result["agent"]["paper_prompts"] = {field: PAPER_PROMPTS[field] for field in paper_fields}
        return result

    def _read_reports(self, bound: VisitAuthority, profile: Specialty) -> dict:
        if not self.hospital or bound["namespace"] != self.namespace:
            return {"state": "unavailable", "reports": []}
        try:
            reports = read_previsit_reports(self.hospital, bound["subject"], profile.category)
        except HospitalDataError as problem:
            return {"state": problem.state, "reports": []}
        except (OSError, ValueError, http.client.HTTPException):
            return {"state": "offline", "reports": []}
        return {"state": "current" if reports else "empty", "reports": reports}

    def reports(self, token: str, visit: str, revision: int, expected: str | None) -> dict:
        with self.store.tx() as db:
            actor, plan, bound, current = self._current(db, token, visit, ("patient", "doctor"))
            if not current or plan["revision"] != revision or plan["withdrawn"] or current["operation"] == "sign":
                raise WorkflowError(409, "请重新读取本次复诊。")
            require_round(current, expected)
            before = self.store._reply_draft_scope(db, actor, visit, bound)
        result = self._read_reports(bound, current["profile"]) if bound else {"state": "paper", "reports": []}
        with self.store.tx() as db:
            current_actor, after, same, latest = self._current(db, token, visit, actor["role"])
            if (after["revision"] != revision or after["withdrawn"] or not latest or latest["id"] != current["id"]
                    or latest["operation"] == "sign" or same != bound
                    or self.store._reply_draft_scope(db, current_actor, visit, same) != before):
                raise WorkflowError(409, "预约或接诊人已更新，请重新核对报告。")
        return result

    @staticmethod
    def _paper_valid(fields: dict, *, complete: bool) -> None:
        paper = [fields.get(key, "").strip() for key in ("paper_title", "paper_date", "paper_text")]
        if paper[1]:
            try:
                valid = date.fromisoformat(paper[1]).isoformat() == paper[1]
            except ValueError:
                valid = False
            if not valid:
                raise WorkflowError(400, "请填写纸面资料上的有效检查日期。")
            if paper[1] > local_day().isoformat():
                raise WorkflowError(400, "检查日期不能晚于北京时间今天。请核对纸面原件后修改。")
        if complete and any(paper) and not all(paper):
            raise WorkflowError(400, "纸面资料需要标题、日期及核对过的原文摘录。")

    def _validate(self, db, actor, plan, bound, current, operation, fields, revision, version) -> None:
        if plan["withdrawn"] or plan["revision"] != revision or (current["version"] if current else 0) != version:
            raise WorkflowError(409, "预约或诊前记录已更新。请先重新读取。")
        if actor["role"] == "doctor" and fields.get("assignment") != self.store._reply_draft_scope(db, actor, plan["id"], bound):
            raise WorkflowError(409, "接诊授权已更新。请先重新读取。")
        if operation == "start":
            code = fields.get("specialty", current["specialty"] if current else LEGACY_SPECIALTY)
            if code not in PROFILES:
                raise WorkflowError(400, "请选择支持的预问诊科室。")
            linked = self.continuity.linked_specialty(db, plan["id"])
            if linked and linked != code:
                raise WorkflowError(409, "请先核对并停止其他科室的病历接续。")
            restart = fields.get("new_appointment") == "1"
            eligible = self._can_restart(db, current, plan, bound) if restart else self._next_round(db, plan, bound, current)
            if not eligible or fields.get("confirmed") != "1" or (restart and fields.get("round") != current["id"]):
                raise WorkflowError(409, "请先完成当前接诊，并明确核对下一次预约。")
        elif not current or fields.get("round") != current["id"] or current["operation"] == "sign":
            raise WorkflowError(409, "本次接诊状态已更新。请先重新读取。")
        elif operation == "sign":
            if (current["operation"] != "submit" or fields.get("confirmed") != "1"
                    or plan["appointment"] > local_day().isoformat() or not fields.get("note", "").strip()):
                raise WorkflowError(409, "请在接诊后核对患者已提交的资料，并填写本次接诊记录。")
            if self._appointment_changed(current, plan, bound) and fields.get("same_appointment") != "1":
                raise WorkflowError(409, "预约编号或纸面日期已变更。请先核对是否属于同一次接诊。")
            if feedback := fields.get("feedback"):
                intake = current["intake"]
                profile = current["profile"]
                missing = {field.name for field in profile.fields if not intake.get(field.name)}
                if not _can_rate(profile, intake) or (feedback != "complete" and feedback not in missing):
                    raise WorkflowError(400, "请按本次提交的专科记录选择反馈，或留空。")
        elif plan["appointment"] < local_day().isoformat():
            raise WorkflowError(409, "本次预约已过，请联系随访科室。")

    def command(self, token: str, visit: str, operation: Operation, request: str, revision: int, version: int, fields: dict) -> dict:
        role = "doctor" if operation in {"start", "sign"} else "patient"
        request_hash = _fingerprint([operation, revision, version, fields])

        def receipt(round_id: str, number: int) -> dict:
            result: dict = {"round": round_id, "version": number, "saved": True}
            if role == "patient" and (notice := _intake_notice(fields)):
                result["notice"] = notice
            return result

        def replay(db, actor):
            saved = db.execute("""SELECT r.visit_id,e.actor_id,e.request_hash,e.round_id,e.version
                                   FROM orthopedic_round_events e JOIN orthopedic_rounds r ON r.id=e.round_id
                                   WHERE e.request_id=?""", (request,)).fetchone()
            if saved and tuple(saved)[:3] != (visit, actor["id"], request_hash):
                raise WorkflowError(409, "这次提交编号已使用，请核对原记录。")
            return receipt(saved["round_id"], saved["version"]) if saved else None

        def prepare(db):
            actor, plan, bound, current = self._current(db, token, visit, role)
            saved = replay(db, actor)
            if not saved:
                self._validate(db, actor, plan, bound, current, operation, fields, revision, version)
            return actor, plan, bound, current, saved

        selected = None
        evidence_bound = None
        if operation == "sign" and fields.get("source", "").startswith("DiagnosticReport/"):
            with self.store.tx() as db:
                _, _, evidence_bound, submission, saved = prepare(db)
                if saved:
                    return saved
            if not evidence_bound or submission is None:
                raise WorkflowError(400, "本次预约未绑定医院报告来源。")
            result = self._read_reports(evidence_bound, submission["profile"])
            selected = next((item for item in result["reports"] if item["reference"] == fields["source"]
                             and item["basis"] == fields.get("report_basis")), None)
            if selected is None:
                raise WorkflowError(409, "该院内报告已变更或暂时读不到。请重新核对原报告。")

        with self.store.tx(write=True) as db:
            actor, plan, bound, current, saved = prepare(db)
            if saved:
                return saved
            if operation == "start":
                round_id, number = uuid4().hex, 1
                db.execute("INSERT INTO orthopedic_rounds VALUES (?,?,?)", (round_id, visit, current["sequence"] + 1 if current else 1))
                profile = PROFILES[fields.get("specialty", current["specialty"] if current else LEGACY_SPECIALTY)]
                payload: dict = {"specialty": profile.code, "specialty_version": profile.version,
                                 "intake": {}, "appointment_basis": self._appointment_basis(plan, bound),
                                 "appointment_day": plan["appointment"]}
                if fields.get("new_appointment") == "1":
                    if current is None:
                        raise WorkflowError(409, "请先完成当前接诊，并明确核对下一次预约。")
                    payload["supersedes"] = {"round": current["id"], "version": current["version"]}
            else:
                if current is None:
                    raise WorkflowError(409, "本次接诊状态已更新。请先重新读取。")
                profile = current["profile"]
                round_id, number = current["id"], version + 1
                if operation == "sign":
                    intake = current["intake"]
                    source = fields.get("source")
                    if selected:
                        if evidence_bound != bound:
                            raise WorkflowError(409, "院内来源已更新。请重新核对原报告。")
                        report = {"kind": "hospital", **selected}
                    elif source == "paper" and intake.get("paper_text"):
                        report = {"kind": "paper", "title": intake["paper_title"], "date": intake["paper_date"], "text": intake["paper_text"]}
                    elif source == "none":
                        report = {"kind": "none"}
                    else:
                        raise WorkflowError(400, "请选择已核对的院内报告、纸面原件或未核对报告。")
                    carry = fields.get("carry", "").strip()
                    if carry and intake.get("remember") != "1":
                        raise WorkflowError(409, "患者尚未选择延续本次确认事项。请清空下次带入的文字。")
                    if feedback := fields.get("feedback"):
                        self.transfer.record(db, profile, intake, feedback)
                    floor = db.execute("SELECT coalesce(max(id),0) FROM followup_cadences WHERE visit_id=?", (visit,)).fetchone()[0]
                    payload = {"intake": intake, "signed": {"note": fields["note"].strip(), "carry": carry, "report": report,
                               "appointment": plan["appointment"], "appointment_ref": bound["reference"] if bound else "",
                               "confirmed_appointment_change": self._appointment_changed(current, plan, bound),
                               "intake_version": version, "intake_revision": current["revision"], "cadence_floor": floor,
                               "author": actor["label"], "at": utc_now()}}
                else:
                    intake = {key: fields.get(key, "").strip() for key in PATIENT_FIELDS}
                    supplied = fields.keys() & OBSERVATIONS.keys()
                    if supplied - {field.name for field in profile.fields}:
                        raise WorkflowError(400, "专科记录与本次接诊不符，请重新读取。")
                    intake.update({key: fields[key] for key in supplied if fields[key]})
                    if intake["remember"] not in {"", "1"}:
                        raise WorkflowError(400, "请选择有效的记忆选项。")
                    self._paper_valid(intake, complete=operation == "submit")
                    if operation == "submit" and next_prompt(intake, False):
                        raise WorkflowError(400, "请先补全本次复诊的情况。")
                    if operation == "save" and self.paper_review is not None:
                        shape = _rehearsal_shape(intake)
                        previous_shape = _rehearsal_shape(current["intake"]) if current["operation"] == "save" else None
                        if shape is not None and shape != previous_shape:
                            self.paper_review.record_shape(db, shape)
                    payload = {"intake": intake, "appointment_basis": current.get("appointment_basis", self._appointment_basis(plan, bound)),
                               "appointment_day": current.get("appointment_day", plan["appointment"])}
            db.execute("INSERT INTO orthopedic_round_events VALUES (?,?,?,?,?,?,?,?,?)",
                       (round_id, number, revision, actor["id"], request, request_hash, utc_now(), operation,
                        json.dumps(payload, ensure_ascii=False)))
            self.store._audit(db, actor["id"], visit, "previsit_" + operation)
            return receipt(round_id, number)
