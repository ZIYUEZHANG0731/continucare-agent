"""Assess whether authorized evidence answers a visit-preparation question."""

import re
from threading import BoundedSemaphore

from .handoff_review import Planner
from .model_choice import choose

VERDICTS = ("supported", "unsupported", "uncertain")
REVIEW = """You judge SIGNED replies to a patient asking about paperwork for an upcoming visit.
Return only JSON {"decision":"supported"|"unsupported"|"uncertain"}. Each record is one clause.
requested=[] means ANY specific paperwork guidance answers the question. Otherwise check only
the requested categories. Topics name the paperwork. Signals describe that clause, not a patient:
- bring = explicit instruction to bring, upload or supply a document.
- waive = explicit instruction that no submission or additional copy is needed.
- complete = checklist fully supplied (consistent with waive). missing = explicitly missing (consistent with bring).
All four count as guidance. Same topic with opposing instructions is a conflict.
- ack or no signals alone: no guidance. Do not require a second instruction for these clauses.
- past or invalid: ignore that clause. All other clauses default to the upcoming visit.
- unclear, conditional or missing_context: an unresolved requirement or ambiguous reference.
Use supported for applicable guidance, uncertain for conflict, unresolved requirements or
partial coverage of nonempty requested. Use unsupported for no applicable guidance.
Do not infer new facts or decide whether the patient has finished preparing."""

