"""Authenticated follow-up preparation for one coordinating team."""

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore, Lock
from typing import TYPE_CHECKING, Literal, TypedDict, cast
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route

from .agent import education_urgent_notice, urgent_notice
from .alignment import FocusProvider
from .alignment_store import AlignmentStore
from .browser_ocr import OCR_ASSETS, browser_ocr_available
from .care import Step
from .clinical_records import RecordKind
from .dialogue import DialogueProvider, validated_dialogue
from .discharge import (
    AppointmentReadUnavailable,
    BoundVisit,
    SelectedAppointmentChanged,
    VisitAuthority,
    VisitChoice,
    VisitSlot,
    appointment_question,
    check_visit_reference,
    hospital_namespace,
    hospital_plan_fields,
    manual_slot,
    offer_visits,
    paper_comparison,
    paper_values,
    phone,
    read_bound_visit,
    read_visit,
)
from .doctor_source_learning import SourceRules
from .education_language import spoken_topics
from .handoff import HospitalReader
from .handoff_review import Planner
from .harness import (
    MAX_QUESTIONS,
    CareHarness,
    EvidenceContext,
    KnowledgeResult,
    contains_source_reference,
)
from .knowledge import (
    RELEASE,
    URGENT_NOTICE,
    URGENT_URL,
    Release,
    candidates,
    compact,
    historical_citation,
)
from .models import EvidenceRanker
from .ocr import IMAGE_TYPES, MAX_IMAGE, LocalOCR, OCRError
from .patient_assist import (
    CALLBACK_HISTORY_HOURS,
    NEXT,
    REPORT_CONTENT,
    REPORT_FOCUS_REFERENCE,
    asks_next_action,
    barrier_question,
    callback_followup_window,
    callback_history_day,
    callback_history_followup,
    callback_history_question,
    callback_question,
    describes_symptom,
    oxygen_question_guard,
    oxygen_symptom_question,
    patient_assist,
    report_question,
    routine_observation_question,
    scheduled_checkin_days,
    scheduled_checkin_question,
    submitted_report_day,
    wound_record_question,
)
from .patient_plan_history import (
    issue_plan_display_proof,
    read_patient_plan_history,
    record_plan_display,
)
from .patient_question_history import read_patient_question_history
from .patient_timeline import PatientTimeline
from .pilot_appointment_notice import AppointmentNotices, NoticeCommand
from .pilot_bedside import BedsideAccess
from .pilot_cadence import SHANGHAI, ContactRequestClosed, FollowupCadence
from .pilot_callback_contacts import CallbackContacts
from .pilot_callback_register import read_callback_register
from .pilot_desk_search import DeskSearch, project_page, search_page
from .pilot_evidence import EvidenceContinuationChanged, EvidenceTarget, PilotEvidence
from .pilot_evidence_planning import EvidencePlanning
from .pilot_handoff_register import read_handoff_register
from .pilot_learning import (
    GuideLearning,
    GuideLearningChanged,
    catalog_expression,
    expression_key,
    match_result,
)
from .pilot_plan_register import read_plan_register
from .pilot_previsit_review import PaperPromptReview
from .pilot_push import DeviceReminders, PushTransport
from .pilot_rebooking import PATIENT_REBOOKING, Rebookings, RebookingSignature
from .pilot_report_drafts import PatientReportDrafts, ReportDraftPayload
from .pilot_shift import read_shift_window
from .pilot_store import (
    CLINICAL_STAFF,
    LIMIT,
    PUBLISHERS,
    SESSION_SECONDS,
    CheckinAssignmentChanged,
    CheckinVersionChanged,
    FollowupUnavailable,
    PaperAppointmentBasis,
    PilotStore,
    RosterPairChanged,
    local_day,
)
from .pilot_summary import HandoffSummaries
from .pilot_summary_archive import HospitalSummaryArchive, SummaryArchives
from .pilot_terminal_gzip import terminal_content_encoding
from .pilot_terminal_poll import TerminalPoll, matches_etag
from .preparation_review import (
    PreparationQuery,
    interpret_preparation,
    interpretation_input,
    record_feedback,
    requested_sources,
    review_preparation,
)
from .previsit import (
    DOCTOR_FIELDS,
    PATIENT_FIELDS,
    IntakePlanner,
    Operation,
    Previsit,
)
from .previsit_profiles import OBSERVATIONS
from .previsit_skill import RELEASED_SKILL, read_previsit_record
from .reply_draft import (
    QuestionAssignmentChanged,
    ReplyDraftChanged,
    ReplyPlan,
    ReplyPlanChanged,
    compose_reply,
    requested_fields,
)
from .server import CSP, WEB, _bounded_body, _fields, _uuid
from .store import WorkflowError, utc_now
from .timeline_progress import TimelineProgress
from .timeline_workspace import TimelineWorkspace
from .voice import MAX_AUDIO, VoiceProvider, read_audio
from .ward_handoff_skill import answer_ward_question

if TYPE_CHECKING:
    from .pilot_passkeys import PasskeyPurpose

PUBLIC_QUESTIONS = {
    "bring-documents": "复诊要带哪些材料？",
    "prepare-questions": "复诊前怎么准备想问的问题？",
    "check-appointment": "复诊预约的时间和地点怎么核对？",
}
READINESS = {
    "summary": re.compile(r"(?:我)?(?:已经|刚刚|刚)?(?:找到|找到了|备好|备好了|准备好|准备好了)(?:了)?出院小结[。！!]?"),
    "medicines": re.compile(r"(?:我)?(?:已经|刚刚|刚)?(?:整理好|整理好了|备好|备好了)(?:目前的)?用药清单[。！!]?"),
    "questions": re.compile(r"(?:我)?(?:已经|刚刚|刚)?(?:写好|写好了|记好|记下了)(?:最想确认的|复诊想问的)(?:问题|事)[。！!]?"),
    "place": re.compile(r"(?:我)?(?:已经|刚刚|刚)?(?:核对了|核对好|确认了|确认好)(?:到诊|复诊|报到)地点[。！!]?"),
}
# Match the whole check-in, including its ending. Other urgent text keeps the existing rule.
CHECKIN_ABSENCE = re.compile(r"今天没(?:有)?(?:出现)?(?:胸闷|胸痛|呼吸困难)[。.]?")
CODE = re.compile(r"[A-Za-z0-9_-]{43}")
PUBLISH = {
    "label": 80, "contact": 240, "instruction": 1000, "provenance": 240, "kind": 48, "appointment": 10,
}
UPDATE = {key: value for key, value in PUBLISH.items() if key != "label"}
REBOOKING_SIGN_FIELDS = {"rebooking": 32, "rebooking_basis": 64, "rebooking_attempt": 32}
ALIGNMENT_FIELDS = {"revision": 7, "title": 100, "date": 10, "transcript": 5000, "request_id": 36}
ALIGNMENT_ACTIONS = {
    "share": {"before": 3, "after": 3, "question": 600, "recipient": 64}, "keep": {"response": 800, "basis": 200},
    "update": {"response": 800, "basis": 200, "appointment": 10, "instruction": 1000},
    "seen": {}, "withdraw": {},
}


class CheckinSubmissionOptions(TypedDict, total=False):
    reply_source: tuple[str, str | None]
    draft_generation: int
    draft_request: str


def _integer(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,7}", text):
        raise WorkflowError(400, "无效的记录版本。")
    return int(text)


def _followup_draft_proof(fields: dict[str, str]) -> str:
    proof = fields.get("draft_basis", "")
    if proof and not re.fullmatch(r"[0-9a-f]{64}", proof):
        raise WorkflowError(400, "拟稿依据有误，请重新拟稿。")
    return proof


def _reply_plan(fields: dict[str, str]) -> ReplyPlan | None:
    revision, stopped, scope = fields["revision"], fields["stopped"], fields["scope"]
    if not revision and not stopped and not scope:
        return None
    if not revision or stopped not in {"0", "1"} or not re.fullmatch(r"[0-9]+:(?:[0-9a-f]{32})?", scope):
        raise WorkflowError(400, "请同时提供随访版次、状态和当前授权。")
    return _integer(revision), stopped == "1", scope


def _followup_draft_response(draft: dict, proof: str) -> JSONResponse:
    if not proof:
        return JSONResponse(draft)
    if draft["basis"] != proof:
        raise ReplyDraftChanged()
    return JSONResponse({"current": True})


class SessionChanged(WorkflowError):
    def __init__(self):
        super().__init__(401, "此页面的登录账号已变更，请在当前账号下重新办理。")


def _propose_check(question: str, template: Step) -> str | None:
    wording = re.sub(r"\s+", "", question)
    return next((item for item, _ in template.checklist if READINESS[item].fullmatch(wording)), None)


GUIDE_NEXT = {
    "choose_topic": "你指的是哪项资料？请补充资料名称或具体问题。",
    "context_stale": "这条资料已过期或有更新。请针对当前资料重新提问。",
    "scope_changed": "原资料可能不适用于这次提到的人。请按实际情况联系随访人员确认。",
    "choose_recipient": "这份近况是你自己的，还是你在帮别人记录？请先说一下记录是谁的。",
    "choose_measurement": "请先核对仪器或报告上的项目名称。可以把完整项目名和读数一起交给随访人员确认。",
    "question_limit": "请把这部分另发一条，方便逐项回答。",
    "review_due": "相关资料正在复核。可以请随访人员确认。",
    "individual_care": "这需要结合你的情况判断。可以请随访人员确认。",
}
GUIDE_CITATION_FIELDS = (
    "title", "summary", "publisher", "source_title", "url", "section", "version", "checked_on", "review_by",
    "credit", "reuse_policy", "archived",
)
GUIDE_REFERENCE_FIELDS = {"evidence_run": 36, "evidence_card": 60}
PATIENT_PLAN_SCOPE = re.compile(r"复诊|预约|报到|出院(?:小结|须知|说明)")
PATIENT_CLAUSE = re.compile(r"[，,；;。\r\n]")
PATIENT_CONDITION = re.compile(r"如果|要是|万一|假如")
PATIENT_PREVISIT_RECALL_SCOPE = re.compile(
    r"(?:请问[，,]?|我想问问?[，,]?)?(?:(?:医生|大夫)(?:上一次|上一回|上次|上回)(?:复诊|接诊|看诊)?"
    r"|(?:上一次|上一回|上次|上回)(?:(?:复诊|接诊|看诊)(?:的?(?:医生|大夫))?|医生|大夫))"
)
PATIENT_PREVISIT_RECALL_REQUEST = re.compile(
    r"(?:(?:有)?(?:说|签署|签|确认|交代|嘱咐|留)(?:了|过)?(?:些|点)?(?:什么|哪些(?:事项)?|啥(?:事)?)"
    r"|怎么(?:说|交代|嘱咐)的?|(?:有)?(?:说|交代|嘱咐|让|叫|要求|提醒)[^，。？！?!]{0,17}"
    r"带(?:什么|哪些(?:东西|资料|材料)?|啥))(?:来着|吗|呢)?"
)
PATIENT_PREVISIT_RECALL_NEGATION = re.compile(r"不是|不想问|不用问|不需要带|不用带|无需带|别带|不要带")
NO_PREVISIT_RECALL = "当前没有可核对的上次复诊确认事项。"
PATIENT_LOCAL_GUIDE_CARDS = {
    "copy-medical-records", "community-followup", "home-bp-recording", "home-glucose-recording", "wound-observation-recording",
    "home-temperature-recording",
    "home-peak-flow-recording", "home-oxygen-recording", "stroke-rehab-log",
    "pending-results", "telehealth-support", "heart-failure-weight",
}


def _guide_citation(card: dict[str, str]) -> dict[str, str]:
    return {"reference": card["id"], **{key: card[key] for key in GUIDE_CITATION_FIELDS if key in card}}


def _current_guide_card(card: dict[str, str]) -> bool:
    current = RELEASE.get(card["id"])
    return bool(current and current.digest == card["digest"] and current.active(local_day()))


def _organize_selected_card(
    engine: CareHarness, context: EvidenceContext, provider: DialogueProvider | None, today: date,
) -> KnowledgeResult:
    # Resolve the same dated citation as a local continuation. Only the selected public card leaves the app.
    result = engine.inquire("这条资料有什么要点？", context, allow_model=False, current=today)
    if result["context_card"] != context.card_id:
        raise WorkflowError(409, GUIDE_NEXT["context_stale"])
    card = result["answers"][0]["citations"][0]
    if provider is None:
        result["dialogue"] = {"provider": "offline", "status": "fallback", "opening": "", "replies": []}
    else:
        result["dialogue"] = validated_dialogue(provider, [{
            "part": 0, "evidence": [{"id": card["id"], "title": card["title"], "summary": card["summary"]}],
            "next_topics": [],
        }], followup=True)
        if not _current_guide_card(card):
            raise WorkflowError(409, GUIDE_NEXT["context_stale"])
    return result


def _patient_guide(result: KnowledgeResult) -> dict:
    """Project saved and immediate answers without exposing retrieval diagnostics."""
    if notice := result["notice"]:
        return {"notice": {"text": notice["text"], "url": notice["url"]}}
    dialogue = result.get("dialogue")
    ordered = {reply["part"]: reply["sources"] for reply in dialogue["replies"]} if dialogue else {}
    answers = []
    for index, answer in enumerate(result["answers"]):
        citations = answer["citations"]
        if source_order := ordered.get(index):
            positions = {source: rank for rank, source in enumerate(source_order)}
            citations = sorted(citations, key=lambda card: positions.get(card["id"], len(positions)))
        presented: dict = {
            "question": answer["question"],
            "citations": [_guide_citation(historical_citation(card)) for card in citations],
        }
        if result.get("source_reference") and dialogue:
            # Retired sources retain citation metadata in an organized reply without its old summary.
            if not citations or not _current_guide_card(citations[0]):
                archived = [card for card in presented["citations"] if card.get("archived")]
                presented.update(citations=archived, next_step=GUIDE_NEXT["context_stale"])
            elif dialogue["status"] == "used":
                presented["organization"] = dialogue["replies"][0]["format"]
                presented["organization_note"] = dialogue["opening"]
            else:
                presented["organization"] = "fallback"
                presented["organization_note"] = "联网整理暂不可用，以下为本机保存的资料摘要。"
        if not citations:
            presented["next_step"] = GUIDE_NEXT.get(answer["reason"], "暂无能回答这个问题的资料。可以请随访人员确认。")
            presented["can_ask_staff"] = answer["decision"] in {"care", "unsupported"}
        answers.append(presented)
    return {"answers": answers, **({"proposed_check": result["proposed_check"]} if "proposed_check" in result else {})}


def _guide_reference(fields: dict[str, str]) -> tuple[str, str] | None:
    run, card = fields["evidence_run"], fields["evidence_card"]
    if not (run or card):
        return None
    if not run or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,59}", card):
        raise WorkflowError(400, "请选择已显示的随访资料继续问。")
    return _uuid(run), card


def _patient_public_guide(question: str, today: date, release: Release, *, reference: bool = False) -> bool:
    plan_intent = appointment_question(question)
    if PATIENT_REBOOKING.search(question) or (PATIENT_PLAN_SCOPE.search(question) and plan_intent == "appointment"):
        return False
    symptom = describes_symptom(question)
    if reference and contains_source_reference(question) and not symptom:
        return True
    eligible = {hit.card.id for hit in candidates(question, release, spoken=True) if hit.specific and hit.card.active(today)}
    if symptom:
        if "wound-observation-recording" in eligible and wound_record_question(question):
            return True
        if "home-temperature-recording" in eligible and routine_observation_question(question, "home-temperature-recording"):
            return True
        if "symptom-log" not in eligible or not routine_observation_question(question, "symptom-log"):
            return False
    elif eligible & PATIENT_LOCAL_GUIDE_CARDS:
        return True
    # These topics also occur in questions about an individual's signed instructions.
    # Require both the released topic and its education intent before taking the public route.
    process_cards = eligible & {"telehealth", "visit-papers", "medication-questions", "symptom-log"}
    if not process_cards:
        return False
    if re.search(r"(?:预约通知|预约单|这次(?:复诊|门诊)|我约的|我的预约|约的时间|"
                 r"(?:医生|大夫|护士)(?:具体)?(?:让|叫|嘱咐|要求)我).{0,18}"
                 r"(?:带哪|带什么|带几|要带|让我带|几点|几号|在哪|什么时候)", question):
        return False
    topics = spoken_topics(compact(question), (), release.wiki.topics)
    return len(topics) == 1 and bool(process_cards.intersection(topics))


def _asks_previsit_recall(question: str) -> bool:
    text = re.sub(r"\s+", "", question).strip("，。？！?!、")
    scope = PATIENT_PREVISIT_RECALL_SCOPE.match(text)
    return (scope is not None and PATIENT_PREVISIT_RECALL_REQUEST.fullmatch(text[scope.end():]) is not None
            and not PATIENT_PREVISIT_RECALL_NEGATION.search(text) and not describes_symptom(question))


