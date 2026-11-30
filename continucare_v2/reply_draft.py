"""Compose short reply suggestions from explicitly matched, checkable sources."""

import hashlib
import json
import re
from datetime import date

from .knowledge import RELEASE
from .store import WorkflowError

INTRO = r"(?:你好|您好|请问|我想问(?:一下)?|我想确认(?:一下)?)?"
APPOINTMENT = r"(?:这次|本次|我的)?(?:复诊|复查|就诊|门诊|预约|报到)?"
QUESTION_TYPES = {
    "day": re.compile(INTRO + APPOINTMENT + r"(?:是|在)?(?:哪天|几号|周几|什么时候|什么时候去)(?:去|来|复诊)?"),
    "time": re.compile(INTRO + APPOINTMENT + r"(?:是|在)?(?:几点(?:到|去|来|报到|开始)?|什么时间(?:到|报到)?|什么时候(?:到|报到)|上午还是下午)"),
    "place": re.compile(INTRO + APPOINTMENT + r"(?:是|在)?(?:哪|哪里|哪儿|在哪里|在哪儿|去哪(?:里|儿)|什么地方)(?:报到|复诊|就诊)?"),
    "preparation": re.compile(INTRO + APPOINTMENT + r"(?:需要|要)?(?:带什么|带哪些(?:东西|材料|资料)|准备什么|准备哪些(?:材料|资料))"),
}
REPORT = re.compile(
    INTRO + r"(?:上次说)?(?:有(?:一份|一项)?|我的|这次)?(?:检查)?(?:报告|结果)"
    r"(?:还没(?:出|出来)|没(?:出|出来))?[，,]?(?:我(?:该|要|可以)?)?(?:在哪(?:里|儿)?查|哪里查|怎么查|谁通知我|多久能查到)"
)


class ReplyDraftChanged(WorkflowError):
    def __init__(self):
        super().__init__(409, "拟稿依据已有变化，请核对最新记录。")


class ReplyPlanChanged(WorkflowError):
    def __init__(self):
        super().__init__(409, "随访安排已更新。请核对当前安排后再回复。")


class QuestionAssignmentChanged(WorkflowError):
    def __init__(self):
        super().__init__(409, "接手授权有变化。请重新读取问单后再办理。")


ReplyPlan = tuple[int, bool, str]


def followup_draft_basis(kind: str, actor: str, visit: str, assignment: str, evidence: object) -> str:
    proof = ["followup-reply-v1", kind, actor, visit, assignment, evidence]
    return hashlib.sha256(json.dumps(proof, separators=(",", ":")).encode()).hexdigest()


def followup_draft(basis: str, source: dict, *, detailed: bool, series: bool = False) -> dict:
    opening = "我看到了这几次随访近况。" if series else "我看到了你这次提交的近况。"
    if detailed:
        question = "和最近一次记录相比，如果现在有新的变化，请补充变化是什么、何时开始，以及现在是否还在持续。"
    else:
        question = "方便的话，请补充目前最困扰你的变化、何时开始，以及现在是否还在持续。"
    return {"text": opening + question, "source": source, "basis": basis}


def requested_fields(question: str) -> tuple[str, ...]:
    text = re.sub(r"\s+", "", question).rstrip("。！？?!，,")
    if REPORT.fullmatch(text):
        return ("report",)
    if not re.search(r"复诊|复查|就诊|门诊|预约|报到", text):
        return ()
    fields = []
    for part in re.split(r"[。！？?!，,；;]", text):
        match = next((name for name, pattern in QUESTION_TYPES.items() if pattern.fullmatch(part)), None)
        if not match:
            return ()
        if match not in fields:
            fields.append(match)
    return tuple(fields)


def compose_reply(fields: tuple[str, ...], state: dict | None, today: date, assignment: str) -> dict:
    if not fields:
        return {"text": "", "notice": "请先写下你确认的答复或需要补充的问题。"}
    if fields == ("report",):
        card = RELEASE.get("pending-results")
        if card and card.active(today):
            return {
                "text": "请把要查的检查名称和检查日期发给我们，科室可以据此核对报告进度和查询方式。",
                "source": {"label": card.title, "url": card.url},
            }
        return {"text": "", "notice": "请先核对报告和查询渠道。"}
    if not state or state.get("stopped") or state.get("appointment_status") not in {"current", "staff"}:
        return {"text": "", "notice": "复诊安排目前需要核对，请确认后再回复。"}

    slot = state.get("slot") or {}
    instruction = state.get("instruction", "")
    parts = []
    labels = {"day": "复诊日期", "time": "报到时间", "place": "报到地点"}
    missing = []
    for field in fields:
        if field == "preparation":
            if instruction:
                parts.append("出院计划里的准备说明是：" + instruction)
            else:
                missing.append("准备要求")
        elif slot.get(field):
            parts.append(labels[field] + "是" + slot[field] + "。")
        else:
            missing.append(labels[field])
    notice = "还需核对" + "、".join(missing) + "。" if missing else ""
    text = "\n".join(parts)
    if not text or len(text) > 800:
        return {"text": "", "notice": notice or "请选取计划里与本次问题有关的内容。"}
    proof = [state["id"], state["revision"], state["task"]["version"], assignment, fields,
             state["appointment_status"], slot, instruction]
    basis = hashlib.sha256(json.dumps(proof, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {
        "text": text, "basis": basis, "notice": notice,
        "source": {"label": state.get("provenance") or "已签署的出院安排"},
    }