# Only fixed category names cross the model boundary. No excerpts, identifiers or patient labels.
_DOCUMENTS = {
    "referral": r"转诊(?:单|书|证明|凭证|资料|申请)|介绍信|转介函|转介单",
    "payment": r"缴费|发票|收据|费用单|票据",
    "identity": r"身份证|证件|护照|户口(?:本|簿)",
    "insurance": r"医保|社保卡",
    "registration": r"挂号|预约(?:单|码|短信|凭条|号)|回执|就诊卡|诊疗卡|就诊码|凭条|号单",
    "notice": r"通知单|通知书",
    "checkin": r"签到(?:单|条|码)|报到(?:条|单|码)",
    "followup": r"随访卡|复诊卡|随访单",
    "discharge": r"出院(?:小结|记录|证明|单|资料|总结)",
    "results": r"报告|化验单|检验单|检查单|检验结果|检查结果",
    "imaging": r"影像|片子|胶片|光盘|拍片.{0,12}盘|影碟|磁共振片|[Xx]光片",
    "medication_list": r"处方|用药(?:清单|记录|表|单)|药单|药盒",
    "diary": r"(?:天|日)记录|记录(?:表|本|册|单)|日记|日志|测量表|登记表|随访表",
    "chart": r"病历|病案|门诊(?:本|册|记录|小结)|病史",
}
_MATERIAL = re.compile(r"委托书|申请表|扫描件|凭据|材料|资料|单据|原件|复印件|文件|纸质|清单|[摞张份]纸|信息表|表格|单子|卡片|回单|问卷|凭证|证明|册子|手册|[张份页]表|表单|照片|小结|第.{1,3}页")
_ACTION = re.compile(
    r"携带|(?:带|交).{1,16}(?:就行|即可)|带(?=报告|原件|复印件|照片|身份证|医保)|带(?:上|来|齐|好|着|回|去)|(?:请|记得|需|要|得|别忘了)带|出示|交给|备好|带(?=电子版|纸质)|补(?:交|齐|带|拍|传|发|上)|"
    r"提交|递交|装(?:入|进|包)|放入|放在|留在手机|写上|填写|签字|随身|一[起并]交|复印(?!件)|打印|拿上|拿来|交到|备齐|重(?:新)?(?:传|拍|交)|发来|上传"
)
_WAIVED = re.compile(r"(?:可以|请)?留在家|(?:无需|不必|不用|不需要|不要|不再需要|免于|免交|不缺).{0,7}(?:带|交|准备|提供|出示|补|传|打印|复印)")
_COMPLETE = re.compile(r"(?:核验|审核|复核|已)通过|已验收|已归档|(?:已|都|全部).{0,3}(?:备|收|交|传|带)齐|已核对过|内容完整|(?:全部|勾选|已经)完成|都打了勾|(?:上传|提交|登记)成功|齐(?:全|了|备|活)|(?:都|已经|现已)备好|不缺")
_MISSING = re.compile(r"(?:未|没)完成|(?:没|未)收到|空着|没填|未填|缺页|(?:只|尚|还|就|仍)(?:缺|少|差)|缺少|(?<!不)缺(?=首|末|第|背|正|反|一)")
_PART = re.compile(r"[一二三四五六七八九十几0-9]+[栏项]|几天|[两这]天|正面|背面|反面|另一面|首页|末页|第.{1,3}页|待补|原件|复印件|照片|电子版|纸质")
_REPORTED = re.compile(r"(?:已|已经|曾|刚)(?:上传|交|提交|传|补|带|打印)|[您你].{0,3}(?:上传|提交|带来|发来)的")
_REQUEST = re.compile(r"请|需要|麻烦|记得|务必|别忘|要带|要交|就行|即可")
_UNCLEAR = re.compile(
    r"像是|模糊|不太清楚|看不清|辨认不清|打不开|待复核|不确定|不清楚|不明确|不详|说不准|看情况|可能|能不能|要看情况|不一样|不一致|冲突|也许|暂定|似乎|或许|待定|是否|要不要|需不需要|[吗么？?]|"
    r"待.{0,6}(?:核|定|确认|通知|补)|尚未|未能|还没|无法|不能确定|不能确认|再问|请咨询|以.{0,8}为准|"
    r"需要核实|有待|另行|没说|并未|没让|没要求|没说要|不表示|没要|没叫|并非|不曾|不等于|不代表|不一定|没确定|还在核|未核|还没定|还是|另行通知|能否|须核对|不知|待确认"
)
_CONDITIONAL = re.compile(r"走.{1,5}窗口|如果|如(?:需(?!查询)|有|按|是)|若|除非|前提|视.{0,8}而定")
_CONTEXT = re.compile(r"(?:(?:没|未)(?:写|显示|标|注明|说清|确定|核实)|看不出|分不清|待查|还要核实|没弄清|无法辨认)|(?:其中|有)?一[张份本]看不清|那[份张本](?=重|再|补)|(?:其中|另|有)一[份张本].{0,9}(?:没|不|缺)|其中一[份张本]|指给|没看清")
_CANCEL = re.compile(r"作废|失效|撤销|点错|忽略|取消|更正为|不用再按|(?:家属|他人|别人)(?:的|那次).{0,6}(?:复诊|清单|资料)")
_RELAY = re.compile(r"关于.{0,32}问题|您?问的|你是说|您的意思|您是说|转给|转交|已转达")
_PAST = re.compile(r"上(?:一?次|回|周|月)|此前|之前|曾经|原先|以往|当时|原来|先前")
_INVALID = re.compile(
    r"过期|作废|取消|失效|不适用|不适合|撤销|已经改|不再有效|看不到|没法告诉|还没出|请忽略|"
    r"(?:成功|完成|提交|上传|收到|操作)(?:以|之)?后|(?:页面|界面).{0,6}显示|转交|转给|转达|问的是|不是让|并非要求|只是问|并非让"
)
_CURRENT = re.compile(r"本次|此次|这一?次|这回|本回|现在|这趟|今天|明天|复诊当天")
_RECEIPT = re.compile(r"收到|收悉|知悉|已阅|已读|已记录|已登记|登记了|登记好|已转|转交|回电|回拨|稍后|转达|联系您|转告|转给")
_SELF = re.compile(r"勾|备好|准备了|准备好|已带|装好|放进|带齐|收好|还缺|忘带|补交|已交|已上传|没带")
_FLAGS = {
    "bring": _ACTION, "waive": _WAIVED, "complete": _COMPLETE, "missing": _MISSING, "unclear": _UNCLEAR,
    "conditional": _CONDITIONAL, "missing_context": _CONTEXT, "invalid": _INVALID,
    "current": _CURRENT, "ack": _RECEIPT, "self_report": _SELF,
}


def _topics(text: str) -> set[str]:
    return {key for key, pattern in _DOCUMENTS.items() if re.search(pattern, text)}


def mentions_document(text: str) -> bool:
    return bool(_topics(text) or _MATERIAL.search(text))


