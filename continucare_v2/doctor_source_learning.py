"""Resolve one affirmative doctor readback against reviewed names or learned cue pairs."""

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from .clinical_rag import (
    FOLLOWUP_MATERIAL,
    MEDICAL_DECISION,
    RECORD_DOCUMENT_SCOPE,
    RESULT_REQUEST,
    TOPIC_WORD,
)
from .clinical_records import RecordKind

RELEASE = Path(__file__).with_name("data") / "doctor_source_names.json"
CANONICAL = {"record": "出院病历", "followup": "院内随访问卷"}
DOCUMENT = (r"(?:出院|离院|出区|离科|住院|院内|院后|病房|回访|回电|回拨|电话|随访|复诊)"
            r"(?:交代|交接|说明|登记|回访|随访|问答|联系|小结|记录|调查|病情){0,2}"
            r"(?:病历|问卷|记录|摘要|小结|单|表|簿|册|页|本)")
ACTION = r"(?:查一下|查查|查看|查|找一下|找找|找|看一下|看看|看|核对一下|核对|调阅)"
POLITE = r"(?:麻烦(?:你)?|请你|请|帮我)?"
FIELD = r"(?:原话|原文|原值|原始数值|读数|数值|记录|出处|来源|怎么记的|是多少)"
TAIL = rf"(?:的)?(?:{FIELD}(?:(?:和|及|、){FIELD})?)?(?:呢|吗)?[。?]?"
FRAMES = (
    re.compile(rf"{POLITE}(?:只)?{ACTION}?(?P<doc>{DOCUMENT})(?:里的?|中的?|上的?|的)(?P<topic>{TOPIC_WORD}){TAIL}"),
    re.compile(rf"{POLITE}(?:只)?(?:从|在)(?P<doc>{DOCUMENT})(?:里|中|上)?{ACTION}(?P<topic>{TOPIC_WORD}){TAIL}"),
)


# When the clinician starts with the metric or mentions the row before the action,
# accept only readback language around one document and one unambiguous metric.
DOC_NAME = re.compile(DOCUMENT)
METRIC = re.compile(rf"(?:血清|血浆|尿液)(?:肌酐|尿素氮|白蛋白|总蛋白)|血肌酐|{TOPIC_WORD}|血氧")
READBACK_WORDS = re.compile(
    r"(?:请你|请|麻烦你?|劳烦|劳驾|帮我|给我|我想|把|从|在|的|里|中|上|所|那(?:一)?(?:行|项|条|栏|个格子)|"
    r"原先|原始|实际|当时|现在|原数|原值|原文|原话|原句|数值|读数|出处|位置|内容|"
    r"写|记|填|登|是|哪一句|哪一行|多少|是什么|怎么|"
    r"核对|核实|核|调出来|调阅|列出|抄|翻|查|看|找|一下|一遍|下|给|呢|吗|吧|[、,。?!\s])+"
)
READBACK_INTENT = re.compile(r"核|调|列出|抄|翻|查|看|找|原[文话句值数]|读数|出处|哪一[句行]|多少")


def source_slot(question: str) -> tuple[str, str] | None:
    normalized = unicodedata.normalize("NFKC", question).strip().casefold()
    for frame in FRAMES:
        if match := frame.fullmatch(normalized):
            return match["doc"], match["topic"]
    documents = list(DOC_NAME.finditer(normalized))
    metrics = list(METRIC.finditer(normalized))
    if len(documents) == 1 and len(metrics) == 1:
        document, metric = documents[0], metrics[0]
        first, second = sorted((document, metric), key=lambda m: m.start())
        if first.end() <= second.start():
            remainder = " ".join((normalized[:first.start()], normalized[first.end():second.start()], normalized[second.end():]))
            if READBACK_INTENT.search(remainder) and READBACK_WORDS.fullmatch(remainder):
                return document[0], metric[0]
    return None


def reviewed_source_names() -> dict[str, RecordKind]:
    document = json.loads(RELEASE.read_text(encoding="utf-8"))
    routes = document["names"]
    if (document.get("version") != 1 or not isinstance(routes, dict)
            or any(not re.fullmatch(DOCUMENT, name) or kind not in CANONICAL for name, kind in routes.items())):
        raise ValueError("Invalid reviewed doctor source names")
    return cast(dict[str, RecordKind], routes)


