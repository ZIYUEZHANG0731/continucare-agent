"""Join preparation progress and the patient's requested evidence without exporting their words."""

import json
import re
import time
from hashlib import sha256
from typing import NamedTuple

from starlette.concurrency import run_in_threadpool

from .discharge import appointment_question
from .handoff_review import Planner
from .model_choice import choose
from .pilot_rebooking import PATIENT_REBOOKING
from .preparation_memory import PreparationMemory
from .preparation_semantics import (
    INTENTS,
    INTERPRET,
    OTHER_PERSON,
    asks_for_payment,
    focus,
    mentions_document,
    route_projection,
)
from .route_lesson import (
    ACCEPT_METHODS,
    METHODS,
    RETRY_INTENTS,
    SECOND_READ,
    RoutePlanner,
    review_input,
)
from .semantic_references import reference_names
from .store import WorkflowError
from .timeline_workspace import MODEL_BUDGET, TimelineWorkspace

_CONTEXT = re.compile(r"复诊|复查|回诊|再去医院|下次去|看诊|门诊|诊前|预问诊|准备|材料|资料|带的东西|清单")
_PROGRESS_PLACE = re.compile(r"(?:办|做|弄|填|备|核对?|齐|对|查|走|进展|分别)到哪(?:儿|里|一?步)?")
_MISSING = re.compile(
    r"缺的|不缺|备得怎样|还得补|还(?:有.{0,10})?(?:缺|差|漏|少|剩|需要补|要补|得补)|缺(?:哪|啥|什|漏)|[漏落](?:掉|带|了|下)|"
    r"齐(?:了?[吗没]|不齐)|剩(?:下|哪|什么|啥)|(?:还|有)(?:得|要|需).{0,5}(?:哪|什么|啥)"
)
# A checklist has its own state vocabulary, separate from missing documents or a missing reply.
_CHECKLIST = re.compile(r"清单|材料|资料|证件|带的东西|单子|表格|[哪几][一几]?[项样份栏]")
_ITEM_STATE = re.compile(
    r"(?:还没|没有|没|未|已|待|得|还要|还需)(?:经|接着|继续|有)?"
    r"(?:齐|备|准备|带|交|补|弄|收拾|整理|办|做|装|填|完成|确认|选|勾|点|打勾|划|画)|"
    r"(?:打|点|选|划|画).{0,4}勾|勾(?:上|过|选|了|的)|[划画]掉|一半|空(?:着|白|的|项|栏)"
)
_REVIEW = re.compile(
    r"(?:核|对照|盘点|查|翻).{0,12}清单|准备(?:得|的)?(?:咋|情况|怎么样|如何|齐不齐)|"
    r"(?:该带|还要准备|还需要我准备)的东西|(?:收拾|准备|备)(?:得|的)?差不多|(?:备|装|交|带|整理)好(?:了?[吗没么嘛]|没有)|备[得的]怎么|准备进度|对(?:一对|一下)?清单|(?:核对|盘点|过一遍|对照).{0,6}(?:材料|资料|进度|清单)|"
    r"(?:没|未)(?:有)?(?:备好|备齐|准备|带齐|交齐|做完|办完|勾)"
)
# A document-specific question often omits the word "checklist". A plain request
# for the standard list still goes to the signed plan.
_DOCUMENT_REVIEW = re.compile(
    r"(?:审核|复核|核实|核验|核对|核一下|对照|确认|检查进度|通过|过了没|过关|需不需要补|有没收到|补交)|"
    r"(?:还|都|各|哪些|哪[一几]?[样页份张项]|是否|必须).{0,9}(?:携?带|准备|收拾|补|重拍|重新|交|印)|"
    r"(?:传|填|发|交|收|拍)(?:完|好|齐|了)|(?:还|都|已经).{0,5}(?:完|通过|存好)"
)
_EXCLUDED = re.compile(
    r"改[期约]|改时间|不是问|不想问|(?:别|不(?:必|要|用|需要))(?:[帮替给]我)?(?:查|看|带入|核对|盘点|整理|翻|找)|"
    r"停药|改药|剂量|加量|减量|要不要吃|能不能吃|该不该吃|用不用吃|怎么办|怎么治"
)
_CROSS = re.compile(r"跨科|(?:别|另|其[他它])的?(?:一?个)?(?:科|门诊)|[内外]科|五官科|转科|带入|共享|分享")
_CHANGES = re.compile(r"近况|更正|改过|上报|报过|报的|补过|补交|补充|补了|填了|传了|发过|提交|新情况|新变化")
_REPLIES = re.compile(
    r"(?<![这上哪下那])回(?:复(?!诊|查)|信|话|过|了|我|给)|答复|留言|怎么[回说]|答过|"
    r"(?:医生|大夫|护士|医护|团队).{0,7}(?:说|讲|交代|写的|嘱咐)"
)
_NO_MESSAGE = re.compile(
    r"(?:别(?!的|科)|不用|不必|不想|不要|无需|不需要|先不|暂不|不麻烦|不(?=发|转|写|拟|留|联系))"
    r"[^，。！？,!?]{0,9}(?:护士|联系|发|转|问|留言|草稿|拟稿)"
)