def _split_plan_questions(question: str, today: date, release: Release) -> list[str]:
    def plan_intent(text: str) -> str:
        if _asks_previsit_recall(text):
            return "previsit_recall"
        if callback_history_question(text) or callback_history_followup(text):
            return "callback_history"
        if callback_question(text):
            return "callback"
        if asks_next_action(text):
            return "next"
        if scheduled_checkin_question(text):
            return "scheduled_checkin"
        if requested_sources(text) is not None:
            return "preparation_review"
        if not describes_symptom(text) and barrier_question(text):
            return "barrier"
        return appointment_question(text) if PATIENT_PLAN_SCOPE.search(text) and not describes_symptom(text) else ""

    def education_topic(text: str) -> bool:
        return _patient_public_guide(text, today, release)

    parts = [part.strip() for part in re.split(r"(?<=[？?])", question, maxsplit=MAX_QUESTIONS) if part.strip()]
    results = []
    for part in parts:
        start = 0
        boundaries = list(PATIENT_CLAUSE.finditer(part))
        for index, boundary in enumerate(boundaries):
            next_boundary = boundaries[index + 1].start() if index + 1 < len(boundaries) else len(part)
            left = part[start:boundary.start()].strip()
            adjacent = part[boundary.end():next_boundary].strip()
            before, after = plan_intent(left), plan_intent(adjacent)
            symptom = describes_symptom(left)
            if symptom and PATIENT_CONDITION.search(left):
                continue
            history_before = report_question(left) in {"latest", "dated", "draft"}
            history_after = report_question(adjacent) in {"latest", "dated", "draft"}
            if ((symptom and (after or history_after)) or ((before or history_before) and describes_symptom(adjacent))
                    or (before and after and before != after)
                    or (after == "appointment" and not before and education_topic(left))
                    or (before == "appointment" and not after and education_topic(adjacent))
                    or (before in {"callback", "next", "barrier"} and history_after)
                    or (after in {"callback", "next", "barrier"} and history_before)):
                # Keep sentence punctuation in a symptom note, while removing the join to the separate question.
                if boundary[0] == "。":
                    left += boundary[0]
                results.append(left)
                start = boundary.end()
        if remainder := part[start:].strip():
            results.append(remainder)
    return results


REPORT_HELP = {
    "clarify": {"answer": "你想看近况回复，还是随访留言的回复？", "checkin_choice": True},
    "dated": {"answer": "可以说清提交日期，例如「11月29日提交的近况」，也可以在近况记录按提交时间查找。",
              "checkin_archive": True},
    "draft": {"answer": "未提交的近况留在你的填写框。可以返回那里继续核对。", "checkin_archive": True,
              "checkin_draft": True},
}


def _report_memory_reply(memory: dict | None, show_text: bool) -> dict:
    if memory is None:
        message = "这份随访还没有已提交的近况。"
    else:
        message = {
            "recorded": "这条近况已保存在随访服务，等待医护查看。",
            "reviewed": "医护已核对这条近况。",
            "referred": "这条近况已转给负责医生。",
            "replied": "医生已回复这条近况。",
        }[memory["status"]]
        if memory["status"] == "recorded" and memory.get("routine"):
            message = "这次例行签到已记录，尚未由医护人工核对。"
        if memory.get("reply_followup"):
            message = message.replace("这条近况", "这条补充")
        if memory["amendment"]:
            message = "更正后，" + message
    source = "本次随访 · 患者对医生回复的补充" if memory and memory.get("reply_followup") else "本次随访 · 患者提交的近况"
    return {"answer": message, "source": source,
            "checkin_memory": memory, "show_checkin_text": show_text}


def _dated_report_reply(day: date, matches: list[dict], show_text: bool) -> dict:
    fields = {"checkin_day": day.isoformat()}
    if not matches:
        return {**fields, "answer": "这天没有查到已提交的近况。", "checkin_memory": None}
    if len(matches) == 1:
        return {**fields, **_report_memory_reply(matches[0], show_text)}
    return {**fields, "answer": "这天有 " + str(len(matches)) + " 条已提交的近况。请选择要查看的一条。",
            "checkin_options": matches}


def _plan_answer(question: str, state: dict, *, general_preparation: bool = False) -> dict | None:
    if state.get("rebooking") and not describes_symptom(question) and PATIENT_REBOOKING.search(question):
        return {"answer": "可以告诉随访团队你方便到院的时间。新安排确认后会显示在本次复诊里。",
                "rebooking": True}
    if assistance := patient_assist(question, state, local_day()):
        return assistance
    intent = appointment_question(question)
    if not intent or (intent == "preparation" and general_preparation):
        return None
    if intent == "contact":
        answer = "请联系 " + state["coordinator"] + "。" if state["coordinator_active"] else "请查看随访科室的联系方式。"
        return {"answer": answer, "contact": True}
    evidence = {"hospital_appointment": True} if state.get("appointment_status") == "current" else {}
    if intent == "preparation" and state.get("instruction"):
        return {"answer": state["instruction"], "source": state.get("provenance"), **evidence}
    slot = cast(VisitSlot | None, state.get("slot"))
    if slot is not None and intent == "appointment":
        answer = " ".join(item for item in (slot["day"], slot["time"], slot["place"]) if item)
        if not slot["time"] or not slot["place"]:
            answer += "。时间或地点还有信息缺失，请联系随访协调员确认。"
        return {"answer": answer, "source": state.get("provenance"),
                "contact": not slot["time"] or not slot["place"], **evidence}
    return {"answer": "这份安排暂时无法核实。请联系随访协调员确认。", "contact": True}


def _callback_answer(intent: str, state: dict | None) -> dict:
    if intent == "change":
        return {"answer": "请联系随访科室，告诉护士你方便接听的时段。确认后，新回拨时间会显示在回访进展里。",
                "contact": True, "callback_change": True}
    if not state:
        return {"answer": "暂未查到已安排的电话回访。", "callback_status": None, "contact": True}
    at = datetime.fromisoformat(state["at"]).astimezone(SHANGHAI) if state.get("at") else None
    when = f"{at.month}月{at.day}日 {at:%H:%M}（北京时间）" if at else ""
    messages = {
        "planned": f"下次回拨安排 {when}。可以先记下最近的变化和想问的问题。",
        "due": f"已到回拨时间 {when}。随访页暂未记录本次通话结果。",
        "awaiting_result": f"原约回拨 {when}。随访页暂未记录本次通话结果，后续时间待确认。",
        "attempted": f"护士记录未接通 {when}。下一次回拨时间待安排。",
        "reached": "护士已与你通话。后续回访时间待安排。",
        "handoff": "回访待交接，回拨时间待确认。",
    }
    return {"answer": messages.get(state["state"], "待护士回访，电话时间待安排。"),
            "callback_status": state, "contact": True}


def _origin(value: str) -> tuple[str, bool]:
    url = urlsplit(value)
    if (
        url.scheme not in {"https", "http"} or url.username or url.password
        or not url.hostname or url.path or url.query or url.fragment
        or value != f"{url.scheme}://{url.netloc}" or url.netloc != url.netloc.lower()
    ):
        raise ValueError("请设置浏览器可访问的规范站点源。")
    if url.scheme == "http" and url.hostname != "127.0.0.1":
        raise ValueError("非本机地址需要 HTTPS。")
    return url.netloc, url.scheme == "https"