# A context describes when the document was created. A second cue describes
# who wrote it or how it was collected. Neither alone selects a hospital tool.
CONTEXT = {
    "discharge": r"出院|离院|出区|离开医院|结束住院|住院(?:结束|期满|办完)|办完住院",
    "callback": r"回访|回电|复访|回拨|随访",
    "phone": r"电话|来电|致电",
}
DOCUMENT_CUES = {
    "clinician": r"医生|医师|大夫",
    "summary": r"小结|总结|摘要",
    "form": r"表(?:格|单)?|问卷|答卷|问答单",
    "collection": r"填写|填报|填|采集|登记|录入|采录|逐题问|逐项问",
}
_CUE = re.compile("|".join(f"(?P<{key}>{expr})" for key, expr in {**CONTEXT, **DOCUMENT_CUES}.items()))
# Consume the whole remainder. A partial match could silently drop a second
# instruction, a negation or a qualifier attached to a measurement.
_READ_WORD = re.compile(
    r"帮忙|帮我|给我|替我|麻烦|劳驾|劳烦|烦请|请问|请|谢谢|辛苦|您|你|只|先|再|能否|能不能|能|一下子?|一遍|看看|找找|"
    r"翻|查|看|找|核对|核实|核|调阅|调出|对照|读|抄|念|写|记|登|说|录|留|出来|出|听|报|"
    r"病人|患者|家属|[他她我]们?|本人|手续|具体|带走|拿走|拿回|"
    r"当时|上次|上回|那次|这次|那天|当天|那会儿?|住院|管床|主治|当班|签字|签名|家里|自测|测|病房|院方|医院|院里|院内|院后|医护|护士|病区|病情|材料|资料|文件|"
    r"问题|问答|问询|询问|问|答|完|做|拨|想|按题|逐项|逐条|逐题|一项项|一题|调查|员|"
    r"下发|交给|交|给|带回家|带回|回来|拿到|开具|开|打来|打|接|办|让|"
    r"到底|究竟|多少|百分之几|什么|啥|哪一|(?:咋|怎么)(?:写|记|填|答)的|原始|原文|原值|原数|原句|原话|数值|读数|内容|出处|"
    r"原样|照|跟|一块|一起|关于|以后|之后|时候|来着|就行|[以时后前]|[把从在将里中上下内是了的地着有我那这一张个页份条栏项行纸单本子句格数值呀吗吧呢啊嘛啦]|[、,。.!?\s]"
)
_READ_INTENT = re.compile(r"查|看|找|翻|抄|读|念|核|调阅|调出|原[话文值句数]|数值|出处|多少|百分之几|什么|啥|哪一|怎么|咋")
_NUMBER = re.compile(r"什么数|啥数|百分之几")
_ADDRESS = re.compile(r"^(?:医生|医师|大夫)\s*[,、]")
_AFTER_DISCHARGE = re.compile(rf"(?:{CONTEXT['discharge']})(?:以后|之后|后)")
_NON_LOOKUP = re.compile(r"我(?:在|写|填)|(?:帮我|替我|给我|请|把|需要)(?:填|写|登记)|发给")
RULES_FILE = RELEASE.with_name("doctor_source_rules.json")
SourceRules = dict[tuple[str, str], RecordKind]


@dataclass(frozen=True)
class Description:
    metric: str
    features: frozenset[tuple[str, str]]
    alias: str


@dataclass(frozen=True)
class Readback:
    metric: str
    kind: RecordKind | None
    measurement: bool


def describe_source(question: str, routes: dict[str, RecordKind] | None = None) -> Description | None:
    text = unicodedata.normalize("NFKC", question).strip().casefold()
    if _NON_LOOKUP.search(text):
        return None
    # A salutation is not authorship. “After discharge” dates a later event.
    text = _AFTER_DISCHARGE.sub(" ", _ADDRESS.sub("", text))
    alias = next((name for name in routes or {} if name in text), "")
    if alias:
        text = text.replace(alias, " ", 1)
        text = re.sub(r"(?:填[写报]?|登记|录入)(?=的|了)", " ", text)
    metrics = list(METRIC.finditer(text))
    if len(metrics) != 1:
        return None
    metric = metrics[0]
    requesting = False
    cues = set()
    for part in (text[:metric.start()], text[metric.end():]):
        pos = 0
        while pos < len(part):
            if m := _CUE.match(part, pos):
                cues.add(m.lastgroup)
            elif not (m := _READ_WORD.match(part, pos)):
                return None
            elif _READ_INTENT.match(m[0]):
                requesting = True
            pos = m.end()
    if not requesting or not (alias or cues):
        return None
    pairs = frozenset((key, cue) for key in CONTEXT if key in cues for cue in DOCUMENT_CUES if cue in cues)
    return Description(metric[0], pairs, alias if not cues else "")


def parse_rules(document: dict) -> SourceRules:
    if document.get("version") != 1 or not isinstance(document.get("rules"), list):
        raise ValueError("Invalid doctor readback policy")
    rules: SourceRules = {}
    for row in document["rules"]:
        if not isinstance(row, list) or len(row) != 3 or not all(isinstance(v, str) for v in row):
            raise ValueError("Invalid doctor readback rule")
        context, cue, kind = row
        if context not in CONTEXT or cue not in DOCUMENT_CUES or kind not in CANONICAL or (context, cue) in rules:
            raise ValueError("Unknown or duplicate doctor readback rule")
        rules[context, cue] = cast(RecordKind, kind)
    return rules


def reviewed_source_rules() -> SourceRules:
    return parse_rules(json.loads(RULES_FILE.read_text(encoding="utf-8")))


def source_lookup(question: str, routes: dict[str, RecordKind], rules: SourceRules) -> Readback | None:
    if MEDICAL_DECISION.search(question):
        return None
    measurement = bool(RESULT_REQUEST.search(question) or _NUMBER.search(question))
    slot = source_slot(question)
    if slot and (kind := routes.get(slot[0])):
        return Readback(slot[1], kind, measurement)
    # Explicit hospital questionnaires already have a standard source. Keep
    # other follow-up and self-report requests on the existing multi-source path.
    description = describe_source(question, routes)
    if not description:
        return None
    if FOLLOWUP_MATERIAL.search(question) and ("phone", "form") not in description.features:
        return None
    if description.alias:
        return Readback(description.metric, routes[description.alias], measurement)
    if not rules or (not description.features and RECORD_DOCUMENT_SCOPE.search(question)):
        return None
    matches: set[RecordKind] = {rules[pair] for pair in description.features if pair in rules}
    return Readback(description.metric, matches.pop() if len(matches) == 1 else None, measurement)