def requested_sources(question: str) -> tuple[str, ...] | None:
    """Reserve the compound workflow for progress checks. Ordinary lookups keep their existing routes."""
    text = focus(re.sub(r"\s+", "", question))
    if _EXCLUDED.search(text) or OTHER_PERSON.search(text) or asks_for_payment(text):
        return None
    # A reference to this visit may omit the word "复诊". Require evidence of
    # a document task or a request to review preparation before using that context.
    document = mentions_document(text)
    personal = re.search(r"这(?:次|回|趟|一趟)|本次|我(?:的|交|传|带|发|准备)|那[份项套张]", text)
    if not (_CONTEXT.search(text) or (personal and (document or _REPLIES.search(text)))
            or (document and _DOCUMENT_REVIEW.search(text) and _ITEM_STATE.search(text))):
        return None
    checklist = _CHECKLIST.search(text) and _ITEM_STATE.search(text)
    progress = re.search(r"[交核传补缺收审勾]|登记|算数|成功|完成|齐|待办|[备弄]好|哪[些份页张项]|够不够|全不全", text)
    # The presence of a document name or "which documents" alone is also
    # common in general questions about obtaining hospital records.
    visit = re.search(r"复诊|复查|回诊|看诊|预问诊|诊前|门诊|清单|准备", text)
    specific = document and (visit or personal or _ITEM_STATE.search(text)) and (
        _DOCUMENT_REVIEW.search(text) or _REPLIES.search(text) or progress
        or (personal and re.search(r"查|带|能用|凭|算", text))
    )
    staff_review = _REPLIES.search(text) and (progress or _DOCUMENT_REVIEW.search(text))
    if not (specific or staff_review or checklist or _MISSING.search(text) or _REVIEW.search(text) or _PROGRESS_PLACE.search(text)):
        return None
    # Separate asking how far the checklist has progressed from asking where to go.
    clauses = re.split(r"[，,。；;？?！!]", _PROGRESS_PLACE.sub("", text))
    for clause in clauses:
        if PATIENT_REBOOKING.search(clause) or (appointment_question(clause) == "appointment" and "联系" not in clause):
            return None
    return _explicit_sources(text)


def _explicit_sources(text: str) -> tuple[str, ...]:
    text = _NO_MESSAGE.sub("", text)
    return tuple(name for name, cue in (
        ("history", _CROSS), ("reports", _CHANGES), ("replies", _REPLIES),
    ) if cue.search(text))


class PreparationQuery(NamedTuple):
    required: tuple[str, ...]
    retry: str
    intent: str = ""
    deadline: float | None = None


def interpretation_input(question: str, *, recognized: bool) -> list[list[str]]:
    """Limit model routing to paperwork. Preserve direct lookups and explicit refusals."""
    text = focus(re.sub(r"\s+", "", question))
    if _EXCLUDED.search(text) or OTHER_PERSON.search(text) or PATIENT_REBOOKING.search(text):
        return []
    if any(appointment_question(part) == "appointment" for part in re.split(
            r"[，,。；;？?！!]", _PROGRESS_PLACE.sub("", text))):
        return []
    rows = route_projection(text)
    tokens = {word for row in rows for word in row}
    if len(rows) > 12 or sum(map(len, rows)) > 64:
        return []
    # Admit questions about unnamed items too. Leave task, sequence and actor
    # interpretation to the model instead of requiring a particular action verb.
    if recognized or reference_names(text) or tokens & {
        "paperwork", "list", "pack", "checkmark", "original", "physical", "copy",
    }:
        return rows
    subject = tokens & {"visit", "current", "staff", "mine", "addressee"}
    item = tokens & {"unspecified_item", "demonstrative", "digital", "extent", "part"}
    action = tokens & {"gap", "redo", "prepare", "carry", "upload", "supply", "review", "approval",
                       "sufficient", "received", "accepted", "fill", "sign", "print", "show"}
    return rows if (subject and item or action and (item or subject - {"mine", "addressee"})) else []


def _context(workspace: TimelineWorkspace, question: str, initial: dict, intent: str) -> str:
    # A retry or vote belongs to the reviewed configuration that issued it.
    fields = [question, initial, intent]
    if isinstance(workspace.planner, RoutePlanner):
        fields.append(("route", workspace.planner.approval))
    if approval := getattr(workspace.reviewer, "approval", ""):
        fields.append(approval)
    return sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _unpack(ticket: str) -> tuple[str, str]:
    # Restore the exact interpretation on retry. The ticket MAC also covers this value.
    kind, _, rest = ticket.partition(".")
    return (kind, rest) if kind in INTENTS and kind != "other" else ("", ticket)