def create_pilot_app(
    path: Path, *, origin: str, dialogue: DialogueProvider | None = None, ocr: LocalOCR | None = None,
    ranker: EvidenceRanker | None = None, focus: FocusProvider | None = None, hospital: HospitalReader | None = None,
    push_transport: PushTransport | None = None, voice: VoiceProvider | None = None,
    enable_his_evidence: bool = False, browser_ocr_assets: Path | None = None, patient_passkeys: bool = False,
    enable_guide_improvements: bool = False, evidence_planning: EvidencePlanning | None = None,
    enable_routine_checkins: bool = False, reply_task_url: str = "",
    summary_archive: HospitalSummaryArchive | None = None,
    previsit_planner: IntakePlanner | None = None, previsit_skill: tuple[str, ...] | None = None,
    terminal_gzip_level: int = 0, doctor_source_names: dict[str, RecordKind] | None = None,
    doctor_source_rules: SourceRules | None = None,
    timeline_planner: Planner | None = None, timeline_progress_url: str = "", timeline_reviewer: Planner | None = None,
    timeline_interpreter: Planner | None = None,
) -> Starlette:
    if not 0 <= terminal_gzip_level <= 9:
        raise ValueError("Invalid terminal gzip level.")
    host, secure = _origin(origin)
    local_ocr = ocr if not secure else None
    if browser_ocr_assets is not None:
        browser_ocr_assets = browser_ocr_assets.resolve()
        if not browser_ocr_available(browser_ocr_assets):
            raise ValueError("浏览器识别资源不完整，请重新准备识别资源。")
    cookie = "__Host-continucare" if secure else "continucare_pilot"
    store = PilotStore(path, enable_routine_checkins=enable_routine_checkins, reply_task_url=reply_task_url)
    bedside = BedsideAccess(store, origin)
    appointment_notices = AppointmentNotices(store)
    passkeys = None
    if patient_passkeys:
        try:
            from .pilot_passkeys import PilotPasskeys
        except ModuleNotFoundError:
            raise ValueError("启用患者通行密钥前，请安装 requirements-v2-passkeys.txt。") from None
        passkeys = PilotPasskeys(store, origin)
    passkey_cookie = "__Host-continucare-verify"
    paper_review = None
    if previsit_skill is None:
        record, paper_fields = read_previsit_record(RELEASED_SKILL)
        paper_review = PaperPromptReview(store, record)
    else:
        paper_fields = previsit_skill
    previsit = Previsit(store, hospital, previsit_planner, paper_fields=paper_fields, paper_review=paper_review)
    cadence = FollowupCadence(store, previsit)
    callback_contacts = CallbackContacts(store)
    report_drafts = PatientReportDrafts(store)
    summaries = HandoffSummaries(store)
    archives = SummaryArchives(store, summary_archive) if summary_archive else None
    rebookings = Rebookings(store)
    evidence = PilotEvidence(store, cadence, hospital, enabled=enable_his_evidence, planning=evidence_planning,
                             source_names=doctor_source_names, source_rules=doctor_source_rules)
    reminders = DeviceReminders(store, push_transport, origin)
    alignment = AlignmentStore(store, focus)
    local = CareHarness(ranker=ranker)
    public = CareHarness(dialogue=dialogue)
    improvements = GuideLearning(store, local) if enable_guide_improvements else None
    local_guide_locks = tuple(Lock() for _ in range(16))
    voice_slot = BoundedSemaphore()
    namespace = hospital_namespace(hospital.base) if hospital else ""
    timeline = TimelineWorkspace(PatientTimeline(store, namespace), TimelineProgress(store, timeline_progress_url),
                                 cadence, previsit, timeline_planner, timeline_reviewer)
    terminal_poll = TerminalPoll(store) if push_transport is None else None

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async def run_schedule():
            while True:
                try:
                    await run_in_threadpool(cadence.tick)
                except sqlite3.Error:
                    logging.getLogger(__name__).exception("Follow-up schedule tick failed")
                await asyncio.sleep(30)

        async def run_reminders():
            while True:
                try:
                    await run_in_threadpool(reminders.dispatch)
                except Exception as problem:  # noqa: BLE001 — isolate a failed scan from the periodic worker.
                    logging.getLogger(__name__).error("Device reminder dispatch interrupted (%s)", type(problem).__name__)
                await asyncio.sleep(5)

        workers = [asyncio.create_task(run_schedule())]
        if push_transport:
            workers.append(asyncio.create_task(run_reminders()))
        try:
            yield
        finally:
            for worker in workers:
                worker.cancel()
            for worker in workers:
                with suppress(asyncio.CancelledError):
                    await worker
            if terminal_poll:
                terminal_poll.close()

    def token(request: Request) -> str:
        value = request.cookies.get(cookie, "")
        if not CODE.fullmatch(value):
            raise WorkflowError(401, "请使用访问码登录。")
        return value

    def conditional_json(payload: dict, condition: str, snapshot: list | None = None) -> Response:
        if snapshot is None:
            response = JSONResponse(payload)
            digest = sha256(response.body).hexdigest()
        else:
            response = None
            digest = sha256(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        tag = f'"{digest}"'
        headers = {"ETag": "W/" + tag}
        if matches_etag(condition, tag):
            return Response(status_code=304, headers=headers)
        if response is None:
            return JSONResponse(payload, headers=headers)
        response.headers.update(headers)
        return response

    async def boundary(request: Request, call_next: RequestResponseEndpoint) -> Response:
        try:
            if request.headers.get("host") != host:
                raise WorkflowError(400, "请通过已配置的地址访问。")
            if request.method == "POST" and request.headers.get("origin") != origin:
                raise WorkflowError(403, "此操作必须在工作区内发起。")
            expected = request.headers.get("x-continu-actor")
            if expected is not None and _uuid(expected) != await run_in_threadpool(store.session_account, token(request)):
                raise SessionChanged()
            response = await call_next(request)
        except WorkflowError as error:
            body = {"error": str(error)}
            if isinstance(error, FollowupUnavailable):
                body["code"] = "followup_unavailable"
            elif isinstance(error, CheckinVersionChanged):
                body["code"] = "checkin_changed"
            elif isinstance(error, CheckinAssignmentChanged):
                body["code"] = "checkin_assignment_changed"
            elif isinstance(error, ReplyDraftChanged):
                body["code"] = "reply_draft_changed"
            elif isinstance(error, QuestionAssignmentChanged):
                body["code"] = "question_assignment_changed"
            elif isinstance(error, ReplyPlanChanged):
                body["code"] = "reply_plan_changed"
            elif isinstance(error, ContactRequestClosed):
                body["code"] = "contact_request_closed"
            elif isinstance(error, EvidenceContinuationChanged):
                body["code"] = "evidence_context_changed"
            elif isinstance(error, GuideLearningChanged):
                body["code"] = "guide_learning_changed"
            elif isinstance(error, SelectedAppointmentChanged):
                body["code"] = "appointment_choice_changed"
            elif isinstance(error, RosterPairChanged):
                body["code"] = "scope_team_changed"
            elif isinstance(error, SessionChanged):
                body["code"] = "session_changed"
            response = JSONResponse(body, status_code=error.status)
        except sqlite3.OperationalError as error:
            if (getattr(error, "sqlite_errorcode", 0) & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            response = JSONResponse(
                {"error": "随访系统正在处理其他操作。请稍后核对本次结果再继续。", "code": "storage_busy"},
                status_code=503,
                headers={"Retry-After": "1"},
            )
        microphone = "(self)" if request.url.path == "/preparation" and voice and voice.ready else "()"
        policy = CSP + "; manifest-src 'self'; worker-src 'self'"
        if microphone == "(self)":
            policy += "; media-src blob:"
        if browser_ocr_assets is not None and request.url.path == "/browser-ocr/worker.min.js":
            assets_origin = origin + "/browser-ocr/"
            policy = f"default-src 'none'; script-src {assets_origin} 'wasm-unsafe-eval'; connect-src {assets_origin}"
        response.headers.update({
            "Cache-Control": "no-store",
            "Content-Security-Policy": policy,
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Permissions-Policy": f"camera=(), microphone={microphone}, geolocation=()",
        })
        if secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    async def index(_request: Request) -> Response:
        return RedirectResponse("/preparation")

    async def comparison(_request: Request) -> Response:
        return FileResponse(WEB / "studio.html")

    async def studio_script(_request: Request) -> Response:
        return FileResponse(WEB / "studio.js", media_type="text/javascript")

    async def studio_styles(_request: Request) -> Response:
        return FileResponse(WEB / "studio.css", media_type="text/css")

    async def preparation(_request: Request) -> Response:
        page = WEB / "pilot.html"
        if push_transport is None and passkeys is None:
            return FileResponse(page)
        options = []
        if push_transport is not None:
            options.append('  <meta name="continu-device-reminders" content="enabled">')
        if passkeys is not None:
            options.append('  <meta name="continu-patient-passkeys" content="enabled">')
        source = await run_in_threadpool(page.read_text, encoding="utf-8")
        return HTMLResponse(source.replace("</head>", "\n".join(options) + "\n</head>"))

    async def script(_request: Request) -> Response:
        return FileResponse(WEB / "pilot.js", media_type="text/javascript")

    async def patient_timeline_script(_request: Request) -> Response:
        return FileResponse(WEB / "patient-timeline.js", media_type="text/javascript")

    async def shared_history_script(_request: Request) -> Response:
        return FileResponse(WEB / "shared-history.js", media_type="text/javascript")

    async def browser_ocr_script(_request: Request) -> Response:
        return FileResponse(WEB / "browser-ocr.js", media_type="text/javascript")

    async def browser_ocr_asset(request: Request) -> Response:
        name = request.path_params["asset"]
        mime = OCR_ASSETS.get(name)
        if browser_ocr_assets is None or mime is None or not (browser_ocr_assets / name).is_file():
            return Response(status_code=404)
        return FileResponse(browser_ocr_assets / name, media_type=mime)

    async def voice_input_script(_request: Request) -> Response:
        return FileResponse(WEB / "voice-input.js", media_type="text/javascript")

    async def signed_audio_script(_request: Request) -> Response:
        return FileResponse(WEB / "signed-reply-audio.js", media_type="text/javascript")

    async def print_followup_script(_request: Request) -> Response:
        return FileResponse(WEB / "print-followup.js", media_type="text/javascript")

    async def voice_capture_script(_request: Request) -> Response:
        return FileResponse(WEB / "voice-capture.js", media_type="text/javascript")

    async def install_manifest(_request: Request) -> Response:
        return FileResponse(WEB / "followup.webmanifest", media_type="application/manifest+json")

    async def followup_worker(_request: Request) -> Response:
        return FileResponse(WEB / "followup-worker.js", media_type="text/javascript")

    async def app_icon(request: Request) -> Response:
        size = request.path_params["size"]
        if size not in {"180", "192", "512"}:
            raise WorkflowError(404, "找不到应用图标。")
        return FileResponse(WEB / f"followup-{size}.png", media_type="image/png")

    async def styles(_request: Request) -> Response:
        return FileResponse(WEB / "styles.css", media_type="text/css")

    async def health(_request: Request) -> Response:
        return JSONResponse({"ready": True})

    async def studio(request: Request) -> Response:
        result = await run_in_threadpool(alignment.overview, token(request))
        return JSONResponse({
            **result, "ocr_ready": bool(local_ocr and local_ocr.ready),
            "urgent": {"text": URGENT_NOTICE, "url": URGENT_URL},
        })

    async def studio_case(request: Request) -> Response:
        return JSONResponse(await run_in_threadpool(
            alignment.read, token(request), _uuid(request.path_params["visit"]),
        ))

    async def compare_sources(request: Request) -> Response:
        fields = await _fields(request, ALIGNMENT_FIELDS, verbatim=("transcript",))
        _integer(fields["revision"])
        result = await run_in_threadpool(
            alignment.prepare, token(request), _uuid(request.path_params["visit"]),
            _uuid(fields.pop("request_id")), fields,
        )
        return JSONResponse({"id": result}, status_code=201)

    async def studio_action(request: Request) -> Response:
        key = token(request)
        visit, draft = (_uuid(request.path_params[part]) for part in ("visit", "draft"))
        operation = request.path_params["operation"]
        contract = ALIGNMENT_ACTIONS.get(operation)
        if contract is None:
            raise WorkflowError(404, "找不到这项操作。")
        fields = await _fields(request, {**contract, "version": 2, "request_id": 36})
        request_id = _uuid(fields.pop("request_id"))
        _integer(fields["version"])
        if operation == "share":
            _integer(fields["before"])
            _integer(fields["after"])
            if notice := urgent_notice(fields["question"]):
                await run_in_threadpool(alignment.read, key, visit)
                return JSONResponse({"notice": notice})
        await run_in_threadpool(alignment.record, key, visit, draft, operation, request_id, fields)
        return JSONResponse({"saved": True})

    async def sign_in(request: Request, *, patient_only: bool = False) -> Response:
        fields = await _fields(request, {"code": 100, "reminder_device": 43}, omittable=("reminder_device",))
        device = fields["reminder_device"]
        if device and not CODE.fullmatch(device):
            raise WorkflowError(400, "设备标识无效。")
        credential = fields["code"]
        if not CODE.fullmatch(credential):
            raise WorkflowError(401, "访问入口已失效。请联系随访协调员。")
        value = await run_in_threadpool(store.login, credential, role="patient" if patient_only else None, reminder_device=device)
        return signed_in(value, await run_in_threadpool(store.session_account, value))

    def signed_in(value: str, account: str) -> Response:
        response = JSONResponse({"signed_in": True, "account": account})
        response.set_cookie(cookie, value, httponly=True, secure=secure, samesite="strict", max_age=SESSION_SECONDS)
        return response

    async def login(request: Request) -> Response:
        return await sign_in(request)

    async def invite(request: Request) -> Response:
        return await sign_in(request, patient_only=True)

    async def bedside_invite(request: Request) -> Response:
        fields = await _fields(request, {"code": 43, "scan": 43, "reminder_device": 43}, omittable=("reminder_device",))
        device = fields["reminder_device"]
        if device and not CODE.fullmatch(device):
            raise WorkflowError(400, "设备标识无效。")
        if not CODE.fullmatch(fields["code"]) or not CODE.fullmatch(fields["scan"]):
            raise WorkflowError(401, "此扫码入口已失效。请让护士重新显示，或使用原邀请链接。")
        session = request.cookies.get(cookie, "")
        value, patient = await run_in_threadpool(
            bedside.redeem, fields["code"], fields["scan"], session if CODE.fullmatch(session) else "", device,
        )
        return signed_in(value, patient)

    async def bedside_code(request: Request) -> Response:
        value = token(request)
        visit = _uuid(request.path_params["visit"])
        fields = await _fields(request, {"revision": 7, "invitation": 36})
        packet = await run_in_threadpool(bedside.image, value, visit, _integer(fields["revision"]),
                                         _uuid(fields["invitation"]))
        return JSONResponse(packet, status_code=201)

    def ceremony_values(request: Request) -> tuple["PasskeyPurpose", str, str]:
        purpose = request.path_params["purpose"]
        if purpose not in ("enroll", "enter"):
            raise WorkflowError(404, "找不到此入口。")
        session = request.cookies.get(cookie, "")
        browser = request.cookies.get(passkey_cookie, "")
        if purpose == "enroll":
            session = token(request)
        return purpose, session if CODE.fullmatch(session) else "", browser if CODE.fullmatch(browser) else ""

    async def passkey_options(request: Request) -> Response:
        if passkeys is None:
            raise WorkflowError(404, "找不到此入口。")
        purpose, session, previous = ceremony_values(request)
        await _fields(request, {})
        browser, options = await run_in_threadpool(passkeys.options, purpose, session, previous)
        response = Response(options, media_type="application/json")
        response.set_cookie(passkey_cookie, browser, httponly=True, secure=True, samesite="strict",
                            max_age=passkeys.challenge_lifetime)
        return response

    async def passkey_finish(request: Request) -> Response:
        if passkeys is None:
            raise WorkflowError(404, "找不到此入口。")
        purpose, session, browser = ceremony_values(request)
        fields = await _fields(request, {"credential": 16000, "reminder_device": 43}, omittable=("reminder_device",))
        device = fields["reminder_device"]
        if device and not CODE.fullmatch(device):
            raise WorkflowError(400, "设备标识无效。")
        entered = await run_in_threadpool(passkeys.finish, purpose, session, browser, fields["credential"], device)
        response = signed_in(*entered) if entered else JSONResponse({"registered": True})
        response.delete_cookie(passkey_cookie, secure=True, httponly=True, samesite="strict")
        return response

    async def passkey_status(request: Request) -> Response:
        if passkeys is None:
            raise WorkflowError(404, "找不到此入口。")
        return JSONResponse(await run_in_threadpool(passkeys.status, token(request)))

    async def passkey_clear(request: Request) -> Response:
        if passkeys is None:
            raise WorkflowError(404, "找不到此入口。")
        await _fields(request, {})
        await run_in_threadpool(passkeys.clear, token(request))
        return JSONResponse({"registered": False})

    async def logout(request: Request) -> Response:
        await _fields(request, {})
        value = request.cookies.get(cookie, "")
        if CODE.fullmatch(value):
            await run_in_threadpool(store.logout, value)
        response = JSONResponse({"signed_in": False})
        response.delete_cookie(cookie, secure=secure, httponly=True, samesite="strict")
        return response

    async def overview(request: Request) -> Response:
        value = token(request)
        result = await run_in_threadpool(store.overview, value)
        actor = cast(dict[str, str], result["actor"])
        patients = await run_in_threadpool(store.hospital_roster, value, namespace) \
            if hospital is not None and actor["role"] in {"coordinator", "doctor"} else []
        payload = {**result, "public_model": bool(dialogue), "ocr_ready": bool(local_ocr and local_ocr.ready),
                   "bedside_qr": bedside.ready and actor["role"] == "nurse",
                   "browser_ocr_ready": browser_ocr_assets is not None and actor["role"] == "patient",
                   "voice_ready": bool(voice and voice.ready and actor["role"] != "terminal"),
                   "previsit_skill_review": bool(paper_review and actor["role"] == "terminal"),
                   "guide_improvements": bool(improvements and actor["role"] == "terminal"),
                   "routine_checkins": enable_routine_checkins and actor["role"] == "doctor",
                   "hospital": hospital is not None, "patients": patients,
                   "nurses": await run_in_threadpool(store.nurses, value) if actor["role"] == "doctor" else [],
                   "urgent": {"text": URGENT_NOTICE, "url": URGENT_URL}}
        if actor["role"] in {"doctor", "nurse"}:
            condition = ",".join(request.headers.getlist("if-none-match"))
            return await run_in_threadpool(conditional_json, payload, condition)
        return JSONResponse(payload)

    async def plan_fields(
        request: Request, contract: dict[str, int], value: str, *, omittable: tuple[str, ...] = (),
    ) -> tuple[dict[str, str], str]:
        role = await run_in_threadpool(store.role, value, PUBLISHERS)
        fields = await _fields(
            request, {**contract, **({"nurse": 36} if role == "doctor" else {})}, omittable=omittable,
        )
        nurse = _uuid(fields.pop("nurse")) if role == "doctor" else ""
        return fields, nurse

    async def publish(request: Request) -> Response:
        value = token(request)
        fields, nurse = await plan_fields(request, {**PUBLISH, "request_id": 36}, value)
        return JSONResponse(
            await run_in_threadpool(store.publish, value, fields, _uuid(fields.pop("request_id")), nurse=nurse),
            status_code=201,
        )

    def projected(
        value: str, visit_id: str, *, local_first: bool = False, record_open: bool = True, history_namespace: str | None = None,
    ) -> dict:
        state = store.detail(value, visit_id, record_open=record_open, history_namespace=history_namespace)
        state["telephone"] = phone(cast(str, state["contact"]))
        revision = cast(int, state["revision"])
        bound = store.hospital_binding(value, visit_id, revision)
        if bound:
            state["hospital_bound"] = True
        if state["stopped"]:
            return state
        if bound and bound.get("stopped"):
            return {**store.detail(value, visit_id, record_open=record_open), "hospital_bound": True,
                    "telephone": state["telephone"]}
        if bound is None:
            state["slot"] = manual_slot(cast(str, state["appointment"]), cast(str, state["instruction"]))
            state["appointment_status"] = "staff"
            return state
        status = "unavailable"
        if local_first and bound.get("granted") and hospital and bound["namespace"] == namespace:
            status = "checking"
        elif bound.get("granted") and hospital and bound["namespace"] == namespace:
            interrupted = False
            try:
                latest = read_bound_visit(hospital, bound)
                status = "current" if latest["fingerprint"] == bound["fingerprint"] else "changed"
            except WorkflowError as problem:
                status = "changed" if problem.status == 409 else "unavailable"
                interrupted = isinstance(problem, AppointmentReadUnavailable) and problem.state == "offline"
            # Permissions or the plan might have changed while reading the hospital.
            after = store.hospital_binding(value, visit_id, revision)
            if after and after.get("stopped"):
                latest_state = store.detail(value, visit_id, record_open=record_open)
                return {**latest_state, "hospital_bound": True, "telephone": phone(cast(str, latest_state["contact"]))}
            if not after or not after.get("granted"):
                status = "unavailable"
            elif interrupted and "invitation_at" in state:
                state["appointment_read_interrupted"] = True
        state["appointment_status"] = status
        if status == "current":
            state["slot"], state["checked_at"] = bound["slot"], utc_now()
        else:
            # Keep questions and the care team's replies available while appointment details are unverified.
            for field in ("appointment", "instruction", "provenance"):
                state.pop(field, None)
            state["review_options"] = []
        return state

    async def detail(request: Request) -> Response:
        value = token(request)
        visit_id = _uuid(request.path_params["visit"])
        view = request.headers.get("x-continu-view")
        patient = view in {"patient-opening", "patient-current-plan"} and (
            await run_in_threadpool(store.role, value, ("patient", *CLINICAL_STAFF, "terminal")) == "patient"
        )
        local_first = patient and view == "patient-opening"
        state = await run_in_threadpool(
            projected, value, visit_id, local_first=local_first, history_namespace=namespace if patient else None,
        )
        if patient and state.get("appointment_status") in {"staff", "current"}:
            state.update(await run_in_threadpool(
                issue_plan_display_proof, store, value, visit_id, state["revision"], namespace,
            ))
        if "guide" in state:
            state["guide"] = [
                {**entry, "result": _patient_guide(entry["result"])} for entry in cast(list[dict], state["guide"])
            ]
        return JSONResponse(state)

    async def write_appointment_notice(request: Request) -> Response:
        value, visit_id = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(request, {"revision": 7, "assignment": 64, "cycle": 36, "action": 10,
                                         "source": 8, "request_id": 36}, omittable=("cycle", "source"))
        action, source = fields["action"], fields["source"]
        if (action not in {"open", "unreached", "informed", "stopped"} or (action == "open") == bool(fields["cycle"])
                or (source not in {"current", "staff"} if action == "informed" else bool(source))):
            raise WorkflowError(400, "请选择有效的复诊补告知操作。")
        command = NoticeCommand(_integer(fields["revision"]), fields["assignment"],
                                _uuid(fields["cycle"]) if fields["cycle"] else "",
                                action, source, _uuid(fields["request_id"]))

        def record() -> dict:
            if saved := appointment_notices.replay(value, visit_id, command):
                return saved
            if action != "informed":
                return appointment_notices.record(value, visit_id, command)
            current = projected(value, visit_id, record_open=False)
            slot = current.get("slot")
            if (current["revision"] != command.revision or current["stopped"]
                    or current.get("appointment_status") != source or not isinstance(slot, dict)
                    or not all(slot.get(part) for part in ("day", "time", "place"))):
                raise WorkflowError(409, "复诊安排需要重新核对，待补告知仍保留。")
            checked = cast(str | None, current.get("checked_at")) or utc_now()
            return appointment_notices.record(value, visit_id, command, checked_at=checked)

        return JSONResponse(await run_in_threadpool(record))

    async def patient_appointment(request: Request) -> Response:
        value, visit_id = token(request), _uuid(request.path_params["visit"])
        revision = _integer(request.query_params.get("revision", ""))

        def verify() -> dict:
            store.require_patient(value, visit_id, revision)
            state = projected(value, visit_id, record_open=False)
            if state["revision"] != revision or state["stopped"]:
                raise WorkflowError(409, "随访安排已更新，请重新打开。")
            status = state["appointment_status"]
            signed_slot = state["slot"] if status == "staff" and state["slot"].get("place") else None
            result = {"id": visit_id, "revision": revision, "appointment_status": status,
                      "checked_at": utc_now() if signed_slot else state.get("checked_at")}
            if signed_slot:
                result["signed_slot"] = signed_slot
            if status == "current":
                result["verified_plan"] = {key: state[key] for key in ("slot", "instruction", "provenance", "review_options")}
                result["verified_plan"].update(issue_plan_display_proof(store, value, visit_id, revision, namespace))
            return result

        return JSONResponse(await run_in_threadpool(verify))

    async def patient_plan_history(request: Request) -> Response:
        value, visit_id = token(request), _uuid(request.path_params["visit"])
        if request.method == "POST":
            fields = await _fields(request, {"revision": 7, "proof": 64})
            await run_in_threadpool(
                record_plan_display, store, value, visit_id, _integer(fields["revision"]), fields["proof"], namespace,
            )
            return Response(status_code=204)
        result = await run_in_threadpool(
            read_patient_plan_history, store, value, visit_id, _integer(request.query_params.get("revision", "")), namespace,
        )
        return JSONResponse(result)

    async def patient_contact_phone(request: Request) -> Response:
        result = await run_in_threadpool(
            store.patient_contact_phone, token(request), _uuid(request.path_params["visit"]),
            _integer(request.query_params.get("revision", "")),
        )
        return JSONResponse(result)

    async def patient_callback_contact(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        if request.method == "GET":
            return JSONResponse(await run_in_threadpool(callback_contacts.settings, value, visit))
        fields = await _fields(request, {"revision": 7, "generation": 7, "request_id": 36, "action": 6,
                                         "number": 30, "consent": 1}, omittable=("number", "consent"))
        return JSONResponse(await run_in_threadpool(
            callback_contacts.write, value, visit, _integer(fields["revision"]), _integer(fields["generation"]),
            _uuid(fields["request_id"]), action=fields["action"], value=fields["number"], consent=fields["consent"],
        ))

    async def nurse_callback_phone(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "task": 36, "basis": 64, "assignment": 64})
        if not re.fullmatch(r"[a-f0-9]{64}", fields["basis"]) or not re.fullmatch(r"[0-9]{1,19}:(?:[a-f0-9]{32})?", fields["assignment"]):
            raise WorkflowError(400, "请选择当前回访待办。")
        number = await run_in_threadpool(
            cadence.open_callback_number, token(request), _uuid(request.path_params["visit"]),
            _integer(fields["revision"]), _uuid(fields["task"]), fields["basis"], fields["assignment"],
        )
        return JSONResponse({"telephone": number})

    def hospital_snapshot(
        value: str, subject: str, *, existing_plan: bool = False, reference: str = "",
        pinned: bool = True,
    ) -> VisitAuthority:
        if hospital is None:
            raise WorkflowError(503, "医院接口暂未配置。")
        store.hospital_patient(value, namespace, subject)
        result = read_visit(hospital, subject, existing_plan=existing_plan, reference=reference, pinned=pinned)
        store.hospital_patient(value, namespace, subject)
        return result

    async def roster(request: Request) -> Response:
        return JSONResponse({"patients": await run_in_threadpool(store.hospital_roster, token(request), namespace)})

    def hospital_choices(
        value: str, subject: str, *, preferred: str = "", reference: str = "",
    ) -> tuple[VisitAuthority | None, list[VisitChoice]]:
        if hospital is None:
            raise WorkflowError(503, "医院接口暂未配置。")
        store.hospital_patient(value, namespace, subject)
        result = offer_visits(hospital, subject, preferred=preferred, reference=reference)
        store.hospital_patient(value, namespace, subject)
        return result

    def visit_preview(
        source: VisitAuthority | None, choices: list[VisitChoice] | None = None, bound: BoundVisit | None = None,
    ) -> dict:
        result: dict = {}
        if source:
            result.update({key: source[key] for key in ("slot", "reference", "fingerprint")})
        if choices is not None:
            result["choices"] = choices
        if bound is not None:
            changed = source is not None and source["reference"] != bound["reference"]
            result["reference_changed"] = changed
            if changed or choices is not None:
                result.update({"previous_reference": bound["reference"], "previous_slot": bound["slot"]})
        return result

    def choice_requested(fields: dict[str, str]) -> bool:
        if fields["choose"] not in {"", "1"} or fields["reference"] and fields["choose"] != "1":
            raise WorkflowError(400, "院内预约选择有误。请重新读取。")
        check_visit_reference(fields["reference"])
        return fields["choose"] == "1"

    async def hospital_preview(request: Request) -> Response:
        fields = await _fields(request, {"subject": 64, "choose": 1, "reference": 76},
                               omittable=("choose", "reference"))
        if choice_requested(fields):
            source, choices = await run_in_threadpool(
                hospital_choices, token(request), fields["subject"], reference=fields["reference"],
            )
            return JSONResponse(visit_preview(source, choices))
        source = await run_in_threadpool(hospital_snapshot, token(request), fields["subject"])
        return JSONResponse(visit_preview(source))

    async def hospital_publish(request: Request) -> Response:
        value = token(request)
        fields, nurse = await plan_fields(request, {
            "subject": 64, "fingerprint": 64, "instruction": 1000, "contact": 240, "kind": 48, "request_id": 36,
            "reference": 76,
        }, value, omittable=("reference",))
        subject, expected = fields.pop("subject"), fields.pop("fingerprint")
        reference = fields.pop("reference")
        check_visit_reference(reference)
        request_id = _uuid(fields.pop("request_id"))

        def receipt():
            return store.hospital_publish_receipt(
                value, request_id, namespace, subject, expected, fields, nurse=nurse, reference=reference,
            )

        def issue():
            if saved := receipt():
                return saved
            try:
                source = hospital_snapshot(value, subject, reference=reference)
                if source["fingerprint"] != expected:
                    if reference:
                        raise SelectedAppointmentChanged()
                    raise WorkflowError(409, "复诊安排刚有变化，请重新读取后签发。")
                return store.publish(value, hospital_plan_fields(fields, source), request_id, source, nurse=nurse)
            except WorkflowError:
                # A concurrent request may have signed successfully while we read the hospital.
                if saved := receipt():
                    return saved
                raise

        return JSONResponse(await run_in_threadpool(issue), status_code=201)

    def authorized_hospital_binding(value: str, visit_id: str, revision: int) -> BoundVisit:
        store.role(value, PUBLISHERS)
        bound = store.hospital_binding(value, visit_id, revision)
        if not bound or not bound.get("granted") or bound["namespace"] != namespace:
            raise WorkflowError(409, "此计划的院内来源无法核实。")
        return bound

    def verify_hospital_binding(value: str, visit_id: str, revision: int, bound: BoundVisit) -> None:
        if store.hospital_binding(value, visit_id, revision) != bound:
            raise WorkflowError(409, "计划已更新。请重新打开。")

    def read_bound_hospital(
        value: str, visit_id: str, revision: int, *, reference: str = "",
    ) -> tuple[BoundVisit, VisitAuthority]:
        bound = authorized_hospital_binding(value, visit_id, revision)
        selected = reference or (bound["reference"] if bound.get("pinned") else "")
        current = hospital_snapshot(value, bound["subject"], existing_plan=True, reference=selected)
        verify_hospital_binding(value, visit_id, revision, bound)
        return bound, current

    async def preview_refresh(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "choose": 1, "reference": 76},
                               omittable=("choose", "reference"))
        value, visit_id, revision = token(request), _uuid(request.path_params["visit"]), _integer(fields["revision"])
        if choice_requested(fields):
            def preview() -> dict:
                bound = authorized_hospital_binding(value, visit_id, revision)
                source, choices = hospital_choices(
                    value, bound["subject"], preferred=bound["reference"], reference=fields["reference"],
                )
                verify_hospital_binding(value, visit_id, revision, bound)
                return visit_preview(source, choices, bound)

            return JSONResponse(await run_in_threadpool(preview))
        bound, source = await run_in_threadpool(read_bound_hospital, value, visit_id, revision)
        return JSONResponse(visit_preview(source, bound=bound))

    def signing_context(fields: dict[str, str]) -> RebookingSignature | None:
        intent = RebookingSignature.from_fields(fields)
        for key in REBOOKING_SIGN_FIELDS:
            fields.pop(key)
        return intent

    def sign_plan(value: str, visit: str, intent: RebookingSignature | None, sign: Callable[[], dict | None]) -> dict:
        if not intent:
            sign()
            return {"saved": True}
        if saved := rebookings.signature_receipt(value, visit, intent):
            return {"saved": True, "rebooking": saved}
        try:
            saved = sign()
        except WorkflowError:
            if not (saved := rebookings.signature_receipt(value, visit, intent)):
                raise
        return {"saved": True, "rebooking": saved}

    async def refresh_hospital(request: Request) -> Response:
        value, visit_id = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(
            request, {"revision": 7, "instruction": 1000, "contact": 240, "kind": 48, "fingerprint": 64,
                      "was_withdrawn": 1, "confirmed_reference": 76, "recovery_basis": 64, "reference": 76,
                      **REBOOKING_SIGN_FIELDS},
            omittable=("was_withdrawn", "confirmed_reference", "recovery_basis", "reference", *REBOOKING_SIGN_FIELDS),
        )
        if not fields["reference"]:
            fields.pop("reference")
        intent = signing_context(fields)
        revision = _integer(fields.pop("revision"))
        expected = fields.pop("fingerprint")
        reference = fields.pop("reference", "")
        check_visit_reference(reference)
        confirmed_reference = fields.pop("confirmed_reference")
        recovery_basis = fields.pop("recovery_basis")
        was_withdrawn = fields.pop("was_withdrawn") or "0"
        if was_withdrawn not in {"0", "1"}:
            raise WorkflowError(400, "计划状态有误。请重新打开。")

        def refresh():
            bound, source = read_bound_hospital(value, visit_id, revision, reference=reference)
            if source["fingerprint"] != expected:
                if reference:
                    raise SelectedAppointmentChanged()
                raise WorkflowError(409, "复诊安排刚有变化，请重新读取后签发。")
            if source["reference"] != bound["reference"] and confirmed_reference != source["reference"]:
                raise WorkflowError(409, "请核对新预约编号属于本次随访，再确认签发。")
            plan = hospital_plan_fields(fields, source)
            if intent:
                return store.replace(value, visit_id, revision, was_withdrawn == "1", plan, source,
                                     recovery_basis=recovery_basis, rebooking=intent)
            return store.replace(value, visit_id, revision, was_withdrawn == "1", plan, source, recovery_basis=recovery_basis)

        return JSONResponse(await run_in_threadpool(sign_plan, value, visit_id, intent, refresh))

    async def compare_paper(request: Request) -> Response:
        value, visit_id = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(request, {"revision": 7, "day": 10, "time": 5, "place": 160},
                               optional=("day", "time", "place"))
        revision = _integer(fields["revision"])
        paper = paper_values(fields)

        def verified(basis: PaperAppointmentBasis, slot: VisitSlot, source: str) -> dict:
            return {**paper_comparison(paper, slot, source), "verified_plan": {
                "slot": slot, "instruction": basis["instruction"], "provenance": basis["provenance"],
                "review_options": basis["review_options"],
                **issue_plan_display_proof(store, value, visit_id, revision, namespace),
            }}

        def compare() -> dict:
            basis = store.paper_appointment_basis(value, visit_id, revision)
            if slot := basis["slot"]:
                return verified(basis, slot, "signed")
            bound = basis["bound"]
            status = "unavailable"
            if bound and bound.get("granted") and hospital and bound["namespace"] == namespace:
                try:
                    current = read_bound_visit(hospital, bound)
                    status = "current" if current["fingerprint"] == bound["fingerprint"] else "changed"
                except WorkflowError as problem:
                    status = "changed" if problem.status == 409 else "unavailable"
                final = store.paper_appointment_basis(value, visit_id, revision)
                if final["bound"] != bound:
                    status = "unavailable"
                if status == "current":
                    return verified(final, bound["slot"], "hospital")
            return {**paper_comparison(paper, None, None), "appointment_status": status}

        return JSONResponse(await run_in_threadpool(compare))

    async def ask_plan(request: Request) -> Response:
        value, visit_id = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(
            request, {"question": 800, "revision": 7, "symptom_context": 800, "report_context": 36,
                      "report_focus": 36, "preparation_retry": 144, "callback_context_day": 10, "callback_context_period": 9, **GUIDE_REFERENCE_FIELDS},
            omittable=("symptom_context", "report_context", "report_focus", "preparation_retry", "callback_context_day",
                       "callback_context_period", *GUIDE_REFERENCE_FIELDS),
        )
        question, revision = fields["question"], _integer(fields["revision"])
        previous = fields["symptom_context"]
        report_id = _uuid(fields["report_context"]) if fields["report_context"] else ""
        report_focus = _uuid(fields["report_focus"]) if fields["report_focus"] else ""
        reference = _guide_reference(fields)

        def answer(allow_review: bool = True) -> dict:
            template = store.require_patient(value, visit_id, revision)
            notice = (urgent_notice(question) or urgent_notice(previous)) if previous else education_urgent_notice(question)
            if notice:
                return {"notice": notice}
            oxygen_symptom = oxygen_symptom_question(question)
            if improvements and not previous and not oxygen_symptom and catalog_expression(question):
                return {"answer": None}
            if previous or oxygen_symptom:
                if previous and not (describes_symptom(previous) or oxygen_symptom_question(previous)):
                    raise WorkflowError(400, "请从要补充的症状答复打开。")
                report = previous or question
                if previous and question not in previous.split("\n\n"):
                    report += "\n\n" + question
                if notice := urgent_notice(report):
                    return {"notice": notice}
                if len(report) > 800:
                    raise WorkflowError(400, "已整理的原话太长，请缩短这次补充。")
                state = store.detail(value, visit_id)
                if state["revision"] != revision or state["stopped"]:
                    raise WorkflowError(409, "计划已更新或已撤下。请重新打开。")
                return patient_assist(report, state, local_day()) or {"answer": None}
            if oxygen_question_guard(question):
                return {"answer": None}
            today = local_day()
            parts = _split_plan_questions(question, today, local.release)
            report_queries: dict[int, str | date] = {}
            results: dict[int, dict | None] = {}
            callback_intents: dict[int, str] = {}
            callback_history: dict[int, tuple[date, str]] = {}
            scheduled_intents: dict[int, tuple[date, ...]] = {}
            next_questions: list[int] = []
            active_report: str | date | None = report_id or None
            focused_report = report_focus
            for i, part in enumerate(parts[:MAX_QUESTIONS]):
                if _asks_previsit_recall(part):
                    results[i] = {"answer": NO_PREVISIT_RECALL, "previsit_memory": None}
                    continue
                if wording := callback_history_question(part):
                    if window := callback_history_day(wording, today):
                        callback_history[i] = window
                    else:
                        results[i] = {"answer": "请说清要查哪一天或哪个时段，例如「昨天下午护士打过电话吗」。"}
                    continue
                if relative_window := callback_history_followup(part):
                    window = callback_followup_window(
                        fields["callback_context_day"], fields["callback_context_period"], relative_window, today,
                    )
                    if window:
                        callback_history[i] = window
                    else:
                        results[i] = {"answer": "你想查哪一天的回访？可以说日期，或说「昨晚护士打过电话吗」。"}
                    continue
                if intent := callback_question(part):
                    callback_intents[i] = intent
                    continue
                if asks_next_action(part):
                    next_questions.append(i)
                    continue
                if wording := scheduled_checkin_question(part):
                    scheduled_intents[i] = scheduled_checkin_days(wording, today)
                    continue
                explicit_focus = focused_report if REPORT_FOCUS_REFERENCE.search(part) else ""
                scope = report_question(part, continuing=active_report is not None or bool(explicit_focus))
                if scope == "dated":
                    active_report = submitted_report_day(part, today)
                    focused_report = ""
                    if active_report is not None:
                        report_queries[i] = active_report
                    else:
                        results[i] = REPORT_HELP[scope]
                elif scope in REPORT_HELP:
                    if scope == "draft":
                        active_report, focused_report = None, ""
                    results[i] = REPORT_HELP[scope]
                elif scope:
                    if scope == "latest":
                        active_report = ""
                        focused_report = ""
                    if active_report is None and explicit_focus:
                        active_report = explicit_focus
                    if active_report is not None:
                        report_queries[i] = active_report
            # Preserve specific lookups. A broader request may include recent reports,
            # but should not replace a separate question, a dated report or a follow-up.
            sources = requested_sources(question)
            if (allow_review and len(parts) <= MAX_QUESTIONS
                    and not (callback_history or callback_intents or scheduled_intents or next_questions)
                    and all(reply is REPORT_HELP["clarify"] for reply in results.values())
                    and all(ref == "" and sources is not None and "reports" in sources and requested_sources(parts[i]) is not None
                            for i, ref in report_queries.items())
                    and not (reference and contains_source_reference(question))
                    and not (describes_symptom(question) or barrier_question(question))):
                if timeline_interpreter and (rows := interpretation_input(question, recognized=sources is not None)):
                    return {"interpret": rows, "sources": sources}
                if sources is not None:
                    return {"review": PreparationQuery(sources, fields["preparation_retry"])}
            show_text = {ref for i, ref in report_queries.items() if REPORT_CONTENT.search(parts[i])}
            if report_queries:
                references = tuple(dict.fromkeys(report_queries.values()))
                saved = store.checkin_memories(value, visit_id, revision, references)
                shown = set()
                for i, ref in report_queries.items():
                    found = saved[ref]
                    if ref in shown:
                        results[i] = None
                    elif isinstance(ref, date):
                        results[i] = _dated_report_reply(ref, cast(list[dict], found), ref in show_text)
                    else:
                        results[i] = _report_memory_reply(cast(dict | None, found), ref in show_text)
                    shown.add(ref)
            if scheduled_intents:
                dates = tuple(dict.fromkeys(day for days in scheduled_intents.values() for day in days))
                by_day = {item["day"]: item for item in cadence.patient_checkin_days(value, visit_id, revision, dates)}
                for i, days in scheduled_intents.items():
                    results[i] = {
                        "answer": "按北京时间核对这次随访的签到记录。", "source": "本次随访 · 医生签署的签到安排",
                        "scheduled_checkin_days": [by_day[day.isoformat()] for day in days],
                    } if days else {"answer": "请选择今天或已经过去的明确日期，例如「昨天和今天都签到了吗」。"}
            callback = None
            if next_questions:
                action, callback = cadence.patient_agenda(value, visit_id, revision)
                if action and action.get("notice"):
                    return {**action, "today_action": True}
                if action:
                    for i in next_questions:
                        results[i] = {**action, "today_action": True}
            if callback_intents:
                if not next_questions and "status" in callback_intents.values():
                    callback = cadence.patient_callback(value, visit_id, revision)
                results.update({i: _callback_answer(intent, callback) for i, intent in callback_intents.items()})
            if callback_history:
                windows = tuple(dict.fromkeys(callback_history.values()))
                histories = cadence.patient_callback_history(value, visit_id, revision, windows)
                for i, window in callback_history.items():
                    day, period = window
                    attempts = histories[window]
                    results[i] = {
                        "answer": "该时段登记的回访结果。" if attempts else "该时段未查到回访结果登记。",
                        "source": "本次随访 · 护士登记",
                        "callback_history": {"day": day.isoformat(), "period": period, "attempts": attempts,
                                             **({"hours": CALLBACK_HISTORY_HOURS[period]} if period != "day" else {})},
                    }

            def include_previsit_memory(result: dict) -> dict:
                pending = [reply for reply in result.get("replies", [result]) if "previsit_memory" in reply]
                if not pending:
                    return result
                previous = previsit.recall(value, visit_id, revision)
                for reply in pending:
                    if not previous:
                        reply.pop("previsit_memory")
                        continue
                    reply["answer"] = previous["text"]
                    reply["previsit_memory"] = {key: item for key, item in previous.items() if key != "text"}
                    reply["source"] = " · ".join((
                        "上次复诊确认的事项", previous["appointment"], previous["specialty_label"], previous["author"],
                    ))
                return result

            if results and len(results) == len(parts):
                if len(facts := [value for value in results.values() if value]) == 1:
                    return include_previsit_memory(facts[0])
                return include_previsit_memory({
                    "replies": [{"question": parts[i], **result} for i, result in sorted(results.items()) if result]
                })
            if _propose_check(question, template) is not None:
                return {"answer": None}
            guide_only = {
                i for i, part in enumerate(parts[:MAX_QUESTIONS])
                if i not in results and _patient_public_guide(part, today, local.release, reference=bool(reference))
            }
            needs_appointment = any(
                i not in results and i not in guide_only and not describes_symptom(part)
                and not PATIENT_REBOOKING.search(part)
                and (i in next_questions or bool(NEXT.search(part)) or appointment_question(part) in {"appointment", "preparation"})
                for i, part in enumerate(parts[:MAX_QUESTIONS])
            )
            state = projected(value, visit_id) if needs_appointment else store.detail(value, visit_id)
            if state["revision"] != revision or state["stopped"]:
                raise WorkflowError(409, "计划已更新或已撤下。请重新打开。")
            status = state.get("appointment_status")
            appointment = {"appointment_status": status} if status in {"changed", "unavailable"} else {}
            if len(parts) <= 1:
                personal = None if guide_only else _plan_answer("今天先做什么" if next_questions else question, state)
                return {**(personal or {"answer": None}), **appointment}

            remote_visit = local.release.get("telehealth")
            specific = [results[i] if i in results else None if i in guide_only else _plan_answer(
                "今天先做什么" if i in next_questions else part, state,
                general_preparation=bool(remote_visit and any(term in part for term in remote_visit.terms)),
            ) for i, part in enumerate(parts[:MAX_QUESTIONS])]
            if not any(specific):
                return {"answer": None, **appointment}
            context = (
                store.guide_source_context(value, visit_id, revision, reference)
                if reference and contains_source_reference(question) else None
            )
            if context and context.guide_improvement and improvements is None:
                raise GuideLearningChanged()
            reference_scope = local.release.topic_context(question) if context else ()
            replies = []
            continued_cards = []
            for i, (part, personal) in enumerate(zip(parts, specific, strict=False)):
                if i in results and personal is None:
                    continue
                if personal:
                    replies.append({"question": part, **personal})
                else:
                    result = local.inquire(part, context, allow_model=False, current=local_day(), reference_scope=reference_scope)
                    if context and contains_source_reference(part):
                        continued_cards.append(result["context_card"])
                    resolved = _patient_guide(result)
                    if "notice" in resolved:
                        return resolved
                    replies.extend(resolved["answers"])
            if len(parts) > MAX_QUESTIONS:
                replies.append({"question": " ".join(parts[MAX_QUESTIONS:]), "next_step": GUIDE_NEXT["question_limit"]})
            store.require_patient(value, visit_id, revision)
            if context and context.guide_improvement and reference:
                store.guide_source_context(value, visit_id, revision, reference)
            if status == "current":
                binding = store.hospital_binding(value, visit_id, revision)
                if not binding or not binding.get("granted") or binding.get("stopped"):
                    raise WorkflowError(409, "院内预约需要重新核对。请更新计划后再提问。")
            response = {"replies": replies, **appointment}
            visible_cards = {card["reference"] for reply in replies for card in reply.get("citations", ())}
            if context and continued_cards and set(continued_cards) == visible_cards == {context.card_id}:
                response["continued_reference"] = context.card_id
            return include_previsit_memory(response)

        result = await run_in_threadpool(answer)
        if "interpret" in result and timeline_interpreter:
            interpretation = await interpret_preparation(
                timeline, timeline_interpreter, question, result["interpret"], result["sources"], fields["preparation_retry"],
            )
            # Returning to the ordinary plan path rechecks patient access after the model call.
            result = {"review": interpretation} if interpretation else await run_in_threadpool(answer, False)
        if "review" in result:
            query = result["review"]
            result = await review_preparation(
                timeline, value, visit_id, revision, question, query.required, query.retry, query.intent, query.deadline,
            )
        elif fields["preparation_retry"] and "notice" not in result:
            raise WorkflowError(409, "请重新提问，再选择补查。")
        return JSONResponse(result)

    async def revise(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(request, {**UPDATE, "revision": 7, "was_withdrawn": 1, "recovery_basis": 64,
                                         **REBOOKING_SIGN_FIELDS}, omittable=("recovery_basis", *REBOOKING_SIGN_FIELDS))
        intent = signing_context(fields)
        revision = _integer(fields.pop("revision"))
        was_withdrawn = fields.pop("was_withdrawn")
        recovery_basis = fields.pop("recovery_basis")
        if was_withdrawn not in {"0", "1"}:
            raise WorkflowError(400, "无效的计划状态。")

        def update():
            if intent:
                return store.replace(value, visit, revision, was_withdrawn == "1", fields,
                                     recovery_basis=recovery_basis, rebooking=intent)
            return store.replace(value, visit, revision, was_withdrawn == "1", fields, recovery_basis=recovery_basis)

        return JSONResponse(await run_in_threadpool(sign_plan, value, visit, intent, update))

    async def rebook(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "request_id": 36, "availability": 180, "reason": 280},
                               omittable=("availability", "reason"))
        receipt = await run_in_threadpool(
            rebookings.submit, token(request), _uuid(request.path_params["visit"]), _uuid(fields["request_id"]),
            _integer(fields["revision"]), fields["availability"], fields["reason"],
        )
        return JSONResponse(receipt, status_code=201)

    async def manage_rebooking(request: Request) -> Response:
        fields = await _fields(request, {"request": 36, "action": 12, "attempt": 36, "basis": 64, "note": 280},
                               omittable=("note",))
        receipt = await run_in_threadpool(
            rebookings.act, token(request), _uuid(request.path_params["visit"]), _uuid(fields["request"]),
            fields["action"], _uuid(fields["attempt"]), fields["basis"], fields["note"],
        )
        return JSONResponse(receipt)

    async def withdraw(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(request, {"revision": 7})
        await run_in_threadpool(store.withdraw, value, visit, _integer(fields["revision"]))
        return JSONResponse({"saved": True})

    async def reissue(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        await _fields(request, {})
        return JSONResponse({"access_code": await run_in_threadpool(store.reissue, value, visit)})

    async def nurse_invite(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        await run_in_threadpool(store.role, value, "nurse")
        fields = await _fields(request, {"revision": 7, "request_id": 36, "first_only": 1}, omittable=("first_only",))
        revision = _integer(fields["revision"])
        if fields["first_only"] not in {"", "1"}:
            raise WorkflowError(400, "请选择有效的随访入口方式。")
        first_only = fields["first_only"] == "1"
        state = await run_in_threadpool(projected, value, visit)
        if state["revision"] != revision or state["stopped"]:
            raise WorkflowError(409, "请先由医生确认当前安排，再生成患者入口。")
        verified = state.get("appointment_status") in {"current", "staff"}
        continued = first_only and bool(state.get("appointment_read_interrupted"))
        code = await run_in_threadpool(store.release_invitation, value, visit, revision, _uuid(fields["request_id"]),
                                       first_only=first_only, can_issue=verified or continued)
        return JSONResponse({"access_code": code})

    async def escalate(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "version": 3, "assignment": 64}, omittable=("assignment",))
        await run_in_threadpool(store.escalate, token(request), _uuid(request.path_params["visit"]),
                                _integer(fields["revision"]), _integer(fields["version"]), assignment=fields["assignment"])
        return JSONResponse({"saved": True})

    def terminal_response(value: str, condition: str, compact_roster: bool) -> Response:
        before = None
        if terminal_poll:
            if condition:
                observed = hospital.appointment_observation() if hospital else None
                if tag := terminal_poll.unchanged(value, condition, observed, compact_roster=compact_roster):
                    return Response(status_code=304, headers={"ETag": tag})
            before = terminal_poll.version()
        status = store.terminal_status(value, namespace, compact_roster=compact_roster)
        actor = status.pop("terminal_account")
        status["hospital_configured"] = hospital is not None
        status["hospital_appointment_read"] = hospital.appointment_observation() if hospital else None
        push = reminders.health()
        status["device_reminder_health"] = push
        health = status["cadence_health"]
        # Only a stalled worker's last tick is reflected in the workbench.
        snapshot = [
            "terminal-v2", actor, status["staff"], status["visits"], status["hospital_configured"], status["scope_basis"],
            status["hospital_appointment_read"],
            health["stalled"], health["last_tick"] if health["stalled"] else None,
            None if push is None else (push["stalled"], push["last_scan"] if push["stalled"] else None,
                                       push["unconfirmed_attempts"], push["gone_attempts"], push["observation_minutes"]),
        ]
        if compact_roster:
            snapshot.append(status["shared_owner_ids"])
        response = conditional_json(status, condition, snapshot)
        if terminal_poll:
            terminal_poll.remember(actor, before, status, response.headers["ETag"])
        return response

    async def callback_register(request: Request) -> Response:
        query = request.query_params
        result = await run_in_threadpool(
            read_callback_register, store, token(request), namespace, _uuid(query.get("visit", "")),
            query.get("day", ""), _uuid(query["before"]) if query.get("before") else "",
        )
        return JSONResponse(result)

    async def handoff_register(request: Request) -> Response:
        query = request.query_params
        result = await run_in_threadpool(
            read_handoff_register, store, token(request), namespace, visit=query.get("visit", ""),
            start=query.get("start", ""), end=query.get("end", ""), before=query.get("before", ""),
        )
        return JSONResponse(result)

    async def team_terminal(request: Request) -> Response:
        condition = ",".join(request.headers.getlist("if-none-match"))
        value = token(request)
        compact_roster = request.headers.get("X-Continu-Roster") == "shared"
        accept_encoding = ",".join(request.headers.getlist("accept-encoding"))

        def encode() -> Response:
            response = terminal_response(value, condition, compact_roster)
            response.headers.add_vary_header("X-Continu-Roster")
            if terminal_gzip_level and request.method == "GET":
                return terminal_content_encoding(response, accept_encoding, terminal_gzip_level)
            return response

        return await run_in_threadpool(encode)

    async def terminal_handoff_question(request: Request) -> Response:
        fields = await _fields(request, {"question": 400, "visit": 32, "start": 16, "end": 16},
                               omittable=("visit", "start", "end"))
        answer = await run_in_threadpool(answer_ward_question, store, token(request), namespace,
                                         question=fields["question"], visit_id=fields["visit"],
                                         start=fields["start"], end=fields["end"])
        return JSONResponse(answer)

    async def terminal_shift_window(request: Request) -> Response:
        query = request.query_params
        value = await run_in_threadpool(read_shift_window, store, token(request), query.get("start", ""),
                                        query.get("end", ""), namespace=namespace)
        return JSONResponse(value)

    async def desk_search(request: Request) -> Response:
        value = token(request)
        fields = await _fields(
            request, {"q": 80, "page": 6, "preserved": 659, "validator": 80},
            omittable=("preserved", "validator"),
        )
        search = DeskSearch.parse(fields["q"])
        page, preserved = search_page(fields["page"], fields["preserved"])

        def lookup() -> Response:
            role = store.role(value, ("doctor", "nurse", "terminal"))
            snapshot = None
            if role != "terminal":
                data = store.overview(value, search=search)
                result = project_page(cast(list[dict], data["visits"]), page, preserved)
            else:
                data = store.terminal_status(value, namespace, search=search)
                result = {**project_page(data["visits"], page, preserved), "staff": data["staff"],
                          "cadence_health": data["cadence_health"],
                          "hospital_appointment_read": hospital.appointment_observation() if hospital else None,
                          "device_reminder_health": reminders.health()}
                health = result["cadence_health"]
                stable_health = [health["stalled"], health["last_tick"] if health["stalled"] else None]
                push = result["device_reminder_health"]
                stable_push = {**push, "last_scan": None} if push and not push["stalled"] else push
                snapshot = [{**result, "cadence_health": stable_health, "device_reminder_health": stable_push}]
            # The query stays out of the URL. A matching application validator returns no body.
            response = conditional_json(result, fields["validator"], snapshot)
            if response.status_code == 304:
                return Response(status_code=204, headers={"ETag": response.headers["ETag"]})
            return response

        return await run_in_threadpool(lookup)

    async def plan_register(request: Request) -> Response:
        query = request.query_params
        value = await run_in_threadpool(
            read_plan_register, store, token(request), namespace, query.get("number", ""),
            query.get("source", "all"), query.get("before", ""), revision=query.get("revision", ""),
        )
        return JSONResponse(value)

    async def terminal_create(request: Request) -> Response:
        fields = await _fields(request, {"name": 80, "role": 8})
        account, code = await run_in_threadpool(store.issue_staff, fields["name"], fields["role"], token=token(request))
        return JSONResponse({"id": account, "access_code": code}, status_code=201)

    async def terminal_scope(request: Request) -> Response:
        fields = await _fields(request, {"account": 36, "subject": 64, "label": 80}, optional=("label",))
        if not namespace:
            raise WorkflowError(409, "配置医院接口后可维护院内名册。")
        await run_in_threadpool(store.set_hospital_scope, _uuid(fields["account"]), namespace,
                                fields["subject"], fields["label"], token=token(request))
        return JSONResponse({"saved": True})

    async def terminal_scope_team(request: Request) -> Response:
        value = token(request)
        await run_in_threadpool(store.role, value, ("terminal",))
        if not namespace:
            raise WorkflowError(409, "配置医院接口后可维护院内名册。")
        fields = await _fields(
            request, {"subject": 64, "label": 80, "doctor": 36, "nurse": 36, "request_id": 36,
                      "basis": 64, "doctor_version": 15, "nurse_version": 15, "confirmed": 1},
        )
        if fields.pop("confirmed") != "1" or not re.fullmatch(r"[0-9a-f]{64}", fields["basis"]):
            raise WorkflowError(400, "请核对患者与授权人员后再保存。")
        for role in ("doctor", "nurse"):
            if not re.fullmatch(r"0|[1-9][0-9]{0,14}", fields[role + "_version"]):
                raise WorkflowError(400, "名册版本有误。请重新读取。")
        for key in ("doctor", "nurse", "request_id"):
            fields[key] = _uuid(fields[key])
        return JSONResponse(await run_in_threadpool(store.grant_hospital_team, value, namespace, fields))

    async def reassign(request: Request, role: Literal["nurse", "doctor"]) -> Response:
        fields = await _fields(request, {"visit": 36, role: 36, "basis": 30, "request_id": 36},
                               omittable=("basis", "request_id"))
        await run_in_threadpool(store.terminal_reassign, token(request), _uuid(fields["visit"]), role, _uuid(fields[role]),
                                fields["basis"], _uuid(fields["request_id"]) if fields["request_id"] else "")
        return JSONResponse({"saved": True})

    async def terminal_reassign(request: Request) -> Response:
        return await reassign(request, "nurse")

    async def terminal_reassign_doctor(request: Request) -> Response:
        return await reassign(request, "doctor")

    async def terminal_handoff_receipt(request: Request) -> Response:
        fields = request.query_params
        role, basis = fields.get("role", ""), fields.get("basis", "")
        if role not in {"nurse", "doctor"} or not 1 <= len(basis) <= 30:
            raise WorkflowError(400, "请提供这次交接的原始请求。")
        saved = await run_in_threadpool(
            store.terminal_handoff_receipt, token(request), _uuid(fields.get("visit", "")),
            cast(Literal["nurse", "doctor"], role), _uuid(fields.get("recipient", "")), basis,
            _uuid(fields.get("request_id", "")),
        )
        return JSONResponse({"saved": saved})

    async def terminal_revoke_impact(request: Request) -> Response:
        fields = await _fields(request, {"account": 36})
        return JSONResponse(await run_in_threadpool(
            store.terminal_revocation_impact, token(request), _uuid(fields["account"]),
        ))

    async def terminal_revoke(request: Request) -> Response:
        fields = await _fields(request, {"account": 36, "basis": 64}, omittable=("basis",), sparse=("basis",))
        basis = fields.get("basis")
        if basis is not None and not re.fullmatch("[a-f0-9]{64}", basis):
            raise WorkflowError(400, "请重新核对停用账号影响的随访。")
        await run_in_threadpool(store.terminal_revoke, token(request), _uuid(fields["account"]), basis=basis)
        return JSONResponse({"saved": True})

    async def terminal_recovery(request: Request) -> Response:
        fields = await _fields(request, {"visit": 36, "basis": 64, "decision": 16, "request_id": 36})
        await run_in_threadpool(store.review_recovery, token(request), _uuid(fields["visit"]), fields["basis"],
                                fields["decision"], _uuid(fields["request_id"]))
        return JSONResponse({"saved": True})

    async def checkins(request: Request) -> Response:
        include = request.query_params.get("include", "")
        contact = request.query_params.get("contact", "")
        return JSONResponse(await run_in_threadpool(
            store.checkins, token(request), _uuid(request.path_params["visit"]), include=_uuid(include) if include else "",
            previsit=previsit,
            **({"contact": _uuid(contact)} if contact else {}),
        ))

    async def patient_report_draft(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        if request.method == "GET":
            return JSONResponse(await run_in_threadpool(report_drafts.read, value, visit))
        fields = await _fields(request, {
            "revision": 7, "generation": 7, "request_id": 36, "action": 7, "mode": 9, "body": 600, "trend": 8,
            "prepared_day": 10, "schedule": 7, "day": 10, "schedule_revision": 7, "origin_revision": 7,
        }, omittable=("mode", "body", "trend", "prepared_day", "schedule", "day", "schedule_revision", "origin_revision"))
        revision = _integer(fields["revision"])
        generation = _integer(fields["generation"])
        ident = _uuid(fields["request_id"])
        action = fields["action"]
        context = [fields[key] for key in ("schedule", "day", "schedule_revision")]
        payload: ReportDraftPayload | None = None
        if action == "save":
            if any(context) and not all(context):
                raise WorkflowError(400, "请核对草稿对应的签到。")
            payload = {
                "mode": fields["mode"], "body": fields["body"], "trend": fields["trend"],
                "prepared_day": fields["prepared_day"], "revision": revision,
                "origin_revision": _integer(fields["origin_revision"]) if fields["origin_revision"] else revision,
            }
            if context[0]:
                payload["occurrence"] = {"schedule": str(_integer(context[0])), "day": context[1],
                                         "revision": str(_integer(context[2]))}
        elif action != "discard" or any(fields[key] for key in (
            "mode", "body", "trend", "prepared_day", "schedule", "day", "schedule_revision", "origin_revision",
        )):
            raise WorkflowError(400, "请选择保存或移除草稿。")
        return JSONResponse(await run_in_threadpool(report_drafts.write, value, visit, revision, generation, ident, payload, local_day()))

    async def submit_checkin(request: Request, *, scheduled: bool) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(
            request, {"revision": 7, "trend": 8, "body": 600, "request_id": 36,
                      "draft_generation": 7, "draft_request": 36, **({"schedule": 7, "day": 10} if scheduled else {
                          "separate": 1, "prepared_day": 10, "reply_checkin": 36, "reply_amendment": 36,
                      })},
            optional=("body",) if scheduled else (),
            omittable=("draft_generation", "draft_request") if scheduled else (
                "draft_generation", "draft_request", "separate", "prepared_day", "reply_checkin", "reply_amendment",
            ),
        )
        revision = _integer(fields["revision"])
        separate = fields.get("separate", "")
        if separate not in {"", "1"}:
            raise WorkflowError(400, "请选择有效的近况记录方式。")
        reply_checkin, reply_amendment = fields.get("reply_checkin", ""), fields.get("reply_amendment", "")
        if reply_amendment and not reply_checkin:
            raise WorkflowError(400, "请选择要补充的原医生回复。")
        reply_source = (_uuid(reply_checkin), _uuid(reply_amendment) if reply_amendment else None) if reply_checkin else None
        draft_generation = _integer(fields["draft_generation"]) if fields["draft_generation"] else None
        draft_request = _uuid(fields["draft_request"]) if fields["draft_request"] else ""
        if draft_generation == 0 or ((draft_generation is not None or draft_request) and reply_source):
            raise WorkflowError(400, "请核对这次近况对应的草稿。")
        body = fields["body"]
        if (notice := urgent_notice(body)) and (separate or reply_source or not CHECKIN_ABSENCE.fullmatch(body)):
            await run_in_threadpool(store.require_patient, value, visit, revision)
            return JSONResponse({"notice": notice})
        options: CheckinSubmissionOptions = {}
        if reply_source:
            options["reply_source"] = reply_source
        if draft_generation is not None:
            options["draft_generation"] = draft_generation
        if draft_request:
            options["draft_request"] = draft_request
        result = await run_in_threadpool(store.record_checkin, value, visit, revision, fields["trend"],
                                         body, _uuid(fields["request_id"]),
                                         (_integer(fields["schedule"]), fields["day"]) if scheduled else None,
                                         separate=separate == "1", prepared_day=fields.get("prepared_day", ""), **options)
        return JSONResponse({"id": result}, status_code=201)

    async def checkin_record(request: Request) -> Response:
        return await submit_checkin(request, scheduled=False)

    async def checkin_receipt(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(request, {"request_id": 36, "action": 6})
        if fields["action"] not in {"lookup", "finish"}:
            raise WorkflowError(400, "请选择有效的核对方式。")
        result = await run_in_threadpool(store.checkin_receipt, value, visit, _uuid(fields["request_id"]),
                                         finish=fields["action"] == "finish")
        return JSONResponse(result)

    async def cadence_report(request: Request) -> Response:
        return await submit_checkin(request, scheduled=True)

    async def checkin_review(request: Request) -> Response:
        fields = await _fields(request, {"checkin": 36, "assignment": 64}, omittable=("assignment",))
        await run_in_threadpool(store.review_checkin, token(request), _uuid(request.path_params["visit"]),
                                _uuid(fields["checkin"]), assignment=fields["assignment"])
        return JSONResponse({"saved": True})

    async def checkin_refer(request: Request) -> Response:
        fields = await _fields(request, {"checkin": 36, "assignment": 64}, omittable=("assignment",))
        await run_in_threadpool(store.refer_checkin, token(request), _uuid(request.path_params["visit"]),
                                _uuid(fields["checkin"]), assignment=fields["assignment"])
        return JSONResponse({"saved": True})

    async def checkin_reply(request: Request) -> Response:
        fields = await _fields(
            request, {"checkin": 36, "body": 800, "draft_basis": 64, "request_id": 36,
                      "revision": 7, "stopped": 1, "scope": 60, "task_due": 10},
            omittable=("draft_basis", "request_id", "revision", "stopped", "scope", "task_due"),
        )
        receipt = await run_in_threadpool(
            store.reply_checkin, token(request), _uuid(request.path_params["visit"]), _uuid(fields["checkin"]),
            fields["body"], _followup_draft_proof(fields),
            request_id=_uuid(fields["request_id"]) if fields["request_id"] else "",
            expected_plan=_reply_plan(fields),
            **({"task_due": fields["task_due"]} if fields["task_due"] else {}),
        )
        return JSONResponse(receipt or {"saved": True})

    async def checkin_reply_receipt(request: Request) -> Response:
        fields = await _fields(request, {"request_id": 36, "action": 6, "checkin": 36, "amendment": 36},
                               omittable=("action", "checkin", "amendment"))
        closed = None
        if fields["action"] == "close":
            closed = (_uuid(fields["checkin"]), _uuid(fields["amendment"]) if fields["amendment"] else None)
        elif fields["action"] or fields["checkin"] or fields["amendment"]:
            raise WorkflowError(400, "请选择有效的回执操作。")
        receipt = await run_in_threadpool(
            store.checkin_reply_receipt, token(request), _uuid(request.path_params["visit"]), _uuid(fields["request_id"]),
            close=closed,
        )
        return JSONResponse(receipt)

    async def archived_checkin_reply(request: Request) -> Response:
        amendment = request.query_params.get("amendment", "")
        return JSONResponse(await run_in_threadpool(
            store.archived_checkin_reply, token(request), _uuid(request.path_params["visit"]),
            _uuid(request.path_params["checkin"]), _uuid(amendment) if amendment else None,
        ))

    async def patient_signed_checkin_reply(request: Request) -> Response:
        amendment = request.query_params.get("amendment", "")
        record = await run_in_threadpool(
            store.patient_signed_checkin_reply, token(request), _uuid(request.path_params["visit"]),
            _uuid(request.path_params["checkin"]), _uuid(amendment) if amendment else None,
        )
        return JSONResponse(record)

    async def archived_checkin_replies(request: Request) -> Response:
        cursor = request.query_params.get("before", "")
        before = ("", "")
        if cursor:
            checkin, separator, amendment = cursor.partition(":")
            if not separator:
                raise WorkflowError(400, "请选择已显示的回复作为继续读取的位置。")
            before = (_uuid(checkin), _uuid(amendment) if amendment else "")
        return JSONResponse(await run_in_threadpool(
            store.archived_checkin_replies, token(request), _uuid(request.path_params["visit"]), before,
        ))

    async def open_checkin_reply(request: Request) -> Response:
        fields = await _fields(request, {"checkin": 36, "amendment": 36}, omittable=("amendment",))
        await run_in_threadpool(store.open_checkin_reply, token(request), _uuid(request.path_params["visit"]),
                                _uuid(fields["checkin"]), _uuid(fields["amendment"]) if fields["amendment"] else None)
        return JSONResponse({"opened": True})

    async def checkin_reply_task(request: Request) -> Response:
        complete = request.method == "POST"
        fields = (await _fields(request, {"checkin": 36, "amendment": 36}, omittable=("amendment",))
                  if complete else request.query_params)
        amendment = fields.get("amendment", "")
        value, visit_id = token(request), _uuid(request.path_params["visit"])
        version = (_uuid(fields.get("checkin", "")), _uuid(amendment) if amendment else None)

        def execute() -> dict:
            task = store.checkin_reply_task(value, visit_id, *version)
            if not complete or task["state"] == "completed":
                return task
            if task["state"] == "pending":
                state = projected(value, visit_id, record_open=False)
                if not state["stopped"] and state.get("appointment_status") not in {"current", "staff"}:
                    return {"error": "暂时无法核对本次复诊安排。请更新计划或联系随访科室。",
                            "code": "appointment_unconfirmed", "appointment_status": state.get("appointment_status")}
            return store.checkin_reply_task(value, visit_id, *version, complete=True)

        task = await run_in_threadpool(execute)
        if "error" in task:
            return JSONResponse(task, status_code=409)
        return JSONResponse(task)

    async def visit_evidence(request: Request) -> Response:
        fields = await _fields(
            request, {"revision": 7, "kind": 6, "item": 36, "basis": 64, "question": 320,
                      "continuation": 1200, "verify": 64},
            optional=("basis", "question"), omittable=("continuation", "verify"),
        )
        kind, basis = fields["kind"], fields["basis"]
        if kind == "report":
            basis = _uuid(basis) if basis else ""
        elif kind != "trend" or (basis and not re.fullmatch(r"[0-9a-f]{64}", basis)):
            raise WorkflowError(400, "请选择可核对的医生待办。")
        target = EvidenceTarget(_uuid(request.path_params["visit"]), _integer(fields["revision"]),
                                cast(Literal["report", "trend"], kind), _uuid(fields["item"]), basis)
        value = token(request)
        proof = fields["verify"]
        if proof:
            if fields["question"] or fields["continuation"] or not re.fullmatch(r"[0-9a-f]{64}", proof):
                raise WorkflowError(400, "查证版本有误，请重新核对。")
            await run_in_threadpool(evidence.current, value, target, proof)
            return JSONResponse({"current": True})
        return JSONResponse(await evidence.ask(value, target, fields["question"], fields["continuation"]))

    async def checkin_reply_draft(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "checkin": 36, "amendment": 36, "draft_basis": 64},
                               optional=("amendment",), omittable=("draft_basis",))
        proof = _followup_draft_proof(fields)
        draft = await run_in_threadpool(store.checkin_reply_draft, token(request), _uuid(request.path_params["visit"]),
                                        _integer(fields["revision"]), _uuid(fields["checkin"]),
                                        _uuid(fields["amendment"]) if fields["amendment"] else "")
        return _followup_draft_response(draft, proof)

    async def checkin_amend(request: Request) -> Response:
        fields = await _fields(request, {"checkin": 36, "previous": 36, "trend": 8, "body": 600, "request_id": 36},
                               optional=("previous", "body"))
        value, visit = token(request), _uuid(request.path_params["visit"])
        await run_in_threadpool(store.role, value, "patient")
        if notice := urgent_notice(fields["body"]):
            return JSONResponse({"notice": notice})
        previous = _uuid(fields["previous"]) if fields["previous"] else ""
        amendment = await run_in_threadpool(store.amend_checkin, value, visit, _uuid(fields["checkin"]), previous,
                                            fields["trend"], fields["body"], _uuid(fields["request_id"]))
        return JSONResponse({"id": amendment}, status_code=201)

    async def checkin_amend_action(request: Request) -> Response:
        fields = await _fields(
            request, {"checkin": 36, "amendment": 36, "kind": 6, "body": 800, "draft_basis": 64, "request_id": 36,
                      "revision": 7, "stopped": 1, "scope": 60, "assignment": 64, "task_due": 10},
            optional=("body",),
            omittable=("draft_basis", "request_id", "revision", "stopped", "scope", "assignment", "task_due"),
        )
        receipt = await run_in_threadpool(
            store.act_on_amendment, token(request), _uuid(request.path_params["visit"]), _uuid(fields["checkin"]),
            _uuid(fields["amendment"]), fields["kind"], fields["body"], _followup_draft_proof(fields),
            request_id=_uuid(fields["request_id"]) if fields["request_id"] else "",
            expected_plan=_reply_plan(fields), assignment=fields["assignment"],
            **({"task_due": fields["task_due"]} if fields["task_due"] else {}),
        )
        return JSONResponse(receipt or {"saved": True})

    async def cadence_sign(request: Request) -> Response:
        fields = await _fields(request, {
            "revision": 7, "schedule": 7, "enabled": 1, "starts": 10, "ends": 10,
            "prompt": 5, "reminder": 5, "cutoff": 5, "threshold": 1, "repeat": 9, "routine": 1,
        }, optional=("starts", "ends", "prompt", "reminder", "cutoff", "threshold", "repeat"), omittable=("routine",))
        _integer(fields["revision"])
        _integer(fields["schedule"])
        await run_in_threadpool(cadence.sign, token(request), _uuid(request.path_params["visit"]), fields)
        return JSONResponse({"saved": True})

    async def timeline_read(request: Request) -> Response:
        revision = _integer(request.query_params.get("revision", ""))
        return JSONResponse(await run_in_threadpool(
            timeline.read, token(request), _uuid(request.path_params["visit"]), revision,
        ))

    async def timeline_bookmark(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "snapshot": 64, "previous": 64}, optional=("previous",))
        if not re.fullmatch("[0-9a-f]{64}", fields["snapshot"]):
            raise WorkflowError(400, "阅读进度格式无效。")
        return JSONResponse(await run_in_threadpool(
            timeline.bookmark, token(request), _uuid(request.path_params["visit"]), _integer(fields["revision"]),
            fields["previous"], fields["snapshot"],
        ))

    async def timeline_ask(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "goal": 16, "retry": 128},
                               omittable=("retry",), optional=("retry",))
        return JSONResponse(await timeline.ask(
            token(request), _uuid(request.path_params["visit"]), _integer(fields["revision"]), fields["goal"], fields["retry"],
        ))

    async def timeline_feedback(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "question": 800, "result": 3, "basis": 80},
                               omittable=("question",))
        return JSONResponse(await run_in_threadpool(
            record_feedback, timeline, token(request), _uuid(request.path_params["visit"]), _integer(fields["revision"]),
            fields["question"], fields["result"], fields["basis"],
        ))

    async def timeline_memory(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        if request.method == "GET":
            revision = _integer(request.query_params.get("revision", ""))
            result = await run_in_threadpool(timeline.memory.read, value, visit, revision, namespace=namespace)
        else:
            fields = await _fields(request, {
                "revision": 7, "round": 36, "source_round": 36, "source_version": 7, "operation": 8,
                "basis": 64, "request_id": 36,
            })
            result = await run_in_threadpool(
                timeline.memory.change, value, visit, _integer(fields["revision"]), _uuid(fields["round"]),
                _uuid(fields["source_round"]), _integer(fields["source_version"]), fields["operation"],
                fields["basis"], _uuid(fields["request_id"]), namespace=namespace,
            )
        return JSONResponse(result)

    async def review_tool_learning(request: Request) -> Response:
        value = token(request)
        if request.method == "GET":
            return JSONResponse(await run_in_threadpool(timeline.learning.review, value))
        fields = await _fields(request, {"goal": 16, "failed": 24, "recovery": 16, "operation": 8, "basis": 64})
        return JSONResponse(await run_in_threadpool(
            timeline.learning.decide, value, fields["goal"], fields["failed"], fields["recovery"],
            fields["operation"], fields["basis"],
        ))

    async def previsit_read(request: Request) -> Response:
        return JSONResponse(await run_in_threadpool(previsit.read, token(request), _uuid(request.path_params["visit"])))

    async def previsit_reports(request: Request) -> Response:
        visit = _uuid(request.path_params["visit"])
        revision = _integer(request.query_params.get("revision", ""))
        return JSONResponse(await run_in_threadpool(previsit.reports, token(request), visit, revision,
                                                   request.query_params.get("round")))

    async def previsit_continuity(request: Request) -> Response:
        visit = _uuid(request.path_params["visit"])
        prior = request.query_params.get("prior")
        return JSONResponse(await run_in_threadpool(previsit.continuity.candidates, token(request), visit,
                                                   _uuid(prior) if prior is not None else "", request.query_params.get("round")))

    async def previsit_link(request: Request) -> Response:
        visit = _uuid(request.path_params["visit"])
        fields = await _fields(request, {"request_id": 36, "revision": 7, "assignment": 64, "confirmed": 1,
                                         "prior": 36, "basis": 64, "proof": 32, "round": 36},
                               optional=("confirmed",), omittable=("basis", "proof", "round"), sparse=("round",))
        fields["prior"] = _uuid(fields["prior"])
        key = _uuid(fields.pop("request_id"))
        return JSONResponse(await run_in_threadpool(previsit.continuity.link, token(request), visit, key, fields))

    async def previsit_unlink(request: Request) -> Response:
        visit = _uuid(request.path_params["visit"])
        fields = await _fields(request, {"request_id": 36, "revision": 7, "assignment": 64, "confirmed": 1, "link": 36,
                                         "round": 36}, omittable=("round",), sparse=("round",))
        fields["link"] = _uuid(fields["link"])
        key = _uuid(fields.pop("request_id"))
        return JSONResponse(await run_in_threadpool(previsit.continuity.unlink, token(request), visit, key, fields))

    async def previsit_handoff_code(request: Request) -> Response:
        visit = _uuid(request.path_params["visit"])
        scope = {"round": 36, "version": 7, "revision": 7}
        fields = await _fields(request, {"request_id": 36, **scope}, omittable=tuple(scope), sparse=tuple(scope))
        key = _uuid(fields.pop("request_id"))
        if fields and fields.keys() != scope.keys():
            raise WorkflowError(400, "请核对接续码的接诊轮次和版本。")
        return JSONResponse(await run_in_threadpool(previsit.continuity.handoff_code, token(request), visit, key, fields))

    async def previsit_command(request: Request) -> Response:
        operation = request.path_params["operation"]
        if operation not in {"start", "save", "submit", "sign"}:
            raise WorkflowError(404, "该接诊操作不可用。")
        common = {"revision": 7, "version": 7, "request_id": 36, "round": 36}
        content = ({"confirmed": 1, "new_appointment": 1} if operation == "start"
                   else DOCTOR_FIELDS if operation == "sign" else PATIENT_FIELDS)
        extra = {"specialty": 32} if operation == "start" else {"feedback": 40} if operation == "sign" else OBSERVATIONS
        constraints = {**common, **content, **extra, **({"assignment": 64} if operation in {"start", "sign"} else {})}
        fields = await _fields(request, constraints, omittable=("round", *content, *extra), sparse=tuple(extra))
        visit = _uuid(request.path_params["visit"])
        revision, version, key = _integer(fields.pop("revision")), _integer(fields.pop("version")), _uuid(fields.pop("request_id"))
        return JSONResponse(await run_in_threadpool(
            previsit.command, token(request), visit, cast(Operation, operation), key, revision, version, fields,
        ))

    async def cadence_status(request: Request) -> Response:
        cursor = re.fullmatch(r"([0-9]{1,7}):([a-f0-9]{64})", request.headers.get("x-continu-inbox", ""))
        hint = (int(cursor[1]), cursor[2]) if cursor else None
        reports = re.fullmatch(
            rf"([0-9]{{1,9}}):([a-f0-9]{{32}}(?:,[a-f0-9]{{32}}){{0,{LIMIT - 1}}})",
            request.headers.get("x-continu-checkins", ""),
        )
        checkin_hint = (int(reports[1]), tuple(reports[2].split(","))) if reports else None
        state = await run_in_threadpool(
            cadence.status, token(request), _uuid(request.path_params["visit"]), hint, checkin_hint,
            history_namespace=namespace,
        )
        return JSONResponse(state)

    async def cadence_pause(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "schedule": 7})
        _integer(fields["revision"])
        _integer(fields["schedule"])
        await run_in_threadpool(cadence.sign, token(request), _uuid(request.path_params["visit"]),
                                {**fields, "enabled": "0"})
        return JSONResponse({"saved": True})

    async def cadence_skip(request: Request) -> Response:
        fields = await _fields(request, {"schedule": 7, "day": 10})
        await run_in_threadpool(cadence.skip, token(request), _uuid(request.path_params["visit"]),
                                _integer(fields["schedule"]), fields["day"])
        return JSONResponse({"saved": True})

    async def cadence_patient_pause(request: Request) -> Response:
        fields = await _fields(request, {"schedule": 7, "through": 10, "request_id": 36})
        await run_in_threadpool(cadence.patient_pause, token(request), _uuid(request.path_params["visit"]),
                                _integer(fields["schedule"]), fields["through"], _uuid(fields["request_id"]))
        return JSONResponse({"saved": True})

    async def cadence_patient_resume(request: Request) -> Response:
        fields = await _fields(request, {"pause": 36, "request_id": 36})
        await run_in_threadpool(cadence.patient_resume, token(request), _uuid(request.path_params["visit"]),
                                _uuid(fields["pause"]), _uuid(fields["request_id"]))
        return JSONResponse({"saved": True})

    async def cadence_action(request: Request) -> Response:
        fields = await _fields(request, {"task": 36, "outcome": 12, "request_id": 36, "message": 800, "basis": 64,
                                         "disposition": 4, "draft_basis": 64, "staff_note": 400,
                                         "revision": 7, "stopped": 1, "scope": 60, "completed_booking": 36},
                               optional=("message", "basis"),
                               omittable=("disposition", "draft_basis", "staff_note", "revision", "stopped", "scope", "completed_booking"))
        await run_in_threadpool(cadence.act, token(request), _uuid(request.path_params["visit"]),
                                _uuid(fields["task"]), fields["outcome"], _uuid(fields["request_id"]),
                                fields["message"], fields["basis"], fields["disposition"], _followup_draft_proof(fields),
                                staff_note=fields["staff_note"], expected_plan=_reply_plan(fields),
                                completed_booking=_uuid(fields["completed_booking"]) if fields["completed_booking"] else "")
        return JSONResponse({"saved": True})

    async def review_reply_draft(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "task": 36, "basis": 64, "draft_basis": 64},
                               optional=("basis",), omittable=("draft_basis",))
        proof = _followup_draft_proof(fields)
        draft = await run_in_threadpool(cadence.review_reply_draft, token(request), _uuid(request.path_params["visit"]),
                                        _integer(fields["revision"]), _uuid(fields["task"]), fields["basis"])
        return _followup_draft_response(draft, proof)

    async def confirm_cadence_reply(request: Request) -> Response:
        fields = await _fields(request, {"reply": 36})
        seen_at = await run_in_threadpool(cadence.confirm_reply, token(request), _uuid(request.path_params["visit"]),
                                          _uuid(fields["reply"]))
        return JSONResponse({"seen_at": seen_at})

    async def cadence_reply_history(request: Request) -> Response:
        fields = await _fields(request, {"before": 36}, omittable=("before",))
        return JSONResponse(await run_in_threadpool(
            cadence.reply_history, token(request), _uuid(request.path_params["visit"]),
            _uuid(fields["before"]) if fields["before"] else "",
        ))

    async def cadence_reply_evidence(request: Request) -> Response:
        fields = await _fields(request, {"reply": 36})
        return JSONResponse(await run_in_threadpool(
            cadence.reply_evidence, token(request), _uuid(request.path_params["visit"]), _uuid(fields["reply"]),
        ))

    async def cadence_review_evidence(request: Request) -> Response:
        fields = await _fields(request, {"review": 36})
        return JSONResponse(await run_in_threadpool(
            cadence.review_evidence, token(request), _uuid(request.path_params["visit"]), _uuid(fields["review"]),
        ))

    async def device_reminders(request: Request) -> Response:
        key, visit = token(request), _uuid(request.path_params["visit"])
        device = request.headers.get("x-continu-reminder-device", "")
        if request.method == "POST":
            fields = await _fields(request, {"endpoint": 2048, "p256dh": 87, "auth": 22, "device": 43})
            await run_in_threadpool(reminders.enable, key, visit, fields)
            device = fields["device"]
        return JSONResponse(await run_in_threadpool(reminders.settings, key, visit, device if CODE.fullmatch(device) else ""))

    async def disable_reminders(request: Request) -> Response:
        fields = await _fields(request, {"device": 43}, omittable=("device",))
        device = fields["device"]
        if device and not CODE.fullmatch(device):
            raise WorkflowError(400, "设备标识无效。")
        await run_in_threadpool(reminders.disable, token(request), _uuid(request.path_params["visit"]), device)
        return JSONResponse({"enabled": False})

    async def cadence_callback(request: Request) -> Response:
        fields = await _fields(request, {"task": 36, "time": 16, "request_id": 36, "basis": 64, "suggestion": 36},
                               omittable=("basis", "suggestion"))
        await run_in_threadpool(cadence.plan_callback, token(request), _uuid(request.path_params["visit"]),
                                _uuid(fields["task"]), fields["time"], _uuid(fields["request_id"]), fields["basis"],
                                _uuid(fields["suggestion"]) if fields["suggestion"] else "")
        return JSONResponse({"saved": True})

    async def suggest_callback(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "booking": 36, "previous": 36, "request_id": 36, "time": 16},
                               omittable=("previous",))
        result = await run_in_threadpool(
            cadence.suggest_callback, token(request), _uuid(request.path_params["visit"]), _integer(fields["revision"]),
            _uuid(fields["booking"]), _uuid(fields["previous"]) if fields["previous"] else "",
            _uuid(fields["request_id"]), fields["time"],
        )
        return JSONResponse(result, status_code=201)

    async def callback_suggestion_receipt(request: Request) -> Response:
        fields = request.query_params
        previous = fields.get("previous", "")
        return JSONResponse(await run_in_threadpool(
            cadence.callback_suggestion_receipt, token(request), _uuid(request.path_params["visit"]),
            _uuid(request.path_params["suggestion"]), _integer(fields.get("revision", "")),
            _uuid(fields.get("booking", "")), _uuid(previous) if previous else "",
        ))

    async def cadence_contact_receipt(request: Request) -> Response:
        fields = await _fields(request, {"task": 36, "operation": 7, "request_id": 36, "action": 6}, omittable=("action",))
        if fields["action"] not in {"", "lookup", "finish"}:
            raise WorkflowError(400, "请选择有效的核对方式。")
        return JSONResponse(await run_in_threadpool(
            cadence.contact_receipt, token(request), _uuid(request.path_params["visit"]),
            _uuid(fields["task"]), fields["operation"], _uuid(fields["request_id"]), finish=fields["action"] == "finish",
        ))

    def question_draft(value: str, visit: str, revision: int, version: int, assignment: str) -> dict:
        question, plan_available, scope = store.answer_draft_question(value, visit, revision, version, assignment)
        fields = requested_fields(question)
        state = projected(value, visit) if fields and fields != ("report",) and plan_available else None
        if state is not None and state["revision"] != revision:
            raise WorkflowError(409, "计划已更新，请重新读取。")
        _, plan_available, _ = store.answer_draft_question(value, visit, revision, version, assignment)
        return compose_reply(fields, state if plan_available else None, local_day(), scope)

    async def draft_answer(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "version": 3, "assignment": 64}, omittable=("assignment",))
        revision, version = _integer(fields["revision"]), _integer(fields["version"])
        draft = await run_in_threadpool(
            question_draft, token(request), _uuid(request.path_params["visit"]), revision, version, fields["assignment"],
        )
        return JSONResponse({**draft, "revision": revision, "version": version})

    async def action(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(
            request, {"revision": 7, "version": 3, "request_id": 36, "action": 12, "detail": 800,
                      "reply_id": 36, "draft_basis": 64, "assignment": 64},
            optional=("detail",), omittable=("reply_id", "draft_basis", "assignment"),
        )
        revision, version = _integer(fields["revision"]), _integer(fields["version"])
        request_id = _uuid(fields["request_id"])
        reply_id = _uuid(fields["reply_id"]) if fields["reply_id"] else ""
        if draft_basis := fields["draft_basis"]:
            if fields["action"] != "answer" or not re.fullmatch(r"[0-9a-f]{64}", draft_basis):
                raise WorkflowError(400, "拟稿依据有误，请重新拟稿。")
            receipt = await run_in_threadpool(store.answer_receipt, value, visit, request_id)
            if not receipt["saved"]:
                try:
                    draft = await run_in_threadpool(question_draft, value, visit, revision, version, fields["assignment"])
                    if draft.get("basis") != draft_basis:
                        raise WorkflowError(409, "原拟稿的复诊依据已变化或暂时无法核对。请重新核对后再发。")
                except WorkflowError as problem:
                    if problem.status != 409 or not (await run_in_threadpool(
                        store.answer_receipt, value, visit, request_id,
                    ))["saved"]:
                        raise
        if fields["action"] == "ask" and (notice := urgent_notice(fields["detail"])) is not None:
            await run_in_threadpool(store.require_patient, value, visit, revision)
            return JSONResponse({"notice": notice})
        if fields["action"] in {"finish", "check", "uncheck", "later", "resume"}:
            bound = await run_in_threadpool(store.hospital_binding, value, visit, revision)
            if bound is not None:
                state = await run_in_threadpool(projected, value, visit)
                if state.get("appointment_status") != "current":
                    raise WorkflowError(409, "复诊安排正在核对。你仍可给协调员留言。")
        await run_in_threadpool(store.advance, value, visit, revision, version, request_id,
                                fields["action"], fields["detail"], reply_id, requires_active_plan=bool(draft_basis),
                                assignment=fields["assignment"])
        return JSONResponse({"saved": True})

    async def patient_question_receipt(request: Request) -> Response:
        receipt = await run_in_threadpool(
            store.patient_question_receipt, token(request), _uuid(request.path_params["visit"]),
            _uuid(request.query_params.get("request_id", "")),
        )
        return JSONResponse(receipt)

    async def answer_receipt(request: Request) -> Response:
        fields = await _fields(request, {"request_id": 36, "assignment": 64}, omittable=("assignment",))
        return JSONResponse(await run_in_threadpool(
            store.answer_receipt, token(request), _uuid(request.path_params["visit"]), _uuid(fields["request_id"]),
            assignment=fields["assignment"] or None,
        ))

    async def open_question_answer(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "version": 7, "proof": 64}, omittable=("proof",))
        await run_in_threadpool(
            store.open_question_answer, token(request), _uuid(request.path_params["visit"]),
            _integer(fields["revision"]), _integer(fields["version"]), namespace=namespace,
            receipt_scope=request.headers.get("X-Continu-Receipt-Scope", ""), proof=fields["proof"],
        )
        return JSONResponse({"opened": True})

    async def patient_question_history(request: Request) -> Response:
        revision = _integer(request.query_params.get("revision", ""))
        before = None
        if cursor := request.query_params.get("before"):
            prior_revision, _, prior_answer = cursor.partition(":")
            before = (_integer(prior_revision), _integer(prior_answer))
            if not 0 < before[0] < revision or not before[1]:
                raise WorkflowError(400, "无效的留言历史位置。")
        result = await run_in_threadpool(
            read_patient_question_history, store, token(request), _uuid(request.path_params["visit"]),
            revision, before, namespace, request.headers.get("X-Continu-Receipt-Scope", ""),
        )
        return JSONResponse(result)

    async def education(request: Request) -> Response:
        revision = _integer(request.query_params.get("revision", ""))
        await run_in_threadpool(store.require_patient, token(request), _uuid(request.path_params["visit"]), revision)
        today = local_day()
        if identifier := request.path_params.get("card"):
            card = RELEASE.get(identifier)
            if card is None:
                raise WorkflowError(404, "没有这份公开资料。")
            if not card.active(today):
                raise WorkflowError(409, "这份资料正在复核。")
            return JSONResponse(_guide_citation(card.public()))
        # An explicit library visit carries no patient question or suggested diagnosis.
        groups: dict[str, list[dict[str, str]]] = {}
        sections = {row.card_id: row.group for row in RELEASE.wiki.topics}
        for card in RELEASE.cards:
            if card.active(today):
                group = sections.get(card.id, card.category)
                groups.setdefault(group, []).append({"reference": card.id, "title": card.title})
        return JSONResponse({"release": RELEASE.version, "groups": [
            {"title": title, "topics": topics} for title, topics in groups.items()
        ]})

    async def guide_window(request: Request) -> Response:
        revision = _integer(request.query_params.get("revision", ""))
        if revision < 1:
            raise WorkflowError(400, "请确认当前随访版次。")
        window = await run_in_threadpool(
            store.patient_guide_window, token(request), _uuid(request.path_params["visit"]), revision,
        )
        return JSONResponse({**window, "entries": [
            {**entry, "result": _patient_guide(entry["result"])} for entry in window["entries"]
        ]})

    async def response_window(request: Request) -> Response:
        fields = await _fields(request, {
            "revision": 7, "version": 7, "assignment": 60, "days": 8, "opens": 5, "closes": 5,
        }, optional=("opens", "closes"))
        data = await run_in_threadpool(
            store.set_response_window, token(request), _uuid(request.path_params["visit"]),
            _integer(fields["revision"]), _integer(fields["version"]), fields["assignment"],
            fields["days"], fields["opens"], fields["closes"],
        )
        return JSONResponse(data)

    async def summary_preview(request: Request) -> Response:
        query = request.query_params
        result = await run_in_threadpool(
            summaries.preview, token(request), _uuid(request.path_params["visit"]), query.get("start", ""), query.get("end", ""),
            archive_namespace=summary_archive.namespace if summary_archive else "",
        )
        return JSONResponse(result)

    async def sign_summary(request: Request) -> Response:
        fields = await _fields(request, {"revision": 7, "start": 10, "end": 10, "request_id": 36, "basis": 64, "note": 1200},
                               optional=("note",))
        if not re.fullmatch(r"[0-9a-f]{64}", fields["basis"]):
            raise WorkflowError(400, "请先核对要签的随访小结。")
        result = await run_in_threadpool(
            summaries.sign, token(request), _uuid(request.path_params["visit"]), fields["start"], fields["end"],
            _uuid(fields["request_id"]), fields["basis"], _integer(fields["revision"]), fields["note"],
        )
        return JSONResponse(result, status_code=201)

    async def printed_summary(request: Request) -> Response:
        page = await run_in_threadpool(
            summaries.signed_page, token(request), _uuid(request.path_params["visit"]), _uuid(request.path_params["summary"]),
            render=request.method == "GET",
        )
        return HTMLResponse(page) if page is not None else Response(status_code=204)

    async def archive_summary(request: Request) -> Response:
        if archives is None:
            raise WorkflowError(404, "本站未开启院内小结归档。")
        writing = request.method == "POST"
        if writing:
            fields = await _fields(request, {"confirmed": 1})
            if fields["confirmed"] != "1":
                raise WorkflowError(400, "请先确认送交这份已签小结。")
        receipt = await run_in_threadpool(
            archives.deliver, token(request), _uuid(request.path_params["visit"]), _uuid(request.path_params["summary"]),
            write=writing, verify=request.method != "HEAD",
        )
        return Response(status_code=204) if request.method == "HEAD" else JSONResponse(receipt)

    async def guide(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        fields = await _fields(
            request, {"revision": 7, "request_id": 36, "mode": 8, "question": 800, **GUIDE_REFERENCE_FIELDS},
            optional=("question",), omittable=tuple(GUIDE_REFERENCE_FIELDS), verbatim=("question",),
        )
        revision, request_id = _integer(fields["revision"]), _uuid(fields["request_id"])
        mode, question = fields["mode"], fields["question"]
        reference = _guide_reference(fields)
        if mode not in {"local", "public"} or (mode == "local") != bool(question.strip()):
            raise WorkflowError(400, "请输入本机问题，或选择要联网整理的公开资料。")
        if mode == "local" and not contains_source_reference(question):
            reference = None
        if mode == "public" and not reference and dialogue is None:
            raise WorkflowError(503, "联网整理暂不可用。你可以使用本机问答。")
        if mode == "local" and (notice := education_urgent_notice(question)) is not None:
            await run_in_threadpool(store.require_patient, value, visit, revision)
            return JSONResponse(_patient_guide(local.inquire(question, safety_notice=notice, allow_model=False)))
        if (mode == "local" and PATIENT_PREVISIT_RECALL_SCOPE.search(re.sub(r"\s+", "", question))
                and any(_asks_previsit_recall(part) for part in _split_plan_questions(question, local_day(), local.release))):
            await run_in_threadpool(store.require_patient, value, visit, revision)
            raise WorkflowError(400, "请在随访助手查询上次复诊确认的事项。")

        def execute():
            template = store.require_patient(value, visit, revision)
            text = question
            if mode == "public":
                text = "联网整理这条资料" if reference else PUBLIC_QUESTIONS[template.id]

            def prepare():
                previous, context = store.prepare_guide(value, visit, revision, request_id, text, mode, reference)
                if improvements is None and ((previous and previous.get("guide_improvement"))
                                             or (context and context.guide_improvement)):
                    raise GuideLearningChanged()
                return previous, context

            if mode == "public":
                previous, _ = prepare()
                if previous is not None:
                    return previous
                lock = store.public_guide_lock(visit, request_id)
            else:
                lock = local_guide_locks[int(request_id[0], 16)]
            with lock:
                # A concurrent worker may have saved the answer or the plan may have changed while we waited.
                previous, context = prepare()
                if previous is not None:
                    return previous
                today = local_day()
                if mode == "public" and context:
                    organized = _organize_selected_card(local, context, dialogue, today)
                    return store.save_guide(value, visit, revision, request_id, text, mode, organized, reference)
                engine = public if mode == "public" else local
                guide_result = engine.inquire(text, context, allow_model=not reference, current=today)
                if mode == "local" and (proposed := _propose_check(text, template)) is not None:
                    guide_result["proposed_check"] = proposed
                if improvements and mode == "local" and not reference and not guide_result.get("proposed_check"):
                    key = expression_key(text, guide_result)
                    if key:
                        if activation := improvements.approved(key, today):
                            candidate = match_result(local, text, guide_result, key, today)
                            if candidate is not guide_result:
                                candidate["guide_improvement"] = (key, activation)
                                try:
                                    return store.save_guide(value, visit, revision, request_id, text, mode, candidate)
                                except GuideLearningChanged:
                                    # A simultaneous rollback takes effect before accepting a fresh answer.
                                    pass
                        return store.save_guide(value, visit, revision, request_id, text, mode, guide_result,
                                                observed_expression=key)
                return store.save_guide(value, visit, revision, request_id, text, mode, guide_result, reference)

        return JSONResponse(_patient_guide(await run_in_threadpool(execute)))

    async def review_previsit_transfer(request: Request) -> Response:
        value = token(request)
        if request.method == "GET":
            return JSONResponse(await run_in_threadpool(previsit.transfer.read, value))
        fields = await _fields(request, {"specialty": 32, "operation": 12, "basis": 64, "attempt": 36})
        return JSONResponse(await run_in_threadpool(
            previsit.transfer.change, value, fields["specialty"], fields["operation"], fields["basis"], _uuid(fields["attempt"]),
        ))

    async def review_previsit_skill(request: Request) -> Response:
        value = token(request)
        if paper_review is None:
            raise WorkflowError(404, "此部署使用单独配置的诊前提示。")
        if request.method == "GET":
            return JSONResponse(await run_in_threadpool(paper_review.read, value))
        fields = await _fields(request, {"operation": 12, "basis": 64, "attempt": 36})
        return JSONResponse(await run_in_threadpool(
            paper_review.change, value, fields["operation"], fields["basis"], _uuid(fields["attempt"]),
        ))

    async def review_guide_improvements(request: Request) -> Response:
        if improvements is None:
            raise WorkflowError(404, "当前随访机构未启用资料检索改进。")
        value = token(request)
        if request.method == "GET":
            return JSONResponse(await run_in_threadpool(improvements.list, value, local_day()))
        fields = await _fields(request, {"expression": 48, "operation": 12, "basis": 64, "attempt": 36})
        result = await run_in_threadpool(
            improvements.release, value, local_day(), fields["expression"], fields["operation"],
            fields["basis"], _uuid(fields["attempt"]),
        )
        return JSONResponse(result)

    async def read_photo(request: Request) -> Response:
        value, visit = token(request), _uuid(request.path_params["visit"])
        revision = _integer(request.path_params["revision"])
        await run_in_threadpool(store.require_patient, value, visit, revision)
        if local_ocr is None or not local_ocr.ready:
            raise WorkflowError(503, "本机识别暂不可用。你可以手动填写。")
        mime = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if mime not in IMAGE_TYPES:
            raise WorkflowError(415, "请选择 JPG、PNG 或 HEIC/HEIF 图片。")
        body = await _bounded_body(request, MAX_IMAGE)
        try:
            result = await run_in_threadpool(local_ocr.recognize, bytes(body))
        except OCRError as error:
            raise WorkflowError(error.status, str(error)) from None
        await run_in_threadpool(store.require_patient, value, visit, revision)
        return JSONResponse(result)

    async def transcribe_voice(request: Request) -> Response:
        target = request.path_params["target"]
        proof_header = {"report-reply": "x-voice-doctor-basis", "callback-note": "x-voice-callback-basis",
                        "question": "x-voice-question-basis"}.get(target)
        if request.method != "POST" and not proof_header:
            return Response(status_code=405, headers={"Allow": "POST"})
        value, visit = token(request), _uuid(request.path_params["visit"])
        revision = _integer(request.path_params["revision"])
        headers = request.headers
        principal = _uuid(headers.get("x-continu-actor", ""))

        def authorize() -> str | None:
            if store.session_account(value) != principal:
                raise SessionChanged()
            if target == "checkin":
                store.require_patient(value, visit, revision)
                day = headers.get("x-voice-day", "")
                if day != local_day().isoformat():
                    raise WorkflowError(409, "近况日期已变，请重新核对。")
                schedule = headers.get("x-voice-schedule")
                if schedule:
                    state = cadence.status(value, visit)
                    if not state["schedule"] or state["schedule"]["id"] != _integer(schedule) or not state["today"] or (
                        state["today"]["day"] != day or state["today"]["stage"] not in {"due", "reminded", "overdue"}
                    ):
                        raise WorkflowError(409, "这次签到状态已更新，请重新核对。")
            elif target == "patient-guide":
                store.require_patient(value, visit, revision)
            elif target == "question":
                _, _, scope = store.answer_draft_question(value, visit, revision,
                                                          _integer(headers.get("x-voice-version", "")),
                                                          headers.get("x-voice-question-assignment", ""))
                return scope
            elif target == "review":
                basis = headers.get("x-voice-basis", "")
                if basis and not re.fullmatch(r"[0-9a-f]{64}", basis):
                    raise WorkflowError(400, "复核依据有误，请重新核对。")
                cadence.require_voice_review(value, visit, revision, _uuid(headers.get("x-voice-task", "")), basis)
            elif target == "callback-note":
                basis = headers.get("x-voice-basis", "")
                if not re.fullmatch(r"[0-9a-f]{64}", basis):
                    raise WorkflowError(400, "回访依据有误，请重新核对。")
                return cadence.require_voice_callback(
                    value, visit, revision, _uuid(headers.get("x-voice-task", "")), basis,
                    headers.get("x-voice-callback-assignment", ""),
                )
            elif target == "report-reply":
                amendment = headers.get("x-voice-amendment", "")
                return store.require_checkin_reply(value, visit, revision, _uuid(headers.get("x-voice-checkin", "")),
                                                   _uuid(amendment) if amendment else "")
            else:
                raise WorkflowError(404, "找不到这个语音入口。")
            return None

        changed = {
            "callback-note": "回访已有交接，请核对后重新录音。",
            "question": "留言已有交接，请核对后重新录音。",
        }.get(target, "负责医生已有交接，请核对后重新录音。")

        def require_same_target(expected: str | None) -> None:
            if authorize() != expected:
                raise WorkflowError(409, changed)

        voice_basis = await run_in_threadpool(authorize)
        if request.method != "POST":
            if not proof_header or headers.get(proof_header) != voice_basis:
                raise WorkflowError(409, changed)
            return Response(status_code=204)
        if voice is None or not voice.ready:
            raise WorkflowError(503, "语音转写暂不可用，可以继续打字。")
        if headers.get("content-type", "").lower() != "audio/wav":
            raise WorkflowError(415, "请使用当前页面的语音输入。")
        if not voice_slot.acquire(blocking=False):
            raise WorkflowError(429, "当前正在转写另一段录音，请稍后重试。")
        try:
            try:
                async with asyncio.timeout(12):
                    body = bytes(await _bounded_body(request, MAX_AUDIO))
            except TimeoutError:
                raise WorkflowError(408, "录音传输超时，可以重新录音或继续打字。") from None
            read_audio(body)
            if voice_basis is not None or target == "patient-guide":
                await run_in_threadpool(require_same_target, voice_basis)
            text = await run_in_threadpool(voice.transcribe, body)
            await run_in_threadpool(require_same_target, voice_basis)
            if not isinstance(text, str) or not text.strip() or len(text) > 1000:
                raise WorkflowError(422, "这段录音无法转写，可以重新录音或继续打字。")
        finally:
            voice_slot.release()
        return JSONResponse({"text": text, **({"basis": voice_basis} if voice_basis is not None else {})})

    return Starlette(lifespan=lifespan, middleware=[Middleware(BaseHTTPMiddleware, dispatch=boundary)], routes=[
        Route("/", index),
        Route("/comparison", comparison),
        Route("/studio.js", studio_script),
        Route("/studio.css", studio_styles),
        Route("/preparation", preparation),
        Route("/pilot.js", script),
        Route("/patient-timeline.js", patient_timeline_script),
        Route("/shared-history.js", shared_history_script),
        Route("/browser-ocr.js", browser_ocr_script),
        Route("/browser-ocr/{asset}", browser_ocr_asset),
        Route("/voice-input.js", voice_input_script),
        Route("/signed-reply-audio.js", signed_audio_script),
        Route("/print-followup.js", print_followup_script),
        Route("/voice-capture.js", voice_capture_script),
        Route("/followup.webmanifest", install_manifest),
        Route("/followup-worker.js", followup_worker),
        Route("/followup-{size}.png", app_icon),
        Route("/styles.css", styles),
        Route("/healthz", health),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/invite", invite, methods=["POST"]),
        Route("/api/bedside-invite", bedside_invite, methods=["POST"]),
        Route("/api/passkeys/status", passkey_status),
        Route("/api/passkeys/clear", passkey_clear, methods=["POST"]),
        Route("/api/passkeys/{purpose}/options", passkey_options, methods=["POST"]),
        Route("/api/passkeys/{purpose}/finish", passkey_finish, methods=["POST"]),
        Route("/api/hospital/roster", roster),
        Route("/api/hospital/preview", hospital_preview, methods=["POST"]),
        Route("/api/hospital/publish", hospital_publish, methods=["POST"]),
        Route("/api/logout", logout, methods=["POST"]),
        Route("/api/visits", overview),
        Route("/api/team/desk-search", desk_search, methods=["POST"]),
        Route("/api/team/plan-register", plan_register),
        Route("/api/team/callback-register", callback_register),
        Route("/api/team/handoff-register", handoff_register),
        Route("/api/terminal", team_terminal),
        Route("/api/terminal/previsit-skill", review_previsit_skill, methods=["GET", "POST"]),
        Route("/api/terminal/previsit-transfer", review_previsit_transfer, methods=["GET", "POST"]),
        Route("/api/terminal/tool-learning", review_tool_learning, methods=["GET", "POST"]),
        Route("/api/terminal/guide-improvements", review_guide_improvements, methods=["GET", "POST"]),
        Route("/api/terminal/staff", terminal_create, methods=["POST"]),
        Route("/api/terminal/scope", terminal_scope, methods=["POST"]),
        Route("/api/terminal/scope-team", terminal_scope_team, methods=["POST"]),
        Route("/api/terminal/reassign", terminal_reassign, methods=["POST"]),
        Route("/api/terminal/reassign-doctor", terminal_reassign_doctor, methods=["POST"]),
        Route("/api/terminal/reassign-receipt", terminal_handoff_receipt, methods=["GET"]),
        Route("/api/terminal/revoke-impact", terminal_revoke_impact, methods=["POST"]),
        Route("/api/terminal/revoke", terminal_revoke, methods=["POST"]),
        Route("/api/terminal/shift-window", terminal_shift_window, methods=["GET"]),
        Route("/api/terminal/handoff-question", terminal_handoff_question, methods=["POST"]),
        Route("/api/terminal/recovery", terminal_recovery, methods=["POST"]),
        Route("/api/studio", studio),
        Route("/api/studio/{visit}", studio_case),
        Route("/api/studio/{visit}/prepare", compare_sources, methods=["POST"]),
        Route("/api/studio/{visit}/{draft}/{operation}", studio_action, methods=["POST"]),
        Route("/api/visits", publish, methods=["POST"]),
        Route("/api/visits/{visit}", detail),
        Route("/api/visits/{visit}/appointment", patient_appointment),
        Route("/api/visits/{visit}/plan-history", patient_plan_history, methods=["GET", "POST"]),
        Route("/api/visits/{visit}/appointment-notice", write_appointment_notice, methods=["POST"]),
        Route("/api/visits/{visit}/revise", revise, methods=["POST"]),
        Route("/api/visits/{visit}/preview-his", preview_refresh, methods=["POST"]),
        Route("/api/visits/{visit}/refresh-his", refresh_hospital, methods=["POST"]),
        Route("/api/visits/{visit}/ask-plan", ask_plan, methods=["POST"]),
        Route("/api/visits/{visit}/contact-phone", patient_contact_phone),
        Route("/api/visits/{visit}/callback-contact", patient_callback_contact, methods=["GET", "POST"]),
        Route("/api/visits/{visit}/rebooking", rebook, methods=["POST"]),
        Route("/api/visits/{visit}/rebooking/manage", manage_rebooking, methods=["POST"]),
        Route("/api/visits/{visit}/compare-paper", compare_paper, methods=["POST"]),
        Route("/api/visits/{visit}/cancel", withdraw, methods=["POST"]),
        Route("/api/visits/{visit}/reissue", reissue, methods=["POST"]),
        Route("/api/visits/{visit}/action", action, methods=["POST"]),
        Route("/api/visits/{visit}/voice/{revision}/{target}", transcribe_voice, methods=["POST", "GET"]),
        Route("/api/visits/{visit}/deliver", nurse_invite, methods=["POST"]),
        Route("/api/visits/{visit}/bedside-code", bedside_code, methods=["POST"]),
        Route("/api/visits/{visit}/escalate", escalate, methods=["POST"]),
        Route("/api/visits/{visit}/report-draft", patient_report_draft, methods=["GET", "POST"]),
        Route("/api/visits/{visit}/checkins", checkins),
        Route("/api/visits/{visit}/checkins", checkin_record, methods=["POST"]),
        Route("/api/visits/{visit}/checkin-receipt", checkin_receipt, methods=["POST"]),
        Route("/api/visits/{visit}/checkins/review", checkin_review, methods=["POST"]),
        Route("/api/visits/{visit}/checkins/refer", checkin_refer, methods=["POST"]),
        Route("/api/visits/{visit}/checkins/reply", checkin_reply, methods=["POST"]),
        Route("/api/visits/{visit}/evidence", visit_evidence, methods=["POST"]),
        Route("/api/visits/{visit}/checkins/reply-draft", checkin_reply_draft, methods=["POST"]),
        Route("/api/visits/{visit}/checkins/reply-receipt", checkin_reply_receipt, methods=["POST"]),
        Route("/api/visits/{visit}/checkins/signed-reply/{checkin}", archived_checkin_reply, methods=["GET"]),
        Route("/api/visits/{visit}/checkins/signed-replies", archived_checkin_replies, methods=["GET"]),
        Route("/api/visits/{visit}/checkins/reply-open", open_checkin_reply, methods=["POST"]),
        Route("/api/visits/{visit}/checkins/reply-task", checkin_reply_task, methods=["GET", "POST"]),
        Route("/api/visits/{visit}/checkins/patient-signed-reply/{checkin}", patient_signed_checkin_reply, methods=["GET"]),
        Route("/api/visits/{visit}/checkins/amend", checkin_amend, methods=["POST"]),
        Route("/api/visits/{visit}/checkins/amend/action", checkin_amend_action, methods=["POST"]),
        Route("/api/visits/{visit}/cadence", cadence_sign, methods=["POST"]),
        Route("/api/visits/{visit}/cadence", cadence_status),
        Route("/api/visits/{visit}/cadence/pause", cadence_pause, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/report", cadence_report, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/skip", cadence_skip, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/patient-pause", cadence_patient_pause, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/patient-resume", cadence_patient_resume, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/action", cadence_action, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/reply-draft", review_reply_draft, methods=["POST"]),
        Route("/api/visits/{visit}/question-receipt", patient_question_receipt),
        Route("/api/visits/{visit}/question-answer-receipt", answer_receipt, methods=["POST"]),
        Route("/api/visits/{visit}/question-answer-open", open_question_answer, methods=["POST"]),
        Route("/api/visits/{visit}/question-history", patient_question_history, methods=["GET"]),
        Route("/api/visits/{visit}/question-draft", draft_answer, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/reply-receipt", confirm_cadence_reply, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/reply-history", cadence_reply_history, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/reply-evidence", cadence_reply_evidence, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/review-evidence", cadence_review_evidence, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/callback", cadence_callback, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/callback-suggestion", suggest_callback, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/callback-suggestion/{suggestion}", callback_suggestion_receipt, methods=["GET"]),
        Route("/api/visits/{visit}/cadence/callback-phone", nurse_callback_phone, methods=["POST"]),
        Route("/api/visits/{visit}/cadence/contact-receipt", cadence_contact_receipt, methods=["POST"]),
        Route("/api/visits/{visit}/device-reminders", device_reminders, methods=["GET", "POST"]),
        Route("/api/visits/{visit}/device-reminders/disable", disable_reminders, methods=["POST"]),
        Route("/api/visits/{visit}/guide", guide, methods=["POST"]),
        Route("/api/visits/{visit}/education", education, methods=["GET"]),
        Route("/api/visits/{visit}/education/{card}", education, methods=["GET"]),
        Route("/api/visits/{visit}/guide", guide_window, methods=["GET"]),
        Route("/api/visits/{visit}/response-window", response_window, methods=["POST"]),
        Route("/api/visits/{visit}/timeline", timeline_read),
        Route("/api/visits/{visit}/timeline/bookmark", timeline_bookmark, methods=["POST"]),
        Route("/api/visits/{visit}/timeline/ask", timeline_ask, methods=["POST"]),
        Route("/api/visits/{visit}/timeline/feedback", timeline_feedback, methods=["POST"]),
        Route("/api/visits/{visit}/timeline/memory", timeline_memory, methods=["GET", "POST"]),
        Route("/api/visits/{visit}/previsit", previsit_read),
        Route("/api/visits/{visit}/previsit/reports", previsit_reports),
        Route("/api/visits/{visit}/previsit/continuity", previsit_continuity),
        Route("/api/visits/{visit}/previsit/link", previsit_link, methods=["POST"]),
        Route("/api/visits/{visit}/previsit/unlink", previsit_unlink, methods=["POST"]),
        Route("/api/visits/{visit}/previsit/handoff-code", previsit_handoff_code, methods=["POST"]),
        Route("/api/visits/{visit}/previsit/{operation}", previsit_command, methods=["POST"]),
        Route("/api/visits/{visit}/summary", summary_preview),
        Route("/api/visits/{visit}/summary", sign_summary, methods=["POST"]),
        Route("/api/visits/{visit}/summary/{summary}/print", printed_summary),
        Route("/api/visits/{visit}/summary/{summary}/archive", archive_summary, methods=["GET", "POST"]),
        Route("/api/visits/{visit}/photo/{revision}", read_photo, methods=["POST"]),
    ])