def _clauses(text: str) -> list[dict]:
    """Keep action, polarity and time local to the document to which they apply."""
    rows = []
    last: set[str] = set()
    withdrawn = False
    for clause in re.findall(r"[^，。！？；,;!?]+[？?]?", re.sub(r"\s+", "", text)):
        topics = _topics(clause)
        if not topics and _PART.search(clause) and len(last) == 1:
            topics = last.copy()
        if not topics and _MATERIAL.search(clause):
            topics.add("paperwork")
        flags = {name for name, pattern in _FLAGS.items() if pattern.search(clause)}
        if ("ack" in flags or _REPORTED.search(clause)) and not _REQUEST.search(clause):
            flags.discard("bring")
        if _RELAY.search(clause):
            flags.add("invalid")
        if not topics and "complete" in flags and len(last) == 1:
            topics = last.copy()
        if _CANCEL.search(clause):
            # A retraction also invalidates preceding clauses until an explicit new instruction.
            for row in rows:
                row["signals"] = sorted(set(row["signals"]) | {"invalid"})
            withdrawn = True
            last = set()
        elif "current" in flags and "bring" in flags:
            withdrawn = False
        if withdrawn:
            flags.add("invalid")
        if not topics and len(last) == 1 and "waive" in flags:
            topics = last.copy()
        if "waive" in flags or ("complete" in flags and not _REQUEST.search(clause)):
            flags.discard("bring")
        if "missing" in flags and re.search(r"(?:没|未)收到", clause):
            flags -= {"unclear", "ack"}
        if "complete" in flags and re.search(r"[前后]?[一二三四五六七八九十0-9两]+项", clause) and not re.search(r"都|全部|这一项", clause):
            flags.discard("complete")
        if not topics and "unclear" in flags and len(last) == 1 and re.search(r"复核|确认|核实|清楚", clause):
            topics = last.copy()
        if "bring" in flags and re.search(r"就齐|才齐|才能|才算", clause):
            flags.discard("complete")
        # "Bring last month's report" is current. "Last month you brought a report" is not.
        past, action = _PAST.search(clause), _ACTION.search(clause)
        if past and "current" not in flags and not (action and action.start() < past.start()):
            # A previous document can be the object of today's instruction.
            previous_object = re.search(r"(?:把|将|带|拿|交).{0,3}(?:上次|上回|之前|上月)|(?:上次|上月|之前)的.{0,16}请", clause)
            if not previous_object and not flags & {"complete", "missing"}:
                flags.add("past")
        if re.search(r"(?:上次|上回|以前|之前).{0,16}(?:带|交|传)齐了", clause) and "current" not in flags:
            flags.add("past")
        if topics:
            last = topics
        if flags or topics:
            rows.append({"topics": sorted(topics), "signals": sorted(flags)})
    return rows


def _assess(rows: list[dict], requested: set[str], patient_report: bool) -> tuple[str, str]:
    pending = False
    material = any(row["topics"] or "missing_context" in row["signals"] for row in rows)
    mentioned: set[str] = set()
    checklist: set[str] = set()
    decisions: dict[str, str] = {}
    for row in rows:
        flags, topics = set(row["signals"]), set(row["topics"])
        if "invalid" in flags:
            continue
        if material and flags & {"conditional", "missing_context"}:
            pending = True
        if "past" in flags:
            pending |= bool("unclear" in flags and topics)
            continue
        if requested:
            topics &= requested
            mentioned.update(topics)
        if "unclear" in flags:
            pending |= bool(topics or decisions or flags & {"bring", "waive", "complete", "missing"})
            continue
        checklist.update(flags & {"complete", "missing"})
        if len(checklist) == 2 and (not topics or "paperwork" in topics or "paperwork" in decisions):
            return "uncertain", "conflict"
        useful = "self_report" in flags if patient_report else bool(flags & {"bring", "waive", "complete", "missing"})
        if not topics or not useful:
            continue
        direction = "omit" if flags & {"waive", "complete"} else "bring"
        for topic in topics:
            if topic in decisions and decisions[topic] != direction:
                return "uncertain", "conflict"
            decisions[topic] = direction
    if pending or (decisions and requested - decisions.keys()) or (mentioned and requested - mentioned):
        return "uncertain", "needs_check"
    if decisions:
        return "supported", "patient_record" if patient_report else "instruction"
    return "unsupported", "no_answer"


async def assess(question: str, step: dict, reviewer: Planner | None, slots: BoundedSemaphore, deadline: float) -> dict:
    """Keep the original evidence visible. A reviewer can withhold credit but never invent a hit."""
    requested = _topics(question)
    items = step["items"]
    # A retraction can refer to another reply. The order of same-time events is
    # insufficient to re-authorize the other instruction.
    if len(items) > 1 and any(_CANCEL.search(item["text"]) for item in items):
        return {"status": "uncertain", "reason": "conflict", "mode": "local"}
    rows = [row for item in items for row in _clauses(item["text"])]
    if len(rows) > 24:
        return {"status": "uncertain", "reason": "needs_check", "mode": "local"}
    status, reason = _assess(rows, requested, step["tool"] == "reports")
    mode = "local"
    if reviewer and step["tool"] == "replies":
        decision = await choose(reviewer, REVIEW, {"requested": sorted(requested), "records": rows},
                                VERDICTS, key="decision", slots=slots, deadline=deadline, timeout=2.5)
        mode = "model" if decision else "fallback"
        if decision is None or (status == "supported" and decision != status):
            status, reason = "uncertain", "disagreement" if decision else "unavailable"
    return {"status": status, "reason": reason, "mode": mode}