async def interpret_preparation(
    workspace: TimelineWorkspace, interpreter: Planner, question: str, rows: list[list[str]],
    sources: tuple[str, ...] | None, retry: str,
) -> PreparationQuery | None:
    deadline = time.monotonic() + MODEL_BUDGET
    if retry:
        intent, retry = _unpack(retry)
        if not retry:
            raise WorkflowError(409, "请重新提问，再选择补查。")
    else:
        documents = reference_names(question)
        data = {"documents": documents, "clauses": rows}
        intent = await choose(interpreter, INTERPRET, data, INTENTS, key="intent",
                              slots=workspace.slots, deadline=deadline, timeout=2.5) or ""
        plan = workspace.planner
        if isinstance(plan, RoutePlanner) and plan.permits(documents, rows, intent):
            # Stay within the original time budget and retain the first
            # verdict if the model cannot review it. Never swap two tools.
            methods = ACCEPT_METHODS if plan.reconsider else METHODS
            review = await choose(interpreter, SECOND_READ + methods[plan.method], review_input(documents, rows),
                                  RETRY_INTENTS, key="intent",
                                  slots=workspace.slots, deadline=deadline, timeout=2.5)
            if review and (intent == "other" or review == "other"):
                intent = review
    if intent == "other" or (not intent and sources is None) or asks_for_payment(question):
        return None
    required = sources if sources is not None else _explicit_sources(focus(re.sub(r"\s+", "", question)))
    if intent in ("requirements", "verification") and "replies" not in required:
        required = (*required, "replies")
    return PreparationQuery(required, retry, intent, deadline)


def record_feedback(workspace: TimelineWorkspace, token: str, visit: str, revision: int,
                    question: str, result: str, basis: str) -> dict:
    if result not in {"yes", "no"}:
        raise WorkflowError(400, "请选择这条回复是否有帮助。")
    args = (token, visit, revision)
    context = ""
    validate = None
    if question:
        initial, validate = PreparationMemory(workspace.timeline, workspace.previsit).capture(*args)
        intent, basis = _unpack(basis)
        context = _context(workspace, question, initial, intent)
    with workspace.timeline.store.tx(write=True) as db:
        scope, latest = workspace.timeline.read(*args)
        if validate:
            validate(db)
        history = None
        if basis.startswith("h."):
            if not workspace.timeline.namespace:
                raise WorkflowError(409, "跨科记录已更新，请重新核对。")
            history = workspace._history(*args)
            basis = basis[2:]
        binding = workspace.feedback_context(*args, scope, latest["snapshot"], context, history=history)
        return workspace.learning.feedback(db, *args, namespace=workspace.timeline.namespace, helpful=result == "yes",
                                           basis=basis, context=binding)


async def review_preparation(
    workspace: TimelineWorkspace, token: str, visit: str, revision: int, question: str, required: tuple[str, ...],
    retry: str, intent: str = "", deadline: float | None = None,
) -> dict:
    args = (token, visit, revision)
    memory = PreparationMemory(workspace.timeline, workspace.previsit)
    initial, validate = await run_in_threadpool(memory.capture, *args)
    for item in initial["items"]:
        if item.get("notice"):
            return {"notice": item["notice"]}

    # An offer from this answer is valid only for this question and the same preparation progress.
    context = _context(workspace, question, initial, intent)
    plan = await workspace.ask(*args, "visit", retry, required=required, validate=validate, context=context,
                               question=question, intent=intent, deadline=deadline)
    steps = {step["tool"]: step for step in plan["steps"]}
    task = initial["task"]
    pending = [item["label"] for item in task["checklist"] if not item["checked"]]
    if task["status"] == "done":
        answer = "你已确认办妥本次准备。"
    elif pending:
        answer = "清单上还没勾选的有「" + "」「".join(pending) + "」。"
    else:
        answer = "本次清单已全部勾选。"
    if task["status"] == "waiting":
        answer += "已有留言在等回复，无需重复发送。"
    if initial["stage"] == "draft":
        answer += "诊前资料还没提交，可以接着填。"

    # The preparation projection includes the current plan and the permitted same-specialty carry.
    # An agenda fallback is the plan itself. Do not present either source twice.
    evidence = [step for name, step in steps.items() if name != "previous" and not (
        name == "agenda" and any(item.get("kind") == "plan" for item in step["items"])
    )]
    review = {
        "mode": plan["mode"], "team": initial["team"], "stage": initial["stage"], "items": initial["items"],
        "version": task["version"], "checked": [i["label"] for i in task["checklist"] if i["checked"]],
        "offers": plan["offers"] + plan.get("discovery", []), "retry": plan.get("retry"),
        "steps": evidence, "history_missing": "history" in required and "history" not in steps,
    }
    if "clarify" in plan:
        review["clarify"] = plan["clarify"]
    if "feedback" in plan:
        review["feedback"] = plan["feedback"]
    if intent:
        review["intent"] = intent
        for offer in review["offers"]:
            offer["retry"] = intent + "." + offer["retry"]
        for key in ("feedback", "retry"):
            if review.get(key):
                review[key] = intent + "." + review[key]
    response = {"answer": answer, "preparation": review}
    if not _NO_MESSAGE.search(re.sub(r"\s+", "", question)):
        if "联系" in question:
            response["contact"] = True
        if initial["team"] and task["status"] != "waiting":
            response["draft"] = question
    return response
