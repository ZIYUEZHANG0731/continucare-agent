"""Assess whether authorized evidence answers a visit-preparation question."""

import re
from threading import BoundedSemaphore

from .facility_notices import facility_notice
from .handoff_review import Planner
from .model_choice import choose
from .preparation_semantics import (
    DOCUMENTS,
    MATERIAL,
    OPERATIONS,
    SAME_ITEM,
    bind_reference,
    clauses,
    concepts,
    focus,
    project,
)
from .preparation_semantics import topics as _topics
from .reply_binding import (
    COMPARE,
    BindingReview,
    action_codes,
    asks_to_repeat,
    candidate,
    comparison,
    linked,
    matches,
    requested_clauses,
)
from .reply_recovery import blocks_earlier, different_task
from .semantic_references import ReferenceScope, reference_scope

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

_ACTION = re.compile(
    r"携带|(?:带|交).{1,16}(?:就行|即可)|带(?=报告|原件|复印件|照片|身份证|医保)|带(?:上|来|齐|好|着|回|去)|(?:请|记得|需|要|得|别忘了)带|出示|交给|备好|带(?=电子版|纸质)|补(?:交|齐|带|拍|传|发|上)|"
    r"提交|递交|装(?:入|进|包)|放入|放在|留在手机|写上|填写|签字|签名|随身|一[起并]交|复印(?!件)|打印|拿上|拿来|交到|备齐|重(?:新)?(?:传|拍|交)|发来|上传"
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
_CONDITIONAL = re.compile(r"走.{1,5}窗口|的话|如果|如(?:需(?!查询)|有|按|是)|若|除非|前提|视.{0,8}而定")
_CONTEXT = re.compile(r"(?:(?:没|未)(?:写|显示|标|注明|说清|确定|核实)|看不出|分不清|待查|还要核实|没弄清|无法辨认)|(?:其中|有)?一[张份本]看不清|那[份张本](?=重|再|补)|(?:其中|另|有)一[份张本].{0,9}(?:没|不|缺)|其中一[份张本]|指给|没看清")
_CANCEL = re.compile(r"作废|失效|撤销|撤回|点错|忽略|取消|更正为|不用再按|(?:家属|他人|别人)(?:的|那次).{0,6}(?:复诊|清单|资料)")
_CHANGE = re.compile(r"改成|改为|换成|调整|更改|变更|有变|按(?:照)?新(?:的)?(?:要求|通知|安排)")
_RELAY = re.compile(r"关于.{0,32}问题|您?问的|你是说|您的意思|您是说|转给|转交|已转达")
_PAST = re.compile(r"上(?:一?次|回|周|月)|此前|之前|曾经|原先|以往|当时|原来|先前")
_INVALID = re.compile(
    r"过期|作废|取消|失效|不适用|不适合|撤销|已经改|不再有效|看不到|没法告诉|还没出|请忽略|"
    r"(?:成功|完成|提交|上传|收到|操作|通过|合格|验收|收齐)(?:以|之)?后|(?:页面|界面).{0,6}显示|转交|转给|转达|问的是|不是让|并非要求|只是问|并非让"
)
_CURRENT = re.compile(r"本次|此次|这一?次|这回|本回|现在|这趟|今天|明天|复诊当天")
_RECEIPT = re.compile(r"收到|收悉|知悉|已阅|已读|已记录|已登记|登记了|登记好|已转|转交|回电|回拨|稍后|转达|联系您|转告|转给")
_SELF = re.compile(r"勾|备好|准备了|准备好|已带|装好|放进|带齐|收好|还缺|忘带|补交|已交|已上传|没带")
_FLAGS = {
    "bring": _ACTION, "waive": _WAIVED, "complete": _COMPLETE, "missing": _MISSING, "unclear": _UNCLEAR,
    "conditional": _CONDITIONAL, "missing_context": _CONTEXT, "invalid": _INVALID,
    "current": _CURRENT, "ack": _RECEIPT, "self_report": _SELF,
}


_AUTHOR = re.compile(r"(?<![给向找])(?:我(?!院)|医护|护士|医生|团队|院方)")
_ADDRESSEE = re.compile(r"请|建议|嘱咐|提醒|要求|告知|通知|(?<![替为帮])[您你]|患者")


def _staff_action(clause: str) -> bool:
    """A signed promise to do paperwork is not a direction to the patient."""
    action = _ACTION.search(clause)
    if not action:
        return False
    prefix = clause[:action.start()]
    if re.search(r"(?:我|护士|医生|团队|院方)(?:将|负责|会|来|给您|给你|为您|为你|代您|替您)*$", prefix):
        return True
    return bool(_AUTHOR.search(prefix) and not _ADDRESSEE.search(prefix))


def _clauses(text: str, *, semantic: bool = False, scope: ReferenceScope | None = None) -> list[dict]:
    """Keep action, polarity and time local to the document to which they apply."""
    if semantic and facility_notice(text):
        # A pending facility decision is not a pending instruction. Preserve
        # the reply's position; the patient still receives the signed original.
        return [{"topics": [], "signals": [], "concepts": ["logistics"]}]
    rows = []
    last: set[str] = set()
    withdrawn = False
    for clause in clauses(text):
        topics = scope.topics(clause) if scope else _topics(clause)
        if not topics and _PART.search(clause) and len(last) == 1:
            topics = last.copy()
        if not topics and MATERIAL.search(clause):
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
        if not semantic and not topics and len(last) == 1 and "waive" in flags:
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
            if not previous_object:
                flags.add("past")
        if re.search(r"(?:上次|上回|以前|之前).{0,16}(?:带|交|传)齐了", clause) and "current" not in flags:
            flags.add("past")
        words = concepts(clause)
        if "other_person" in words:
            flags.add("invalid")
        if semantic:
            # A time-only opening clause scopes the following statement. Do
            # not propagate a historical action or a date describing a record.
            if (rows and "past" in rows[-1]["signals"] and not rows[-1]["topics"]
                    and set(rows[-1]["concepts"]) <= {"past", "visit", "logistics"}
                    and "current" not in words and "current" not in flags):
                flags.add("past")
            # A replacement may name the new item without saying which older
            # instruction it supersedes. Generic contrasts alone are not changes.
            if (_CHANGE.search(clause) or "edit" in words) and (
                not topics or "paperwork" in topics or re.search(r"(?:要求|通知|安排)(?:已(?:经)?)?(?:改|换|变|调)", clause)
            ):
                flags.add("unclear")
            if "which" in words and ("by" in words or "responsible" in words) and "review" in words:
                flags.add("unclear")
            if _staff_action(clause):
                flags.add("invalid")
            if "none_needed" in words and (set(words) & OPERATIONS.keys() or "redo" in words):
                flags.discard("bring")
                flags.add("waive")
            if {"modifier", "upload"}.issubset(words) and not _REQUEST.search(clause):
                flags.discard("bring")
            # A short continuation can have one subject in this reply. Never carry
            # across a retraction, a competing subject, or a different reply.
            if (not topics and len(last) == 1 and rows and set(rows[-1]["topics"]) == last
                    and not {"past", "invalid", "conditional"}.intersection(rows[-1]["signals"])
                    and flags & {"bring", "waive"} and "invalid" not in flags
                    and re.search(r"(?:带[来上去]?|携带|拿来|上传|填写?|提交|交|补)(?:就行|即可)?$", clause)):
                topics = last.copy()
            # An opposing instruction with an omitted subject can veto a
            # conclusion within this reply. It must never supply a new fact.
            if (not topics and len(last) == 1 and flags & {"bring", "waive"}
                    and "invalid" not in flags and "past" not in flags):
                opposite = "bring" if "waive" in flags else "waive"
                actions = {OPERATIONS[w] for w in words if w in OPERATIONS}
                for previous in reversed(rows):
                    if (last.intersection(previous["topics"]) and opposite in previous["signals"]
                            and not {"past", "invalid"}.intersection(previous["signals"])
                            and any(OPERATIONS.get(w) in actions for w in previous["concepts"])):
                        flags.add("unclear")
                        break
            # The source is a signed reply, even when it uses the same verbs as a self-report.
            flags.discard("self_report")
        else:
            words = []
        if topics:
            last = topics
        if flags or topics or words:
            row = {"topics": sorted(topics), "signals": sorted(flags)}
            if semantic:
                row["concepts"] = words
            rows.append(row)
    return rows


_FORMATS = frozenset({"original", "copy", "digital", "physical"})


def _assess(rows: list[dict], requested: set[str], patient_report: bool) -> tuple[str, str]:
    pending = False
    material = any(row["topics"] or "missing_context" in row["signals"] for row in rows)
    mentioned: set[str] = set()
    checklist: set[str] = set()
    decisions: dict[str, list[tuple[frozenset[str], str, set[str]]]] = {}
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
        formats = _FORMATS.intersection(row.get("concepts", ()))
        actions = {OPERATIONS[word] for word in row.get("concepts", ()) if word in OPERATIONS}
        for topic in topics:
            prior = decisions.setdefault(topic, [])
            for variants, action, earlier in prior:
                # Requiring a physical copy and waiving online submission can coexist.
                if actions and earlier and earlier.isdisjoint(actions):
                    continue
                # "Bring the original, omit the copy" is consistent. An unqualified
                # instruction applies to all variants and may still contradict either.
                if action != direction and (not formats or not variants or variants & formats):
                    return "uncertain", "conflict"
            prior.append((formats, direction, actions))
    if pending or (decisions and requested - decisions.keys()) or (mentioned and requested - mentioned):
        return "uncertain", "needs_check"
    if decisions:
        return "supported", "patient_record" if patient_report else "instruction"
    return "unsupported", "no_answer"


RELATION = """Review signed replies for a patient's current visit paperwork question.
Return only JSON {"decision":"supported"|"unsupported"|"uncertain"}.
Check document_match FIRST. If disjoint, return unsupported. If partial, return uncertain.
Open means any specific guidance can help. Full means check ALL requested items.
Topics reflect local identity checks: specific_document is a named item, different_document is
a different item even if its broad category appears in concepts. Treat signals as clues.
Reconstruct the question from the ordered clauses and test the signed words against it.
Distinguish a choice between alternatives from two separate requests.
Read clauses in order. Distinguish current requests from completed actions or modifiers
describing the document. mine denotes the speaker. Staff acting for a patient is not a patient task.
A choice can be answered by a specific selection. A historical action describes context unless
the patient asks about its result. A past modifier on a document can indicate its origin.
It does not make a current instruction historical. Read the requested action and its outcome separately. A patient may be told they need not act because staff will.
Ignore invalid or past guidance, relayed questions and generic acknowledgements.
No applicable answer or only a different task: unsupported.
Unclear, pending, conflicting, incomplete or conditional guidance: uncertain.
Definite instructions, waivers, missing items or confirmation for the current request: supported.
Carrying, filling and submitting are separate tasks. Approval and receipt require their own outcome.
Never infer that preparation is complete from an instruction."""


ACTION_REVIEW = """核对所问操作是否有署名依据。只返回 JSON {"decision":"unsupported"|"uncertain"|"supported"}。
先比较 requested_actions（当前提问的操作）与 reply_actions（按回复分组的操作）。
把两边的动词一一配对，再看 question 与 replies 的完整语境。如果没有对应操作，选 unsupported。
操作词是 carry 携带、show 出示、print 打印、capture 拍摄、upload 上传、supply 递交、fill 填写、sign 签字。
只在操作词之间比较。忽略 signals 中的 bring 分类标签。document_match 仅核对文件名称。
第三步，按以下顺序判断。
- 回复都没有谈到患者所问的操作，选 unsupported。要求做别的事不能说明患者所问的事要做或免做。
- 提及该操作但仍待确认、有条件或相互冲突，选 uncertain。
- 只有对该操作有明确要求或免除时，选 supported。"""


def _document_match(requested: set[str], rows: list[dict]) -> str:
    """Coverage is about document identity only. Content still needs review."""
    if not requested:
        return "open"
    named = {topic for row in rows for topic in row["topics"]}
    if requested <= named:
        return "full"
    return "partial" if requested & named else "disjoint"


def _asks_about_result(parts: list[list[str]]) -> bool:
    """An earlier action can be context for a question about what is visible now."""
    if len(parts) < 2:
        return False
    last = set(parts[-1])
    return bool(last & {"question", "can"} and last & {"acknowledge", "lookup"}
                and not last & (OPERATIONS.keys() | {"need", "request", "which"})
                and any(set(part) & OPERATIONS.keys() for part in parts[:-1]))


def _ground(row: dict, intent: str, query: set[str], repeat_request: bool, outcome: bool) -> dict:
    """Possible relations the model may confirm. No fragment can borrow another one's action."""
    flags, words = set(row["signals"]), set(row["concepts"])
    if flags & {"invalid", "past", "missing_context", "conditional", "unclear"}:
        return row
    if words & {"unclear", "question", "condition", "withdrawn", "pending", "forward", "other_person"}:
        return {**row, "signals": sorted(flags | {"unclear"})}
    if "not" in words and not flags & {"waive", "missing"}:
        return {**row, "signals": sorted(flags | {"unclear"})}
    if not flags & {"bring", "waive", "complete", "missing"} and row["topics"]:
        if "none_needed" in words and words & {"carry", "supply", "upload", "redo", "show", "prepare"}:
            flags.add("waive")
        elif words & {"accepted", "ready"} and not words & {"need", "request", "can", "gap"}:
            flags.add("complete")
        elif "gap" in words and not words & {"can", "request", "need"}:
            flags.add("missing")
        elif (words & OPERATIONS.keys() or "redo" in words) and (
                words & {"need", "request", "sufficient"} and not words & {"received", "done", "past"}):
            flags.add("bring")
    approval = bool({"approval", "accepted"} & query)
    if outcome or approval or (intent == "verification" and not repeat_request
                    and not ({"redo", "upload"} & query and "none_needed" in words)):
        flags -= {"bring", "waive"}
        if approval and "accepted" not in words:
            flags.discard("complete")
        elif not approval and ("received" in query or "received" in words):
            if ("received" in words and row["topics"] and "missing" not in flags
                    and not words & {"staff_said", "tell", "acknowledge", "request"}):
                flags.add("complete")
            elif "accepted" not in words:
                flags.discard("complete")
    return {**row, "signals": sorted(flags)}


def _variants(words: list[str]) -> set[tuple[str, str]]:
    """Keep each requested format attached to its own document."""
    named = set(words) & DOCUMENTS.keys()
    current = next(iter(named)) if len(named) == 1 else ""
    pairs = set()
    for word in words:
        if word in DOCUMENTS:
            current = word
        elif word in _FORMATS:
            pairs.add((current, word))
    return pairs


def _operations(part: list[str], *, question: bool) -> list[tuple[set[str], str]]:
    """Pair alternating verb and document groups in either order. Keep shared verbs."""
    words = set(part)
    if question and not words & {"need", "can", "question", "which", "how", "request"} and words & {
        "done", "past", "completed_action",
    }:
        return []
    groups: list[tuple[bool, set[str]]] = []
    for i, word in enumerate(part):
        subject = word in DOCUMENTS
        if not subject:
            # Relative clauses describe an item or source, not a requested operation.
            rest = part[i + 1:i + 3]
            if (word not in OPERATIONS or (rest and rest[0] in {"modifier", "my_report"})
                    or rest == ["completed_action", "modifier"]):
                continue
            word = OPERATIONS[word]
        if not groups or groups[-1][0] != subject:
            groups.append((subject, set()))
        groups[-1][1].add(word)
    if len(groups) % 2:
        verbs = {v for subject, values in groups if not subject for v in values}
        return [(words & DOCUMENTS.keys(), verb) for verb in verbs]
    pairs = []
    for (subject, a), (_, b) in zip(groups[::2], groups[1::2], strict=True):
        names, actions = (a, b) if subject else (b, a)
        pairs.extend((names, action) for action in actions)
    return pairs


def _covers_request(question: list[list[str]], rows: list[dict], requested: set[str]) -> bool:
    question = requested_clauses(question)
    query = {word for part in question for word in part}
    # A named document is not enough if the predicate of the patient's
    # outcome question was lost. A packing instruction cannot restore it.
    for part in question:
        if {"need", "unknown", "question"} <= set(part) and "unknown" in part[part.index("need") + 1:] and not (
            set(part) & (OPERATIONS.keys() | _FORMATS | {"received", "accepted", "approval", "gap", "ready"})
        ):
            return False
        if {"unknown", "completed_action", "question"} <= set(part) and not (
            set(part) & (OPERATIONS.keys() | {"received", "accepted", "approval", "ready", "gap", "sufficient"})
        ):
            return False
    # If both sides lost context and there is no shared subject, an apparent
    # completion may refer to another visit. Keep the original for the patient.
    if (not requested and "unknown" in query and not query & {"paperwork", "list", "my_report", "checkmark"}
            and any("complete" in row["signals"] and "unknown" in row["concepts"] for row in rows)):
        return False
    relevant = [row for row in rows if (not requested or requested.intersection(row["topics"]))
                and _assess([row], set(), False)[0] == "supported"]
    if not relevant or requested - {name for row in relevant for name in row["topics"]}:
        return False
    operations = [pair for part in question for pair in _operations(part, question=True)]
    # Keep each action and format on the same evidence clause, even in
    # multi-document questions. A receipt can establish submission only.
    if asks_to_repeat(question):
        relevant = [row for row in relevant if {"bring", "waive"}.intersection(row["signals"])]
        if not relevant:
            return False
        # A receipt can cover submission in general. A repeated instruction
        # needs the actual operation, including upload versus handing it in.
        explicit = set(question[-1]) & OPERATIONS.keys()
        if not explicit.issubset({word for row in relevant for word in row["concepts"]}):
            return False
    # A broad family is useful for retrieval. Explicitly different delivery
    # channels or presentation methods cannot confirm a specific request.
    if len(operations) == 1 and len(requested) == 1:
        specific = query & OPERATIONS.keys()
        instructions = [row for row in relevant if {"bring", "waive"}.intersection(row["signals"])]
        # Generic submission can include an upload. An explicitly
        # located hand-in is insufficient for an online request.
        generic = specific == {"upload"} and any(
            "supply" in r["concepts"] and not {"logistics", "physical"}.intersection(r["concepts"])
            for r in instructions
        )
        if len(specific) == 1 and instructions and not generic and not any(
            specific.intersection(row["concepts"]) for row in instructions
        ):
            return False
    facts: list[tuple[dict, list[tuple[set[str], str]]]] = []
    for row in relevant:
        actions = _operations(row["concepts"], question=False)
        if len(operations) == 1 and {"complete", "missing"}.intersection(row["signals"]):
            actions.append((set(row["topics"]), "submit"))
        facts.append((row, [(names or set(row["topics"]), verb) for names, verb in actions]))
    for names, group in operations:
        answered = {name for _, actions in facts for topics, verb in actions if group == verb for name in topics}
        if not answered or names - answered:
            return False
    if {"approval", "accepted"} & query:
        approved = [r for r in relevant if "accepted" in r["concepts"] and "complete" in r["signals"]]
        if not approved or requested - {name for r in approved for name in r["topics"]}:
            return False
    formats = {pair for part in question for pair in _variants(part)}
    if not formats:
        return True
    answered = set()
    for row, actions in facts:
        # A clause with several forms and operations cannot be treated as
        # the Cartesian product of its verbs and formats.
        if len({verb for _, verb in actions}) > 1 and len(_FORMATS.intersection(row["concepts"])) > 1:
            continue
        for topic, form in _variants(row["concepts"]):
            if not topic and len(row["topics"]) == 1:
                topic = row["topics"][0]
            wanted = {verb for names, verb in operations if not names or topic in names}
            supplied = {verb for names, verb in actions if topic in names}
            if wanted <= supplied:
                answered.update({(topic, form), ("", form)})
    return formats <= answered


def _resolve(rows: list[dict], requested: set[str], decision: str) -> tuple[str, str]:
    status, reason = _assess(rows, requested, False)
    if status == "uncertain":
        return status, reason
    if decision == "uncertain":
        return "uncertain", "needs_check"
    if decision == "unsupported":
        return ("uncertain", "disagreement") if status == "supported" else ("unsupported", "no_answer")
    return status, reason


def conflicting_replies(question: str, recent: list[dict], earlier: list[dict]) -> bool:
    """Use the next page only to veto a conclusion, never to establish one."""
    scope = reference_scope(focus(question))
    if scope.ambiguous or not scope.requested:
        return False
    older = [_clauses(item["text"], semantic=True, scope=scope) for item in earlier]
    if not any(scope.requested.intersection(row["topics"]) for reply in older for row in reply):
        return False
    latest = [_clauses(item["text"], semantic=True, scope=scope) for item in recent]
    rows = [row for reply in latest + older for row in reply]
    # A cancellation predating the instruction cannot revoke it. Nor
    # should it open an unrelated page before the patient chooses to.
    seen = False
    for item, reply in reversed(list(zip(recent + earlier, latest + older, strict=True))):
        named = {topic for row in reply for topic in row["topics"]}
        relevant = bool(scope.requested & named)
        if _CANCEL.search(item["text"]) and (relevant or (seen and not named - {"paperwork"})):
            return True
        seen |= relevant
    return _assess(rows, scope.requested, False)[1] == "conflict"


async def assess(question: str, step: dict, reviewer: Planner | None, slots: BoundedSemaphore, deadline: float,
                 *, intent: str = "", evidence: dict | None = None) -> dict:
    """Only signed evidence may be interpreted by a model. Always preserve the originals."""
    question = focus(question)
    items = step["items"]
    if len(items) > 1 and any(_CANCEL.search(item["text"]) for item in items):
        return {"status": "uncertain", "reason": "conflict", "mode": "local"}
    signed = step["tool"] == "replies"
    semantic = bool(signed and intent and reviewer)
    question_rows = project(question)
    query = {word for row in question_rows for word in row}
    bound = bind_reference(question, items)
    if bound is None and semantic and evidence is not None and "other_person" not in query:
        evidence["clarify"] = "document"
    if "other_person" in query or bound is None or (bound and not semantic):
        return {"status": "uncertain", "reason": "needs_check", "mode": "local"}
    scope = reference_scope(question) if signed else None
    if scope and (scope.ambiguous or (SAME_ITEM in scope.requested and not semantic)):
        if semantic and evidence is not None:
            evidence["clarify"] = "document"
        return {"status": "uncertain", "reason": "needs_check", "mode": "local"}
    requested = scope.requested if scope else _topics(question)
    if bound and SAME_ITEM not in requested:
        return {"status": "uncertain", "reason": "needs_check", "mode": "local"}
    replies = [_clauses(item["text"], semantic=signed, scope=scope) for item in items]
    rows = [row for reply in replies for row in reply]
    if len(rows) > 24 or sum(len(row.get("concepts", ())) for row in rows) > 160:
        return {"status": "uncertain", "reason": "needs_check", "mode": "local"}
    status, reason = _assess(rows, requested, step["tool"] == "reports")
    mode = "local"
    if reviewer and signed:
        if semantic:
            repeat_request = asks_to_repeat(question_rows)
            outcome = _asks_about_result(question_rows)
            replies = [[_ground(row, intent, query, repeat_request, outcome) for row in reply] for reply in replies]
            rows = [row for reply in replies for row in reply]
            observations = {"document_match": _document_match(requested, rows), "intent": intent,
                            "question": question_rows, "requested": sorted(requested), "replies": replies}
            if evidence is not None:
                evidence.update(observations)
        else:
            records = [{"topics": row["topics"], "signals": row["signals"]} for row in rows
                       if row["topics"] or row["signals"]]
            observations = {"requested": sorted(requested), "records": records}
        prompt = RELATION if semantic else REVIEW
        model_input = observations
        if semantic and isinstance(reviewer, BindingReview) and reviewer.compare and (actions := comparison(observations)):
            prompt += COMPARE
            model_input = {**observations, **actions}
        elif semantic and evidence is not None and len(items) > 1 and different_task(observations):
            prompt = ACTION_REVIEW
            model_input = {**observations, **action_codes(observations)}
        decision = await choose(reviewer, prompt, model_input, VERDICTS, key="decision",
                                slots=slots, deadline=deadline, timeout=2.5)
        mode = "model" if decision else "fallback"
        if decision is None:
            status, reason = "uncertain", "unavailable"
        elif semantic and reason != "conflict":
            status, reason = _resolve(rows, requested, decision)
            if decision == "supported" and status == "unsupported" and isinstance(reviewer, BindingReview):
                link = candidate(observations, items)
                if link and any(matches(rule, link.features) for rule in reviewer.bindings):
                    replies = linked(replies, link)
                    rows = [row for reply in replies for row in reply]
                    status, reason = _resolve(rows, requested, decision)
        elif status == "supported" and decision != status:
            status, reason = "uncertain", "disagreement"
    if signed and (status == "supported" or reason == "disagreement") and not _covers_request(
        question_rows, rows, requested,
    ):
        if semantic and reason == "disagreement":
            status, reason = "unsupported", "no_answer"
        else:
            status, reason = "uncertain", "needs_check"
    # Replies arrive newest first. An unscoped change or unresolved notice
    # blocks reliance on an older instruction, even within the same page.
    if signed and requested and status == "supported":
        for i, reply in enumerate(replies[:-1]):
            if blocks_earlier(reply) and any(
                requested.intersection(row["topics"]) for older in replies[i + 1:] for row in older
            ):
                status, reason = "uncertain", "needs_check"
                break
    return {"status": status, "reason": reason, "mode": mode}
