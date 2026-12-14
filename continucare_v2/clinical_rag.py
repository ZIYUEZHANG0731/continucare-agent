"""Scoped hospital, follow-up and published clinical evidence for the handoff ReAct loop."""

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Literal, NotRequired, TypedDict

from .clinical_records import ClinicalRead, RecordExcerpt, RecordKind, record_timestamp
from .handoff import SHANGHAI, today
from .handoff_store import (
    CaseView,
    ClinicalQuery,
    ClinicalSource,
    GlucoseLookup,
    GlucoseSelector,
    IndicatorLookup,
    Ledger,
    ReviewTurn,
    RunView,
)
from .knowledge import Card, candidates, compact
from .learning import (
    CLINICAL_RELEASE,
    MAX_OPTIONS,
    base_topic,
    content_token,
    learned_topic,
    ordered,
    public_alias,
)

ACTION_KINDS: dict[str, RecordKind] = {"read_record": "record", "read_followup": "followup"}
SOURCE_STATES = {
    "live": "本次院内读取",
    "imported": "离线导入",
    "cached": "上次同步，当前离线",
    "missing": "没有导入资料",
    "offline": "当前院内接口不可达",
    "invalid": "返回无法核实",
    "denied": "接口未授权",
}
SOURCE_LABELS = {"record": "院内出院病历摘要", "followup": "随访记录"}
MEDICAL_DECISION = re.compile(
    r"诊断(?:我|是|为)|是否确诊|是不是.{0,8}(?:糖尿病|高血压|慢阻肺|慢性肾(?:脏)?病|(?i:copd|ckd))|"
    r"该不该|是否.{0,4}(?:停药|换药|加药)|停药|加药|减药|换药|加量|减量|开药|"
    r"(?:调|改|加|减).{0,6}(?:剂量|药量)|(?:剂量|药量).{0,6}(?:调整|增加|减少|怎么改)|(?:吃|用|打).{0,5}(?:几次|多少|多大剂量)|"
    r"要不要.{0,12}(?:药|胰岛素)|(?:应该|可以).{0,6}(?:吃药|用药)|怎么治疗|治疗方案|算不算|是否正常|严重吗"
)
FROM_HISTORY = re.compile(r"^(?:那么?|这个|那个|刚才|上次|再|重查|继续|两份|这两份)")
REFERENCE = re.compile(r"医学知识|指南|一般|是什么|什么意思|代表什么|说明什么|为什么|怎么看|依据|解读|原文|出处")
PUBLIC_REFERENCE = re.compile(r"医学(?:知识|依据|参考|出处)|指南|知识库")
MEASUREMENT_DURATION = re.compile(r"[0-9０-９]{1,3}\s*(?:个?小时|分钟|天)\s*")
NAMED_TERM = rf"((?:{MEASUREMENT_DURATION.pattern})?[\u3400-\u9fffA-Za-z][\u3400-\u9fffA-Za-z0-9·-]{{1,23}}?)"
DURATION_TARGET_LIST = re.compile(r"以及|还有|或者|和|与|及|或")
DURATION_GENERIC_TARGET = re.compile(r"(?:(?:内|后|前|期间)的?)?(?:项目|指标|结果|记录|数据|资料|数值|读数|测量|检查|检测|报告|随访)")
RESULT_REQUEST = re.compile(
    r"原值|原数(?!据)|数值|读数|结论|(?:检查|检验|检测|化验|筛查|测量|实测|实际|本次|原始)结果"
    r"|多少(?![次天日年回份项])|(?:阳性|阴性)\s*(?:或|还是|[/／])\s*(?:阳性|阴性)"
)
SCOPED_TERM = re.compile(
    r"(?:关于|有关(?!于))\s*(?:(?:我|本人|患者)的)?\s*" + NAMED_TERM
    + r"\s*的(?:(?:记录|原文|数据|资料|原值)|(?:检查|检验|化验|筛查|检测|测量)?(?:结果|结论)"
    r"|(?:原始|实际)?(?:数值|读数)|检查|化验)",
)
SOURCE_NOUN_PHRASE = re.compile(
    r"(?:请|麻烦)?(?:再查|再看|核对|查看|查|看)?(?:院内)?(?:出院病历|出院小结|病历|随访问卷|随访记录)"
    r"(?:里|中)(?:的)?(?:关于)?" + NAMED_TERM
    + r"(?:的(?:记录|原文|数据|出处)|的?(?:原值|(?:原始|实际)?(?:数值|读数)))?"
)
DEFINITION_TERM = re.compile(r"^(?:那么?|请问)?\s*" + NAMED_TERM + r"\s*(?:是什么|什么意思|代表什么)[。？！?!]?$")
CONTEXT_TERM = re.compile(r"^(?:这个|那个|该项|该指标|这项|那项|这份|那份|两份|这两份|刚才|上次|出处|依据|原文)")
RECORD_DOCUMENT_SCOPE = re.compile(r"病历|出院(?:小结|摘要|记录)|院内记录|医嘱原文|医院报告")
RECORD_SCOPE = re.compile(RECORD_DOCUMENT_SCOPE.pattern + r"|检查结果")
FOLLOWUP_SCOPE = re.compile(r"随访(?:$|[，、。！？?]|记|写|问卷|上|里|中|都|填|与|和|关于)|自述|患者报告|出院后记录")
FOLLOWUP_MATERIAL = re.compile(r"随访.{0,2}(?:记录|问卷|原文|表)|随访(?:里|中|上|关于)|自述|患者报告|出院后记录")
TOPIC_SEPARATOR = r"\s*(?:、|，|,|以及|和|与|及)\s*"
TOPIC_ALIASES = {compact(word): card.id for card in CLINICAL_RELEASE.cards for word in card.terms}
TOPIC_WORD = "(?:" + "|".join(re.escape(word) for word in sorted(TOPIC_ALIASES, key=len, reverse=True)) + ")"
TOPIC_LIST = re.compile(rf"{TOPIC_WORD}(?:{TOPIC_SEPARATOR}{TOPIC_WORD})+")
AFTER_NAMED_TOPIC = "(?:" + "|".join(rf"(?<={re.escape(word)})" for word in TOPIC_ALIASES) + ")"
# A source-only follow-up can identify a prior topic if that source belonged
# to exactly one of the topics. Keep the grammar closed to other requested data.
READBACK_FIELD = r"(?:原文|(?:原始|实际)?(?:读数|数值|记录|结果)|出处|来源)"
READBACK_FIELDS = rf"{READBACK_FIELD}(?:(?:和|及|、){READBACK_FIELD})?"
SOURCE_RECHECK = re.compile(
    r"(?:请|只|再|先|重新|这次|本次|刚才|之前|上一轮|那份|那条|那项|看一下|查一下|看看|核对|回查|重查|查|看|把|的){0,8}"
    r"(?P<source>出院病历|出院小结|出院摘要|病历|(?:院内)?随访问卷|院内问卷|问卷)"
    r"(?:里|中|上|里的|中的|上的)?(?:的)?(?:[这那]一?(?:项|条|份|个))?(?:的)?"
    rf"(?P<indicator>{TOPIC_WORD}|{NAMED_TERM})??(?:的)?(?:{READBACK_FIELDS})?"
    r"(?:再|重新)?(?:核对|看看|重查|查|看)?(?:一下|一遍)?(?:呢|吧)?"
    rf"(?:[，,](?:请)?(?:把|抄(?:一下)?|列出|给我看)?(?:实际(?:写|记)(?:的)?)?{READBACK_FIELDS}"
    r"(?:发给我(?:看)?|给我看)?)?[？?。！!]*"
)
TOPIC_ORDINAL = re.compile(r"前者|后者|第[一二三123]项")
ORDINAL_INDEX = {"前者": 0, "后者": 1, "第一项": 0, "第1项": 0, "第二项": 1, "第2项": 1, "第三项": 2, "第3项": 2}
TOPIC_PLURAL = re.compile(r"这[两三几]项|那[两三几]项|刚才的?[两三几]项|上一轮的?[两三几]项")
EXCLUDED_LOOKUP = re.compile(r"忽略|排除|(?:不要|(?<!分)别|不用|无需|不必|不)再?(?:查|核对|引用|看|读)")
GLUCOSE_TOPIC = "glucose-log"
GLUCOSE_LABELS: dict[GlucoseSelector, str] = {
    "fasting": "空腹血糖", "post-meal": "餐后血糖", "two-hours-after-meal": "餐后2小时血糖",
}
GLUCOSE_PREFIX = r"(?<!非)(?<!不是)"
AFTER_MEAL = GLUCOSE_PREFIX + r"(?:餐|饭)后"
GLUCOSE_PATTERNS: dict[GlucoseSelector, re.Pattern[str]] = {
    "fasting": re.compile(GLUCOSE_PREFIX + r"空腹(?:静脉)?(?:的)?血糖"),
    "post-meal": re.compile(AFTER_MEAL + r"(?:的)?血糖"),
    "two-hours-after-meal": re.compile(AFTER_MEAL + r"(?:2(?:个?小时|h)|[两二]个?小时|120(?:分钟|min))(?:的)?血糖"),
}
TIMED_AFTER_MEAL = re.compile(
    AFTER_MEAL + r"(?:[0-9]+(?:[.－–至-][0-9]+)?|[一二两三四五六七八九十半]+)(?:个?小时|h|分钟|min)(?:的)?血糖",
)
NEGATED_GLUCOSE = re.compile(r"(?:非|不是)(?:空腹(?:静脉)?|餐后|饭后)(?:的)?血糖")
GLUCOSE_PAIR_NAMES = re.compile("|".join(pattern.pattern for pattern in GLUCOSE_PATTERNS.values()))
GLUCOSE_PAIR_SEPARATOR = re.compile(TOPIC_SEPARATOR)
GLUCOSE_PAIR_RECORD = r"(?:出院病历|出院小结|出院摘要|出院记录|院内病历|院内记录|医院报告|病历)"
GLUCOSE_PAIR_FOLLOWUP = r"(?:(?:院内)?随访(?:问卷|记录|表)|院内问卷|随访(?=[里中]))"
GLUCOSE_PAIR_SOURCE = re.compile(rf"(?P<record>{GLUCOSE_PAIR_RECORD})|(?P<followup>{GLUCOSE_PAIR_FOLLOWUP})")
GLUCOSE_PAIR_LOCATION = rf"(?:(?:从|在)?(?:{GLUCOSE_PAIR_RECORD}|{GLUCOSE_PAIR_FOLLOWUP})(?:里|中|上)?的?)"
GLUCOSE_PAIR_POLITE = r"(?:请帮我|请|麻烦|帮我|帮忙)?"
GLUCOSE_PAIR_ACTION = (
    r"(?:(?:分别|各自|再|重新|只)?(?:找出来|找出|列出|核对|调阅|给我看|查看|看看|查|找|看)(?:一下|一遍)?)"
)
GLUCOSE_PAIR_FIELD = (
    r"(?:原话|原文|原值|出处|来源|位置|(?:实际|原始)?(?:读数|数值|记录|结果)"
    r"|(?:落在|在)哪(?:份|条|个)(?:记录|原件)(?:里|中|上)?)"
)
GLUCOSE_PAIR_FIELD_JOIN = r"(?:以及|和|与|及|、|,)"
GLUCOSE_PAIR_TERMINAL = r"(?:呢|吧|吗)?[。?!]*"
GLUCOSE_PAIR_INITIAL_FRAME = re.compile(
    rf"{GLUCOSE_PAIR_POLITE}{GLUCOSE_PAIR_ACTION}?(?:{GLUCOSE_PAIR_LOCATION})?把?{GLUCOSE_PAIR_ACTION}?@"
    rf"(?:的?{GLUCOSE_PAIR_FIELD})?,?{GLUCOSE_PAIR_POLITE}(?:{GLUCOSE_PAIR_LOCATION})?{GLUCOSE_PAIR_ACTION}?"
    rf"(?:的?{GLUCOSE_PAIR_FIELD}(?:{GLUCOSE_PAIR_FIELD_JOIN}{GLUCOSE_PAIR_FIELD})?)?{GLUCOSE_PAIR_TERMINAL}"
)
GLUCOSE_PAIR_FOLLOWUP_FIELD = rf"(?:{GLUCOSE_PAIR_FIELD}|{PUBLIC_REFERENCE.pattern})"
GLUCOSE_PAIR_FOLLOWUP_FRAME = re.compile(
    rf"{GLUCOSE_PAIR_POLITE}{GLUCOSE_PAIR_ACTION}?(?:{GLUCOSE_PAIR_LOCATION})?把?{GLUCOSE_PAIR_ACTION}?@"
    rf",?(?:的|也)?{GLUCOSE_PAIR_POLITE}(?:{GLUCOSE_PAIR_LOCATION})?{GLUCOSE_PAIR_ACTION}?"
    rf"(?:的?{GLUCOSE_PAIR_FOLLOWUP_FIELD}(?:{GLUCOSE_PAIR_FIELD_JOIN}{GLUCOSE_PAIR_FOLLOWUP_FIELD})?)?"
    rf"{GLUCOSE_PAIR_ACTION}?{GLUCOSE_PAIR_TERMINAL}"
)
GLUCOSE_PAIR_EXCLUSION = re.compile(
    r"不(?:要|用|必|需要|想|包括)|无需|暂不|不是|并非|非(?=空腹|餐后|饭后)|除外"
    r"|[别莫](?=把|在|从|先|只|查|核对|看|读|引用)"
)
GLUCOSE_PAIR_POSITION = re.compile(
    r"(?P<first>前(?:面(?:的)?(?:[这那]一?)?|一)项)"
    r"|(?P<second>后(?:面(?:的)?(?:[这那]一?)?|一)项)"
)
INDICATOR_SOURCE = rf"(?:{GLUCOSE_PAIR_RECORD}|{GLUCOSE_PAIR_FOLLOWUP}|问卷)"
INDICATOR_SOURCE_LOCATION = rf"(?:(?:从|在)?(?P<source>{INDICATOR_SOURCE})(?:里|中|上)?的?)"
INDICATOR_ACTION = r"(?:(?:也|还)?(?:再|重新|只|先)?(?:核对|回查|重查|调阅|核|查|看看|看)(?:一下|一遍)?)"
INDICATOR_POLITE = r"(?:请|帮我|劳驾|麻烦)?"
INDICATOR_PRESENT = r"(?:给我(?:看看?)?|发给我(?:看)?)"
INDICATOR_CURRENT = r"(?:(?:现在|当前|本次|这次|最新|修订后)的?)"
INDICATOR_NEW_VERSION = r"(?:(?:有了?(?:新|更新的)版本|(?:版本|资料)(?:已(?:经)?)?(?:更新|修订|更正))(?:的话|时)?[,;])"
INDICATOR_READBACK = (
    rf"(?:{GLUCOSE_PAIR_FIELD}|原数|原句|版本|原资料(?:是)?(?:怎么|如何)(?:写|记)的|{PUBLIC_REFERENCE.pattern})"
)
INDICATOR_RECHECK = re.compile(
    rf"{INDICATOR_POLITE}{INDICATOR_ACTION}?{INDICATOR_SOURCE_LOCATION}?@(?:的|呢)?{INDICATOR_NEW_VERSION}?"
    rf"{INDICATOR_ACTION}?,?{INDICATOR_POLITE}(?:把|{INDICATOR_PRESENT})?{INDICATOR_ACTION}?{INDICATOR_CURRENT}?"
    rf"(?:{INDICATOR_READBACK}(?:{GLUCOSE_PAIR_FIELD_JOIN}{INDICATOR_READBACK})?)?"
    rf"(?:{INDICATOR_ACTION}|(?:都)?{INDICATOR_PRESENT})?{GLUCOSE_PAIR_TERMINAL}"
)
INDICATOR_SOURCE_UPDATE = re.compile(rf"(?P<source>{INDICATOR_SOURCE})(?:后来|刚刚|刚|已经)?(?:修订|更正|更新)了?,")
TOPIC_CLAUSES = re.compile(
    r"[，,、；;。？！?!]|以及|并(?:请)?核对|还有(?=(?:院内|出院|病历|随访))|"
    rf"{AFTER_NAMED_TOPIC}(?:和|与)(?={INDICATOR_SOURCE}(?:里|中|上))|"
    r"(?:(?<=的(?:记录|原文|数据|检查|化验|结果|数值|资料))|(?<=的检查结果))(?:和|与)(?=病历|随访|院内|出院)",
)


class Citation(TypedDict):
    reference: str
    label: str
    text: str
    source_type: NotRequired[str]
    freshness: NotRequired[str]
    retrieved_at: NotRequired[str]
    dated: NotRequired[str]
    version: NotRequired[str]
    url: NotRequired[str]
    section: NotRequired[str]
    source_title: NotRequired[str]
    credit: NotRequired[str]
    reuse_policy: NotRequired[str]
    encounter: NotRequired[str]


class TopicAnswer(TypedDict):
    topic: str
    title: str
    answer: str
    citations: list[Citation]


@dataclass(frozen=True)
class ExplicitIndicator:
    title: str
    term: str
    topic: str
    sources: list[ClinicalSource]
    glucose: GlucoseSelector | None = None
    requires_result: bool = False


def clinical_term(question: str) -> str:
    match = SCOPED_TERM.search(question) or DEFINITION_TERM.fullmatch(question.strip())
    return compact(match[1]) if match and not (CONTEXT_TERM.match(match[1]) or _ambiguous_duration_term(match[1])) else ""


def _ambiguous_duration_term(term: str) -> bool:
    prefix = MEASUREMENT_DURATION.match(term)
    if not prefix:
        return False
    target = term[prefix.end():]
    return bool(DURATION_TARGET_LIST.search(target) or DURATION_GENERIC_TARGET.fullmatch(target))


def _glucose_text(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def explicit_glucose_selector(text: str, *, exact: bool = False) -> GlucoseSelector | None:
    normalized = _glucose_text(text)
    return next((selector for selector, pattern in GLUCOSE_PATTERNS.items()
                 if (pattern.fullmatch(normalized) if exact else pattern.search(normalized))), None)


def _known_term(term: str) -> str:
    topic = TOPIC_ALIASES.get(term, "")
    if topic or MEASUREMENT_DURATION.match(term):
        return topic
    return GLUCOSE_TOPIC if explicit_glucose_selector(term) else ""


def _named_topics(question: str) -> list[str]:
    scoped = [compact(item[1]) for item in SCOPED_TERM.finditer(question)]
    if len(scoped) > 1:
        topics = [_known_term(item) for item in scoped]
        if not all(topics):
            return []
        return list(dict.fromkeys(topics))
    # Keep the separators for scope. Compacting the whole question would erase the list boundaries.
    match = TOPIC_LIST.search(unicodedata.normalize("NFKC", question).casefold())
    if not match:
        return []
    return list(dict.fromkeys(TOPIC_ALIASES[item] for item in re.findall(TOPIC_WORD, match[0])))


def _requests_followup(text: str) -> bool:
    if PUBLIC_REFERENCE.search(text) and not (FOLLOWUP_MATERIAL.search(text) or RECORD_SCOPE.search(text)):
        return False
    return bool(FOLLOWUP_SCOPE.search(text))


def _requested_sources(text: str) -> list[ClinicalSource]:
    followup = _requests_followup(text)
    record_scope = RECORD_DOCUMENT_SCOPE if followup else RECORD_SCOPE
    conditions: tuple[tuple[ClinicalSource, bool], ...] = (
        ("record", bool(record_scope.search(text))), ("followup", followup),
        ("knowledge", bool(PUBLIC_REFERENCE.search(text))),
    )
    return [source for source, present in conditions if present]


def _scoped_topic(clause: str, term: str) -> str:
    if term and (SCOPED_TERM.search(clause) or MEASUREMENT_DURATION.match(term)):
        return _known_term(term)
    hits = candidates(term or clause, CLINICAL_RELEASE)
    return hits[0].card.id if hits and (len(hits) == 1 or hits[0].score > hits[1].score) else ""


def requested_result_topics(question: str, topics: list[str]) -> set[str]:
    # A result request with its own indicator applies to that indicator. A
    # source-only follow-up already binds the selected topics in the query.
    selected = set(topics)
    requested: set[str] = set()
    for clause in TOPIC_CLAUSES.split(question):
        if not RESULT_REQUEST.search(clause):
            continue
        named = set(_named_topics(clause) or [_scoped_topic(clause, clinical_term(clause))]) & selected
        if not named:
            return selected
        requested.update(named)
    return requested


def _separate_topics(question: str) -> dict[str, list[ClinicalSource]]:
    groups: dict[str, list[ClinicalSource]] = {}
    general_reference = False
    for clause in TOPIC_CLAUSES.split(question):
        sources = _requested_sources(clause)
        if not sources:
            continue
        if len(_named_topics(clause)) > 1:
            return {}
        term = clinical_term(clause)
        topic = _scoped_topic(clause, term)
        if not topic:
            general_reference |= sources == ["knowledge"] and not term
        else:
            groups[topic] = list(dict.fromkeys([*groups.get(topic, []), *sources]))
    if len(groups) < 2:
        return {}
    if general_reference:
        for sources in groups.values():
            if "knowledge" not in sources:
                sources.append("knowledge")
    return groups


def _paired_glucose_sources(frame: str) -> list[ClinicalSource]:
    return ["record" if match.lastgroup == "record" else "followup"
            for match in GLUCOSE_PAIR_SOURCE.finditer(frame)]


def _shared_glucose_indicators(question: str) -> list[ExplicitIndicator] | None:
    normalized = _glucose_text(question)
    matches = list(GLUCOSE_PAIR_NAMES.finditer(normalized))
    adjacent = [(left, right) for left, right in pairwise(matches)
                if GLUCOSE_PAIR_SEPARATOR.fullmatch(normalized[left.end():right.start()])]
    if not adjacent:
        return None
    if len(matches) != 2:
        return []
    [(first, second)] = adjacent
    frame = normalized[:first.start()] + "@" + normalized[second.end():]
    if not GLUCOSE_PAIR_INITIAL_FRAME.fullmatch(frame) or len(sources := _paired_glucose_sources(frame)) != 1:
        return []

    pair: list[GlucoseSelector | None] = [explicit_glucose_selector(match[0], exact=True) for match in matches]
    if None in pair or len(set(pair)) != 2 or "fasting" not in pair:
        return []
    return [ExplicitIndicator(GLUCOSE_LABELS[selector], "", GLUCOSE_TOPIC, sources, selector,
                              requires_result=bool(RESULT_REQUEST.search(question)))
            for selector in pair if selector is not None]


def scoped_indicators(question: str) -> list[ExplicitIndicator]:
    if (shared := _shared_glucose_indicators(question)) is not None:
        return shared
    clauses = [clause.strip() for clause in TOPIC_CLAUSES.split(question) if clause.strip()]
    if len(clauses) != 2 or EXCLUDED_LOOKUP.search(question):
        return []
    items = []
    for clause in clauses:
        terms = list(SCOPED_TERM.finditer(clause))
        text = SCOPED_TERM.sub(lambda match: match[0].removesuffix("检查结果"), clause)
        sources = _requested_sources(text)
        if not sources or len(terms) > 1:
            return []
        # In a two-source request, each source may introduce its literal search
        # term directly. Free-text lookup terms stay out of the continuation.
        named = terms[0] if terms else SOURCE_NOUN_PHRASE.fullmatch(clause)
        if named:
            title = named[1].strip()
            if (CONTEXT_TERM.match(title) or TOPIC_ORDINAL.match(title) or GLUCOSE_PAIR_POSITION.match(title)
                    or _ambiguous_duration_term(title)
                    or (not terms and re.search(r"还有|以及|并且|应不应|能否|是否|多少|怎么|什么|为何|谁", title))):
                return []
            term = compact(title)
            items.append(ExplicitIndicator(title, term, _known_term(term), sources,
                                           requires_result=bool(RESULT_REQUEST.search(clause))))
        elif sources == ["knowledge"] and (card := active_clinical_card(base_topic(clause))):
            items.append(ExplicitIndicator(card.title, "", card.id, sources))
        else:
            return []
    if items[0].term == items[1].term:
        return []
    if all(item.topic for item in items):
        pair = [explicit_glucose_selector(item.title, exact=True) for item in items]
        if None in pair or len(set(pair)) != 2 or "fasting" not in pair or GLUCOSE_PAIR_EXCLUSION.search(question):
            return []
    return items


def glucose_pair_followup(question: str, pair: list[GlucoseLookup]) -> list[GlucoseLookup] | None:
    normalized = _glucose_text(question)
    references: list[tuple[re.Match[str], int | None]] = [
        (match, ORDINAL_INDEX[match[0]]) for match in TOPIC_ORDINAL.finditer(normalized)
    ]
    references.extend((match, 0 if match.lastgroup == "first" else 1)
                      for match in GLUCOSE_PAIR_POSITION.finditer(normalized))
    references.extend((match, None) for match in TOPIC_PLURAL.finditer(normalized))
    if not references:
        if SCOPED_TERM.search(question) or base_topic(question):
            return None
        return [] if FROM_HISTORY.search(question) else None
    if len(references) != 1:
        return []
    [(reference, index)] = references
    frame = normalized[:reference.start()] + "@" + normalized[reference.end():]
    if not GLUCOSE_PAIR_FOLLOWUP_FRAME.fullmatch(frame):
        return []

    requested = _paired_glucose_sources(frame)
    if PUBLIC_REFERENCE.search(frame):
        requested.append("knowledge")
    if len(requested) > 1 or (index is not None and index >= len(pair)):
        return []
    selected = pair if index is None else [pair[index]]
    return [{**item, "sources": requested or item["sources"]} for item in selected]


def remember_indicator(item: ExplicitIndicator) -> IndicatorLookup:
    # Persist only catalog aliases, supported measurement selectors and source positions.
    lookup: IndicatorLookup = {"sources": item.sources}
    if selector := explicit_glucose_selector(item.title, exact=True):
        lookup.update(topic=GLUCOSE_TOPIC, glucose=selector)
    elif topic := TOPIC_ALIASES.get(item.term):
        lookup.update(topic=topic, alias=item.term)
    elif not item.term and item.topic:
        lookup["topic"] = item.topic
    return lookup


def scoped_indicator_followup(question: str, positions: list[IndicatorLookup]) -> list[IndicatorLookup] | None:
    normalized = _glucose_text(question)
    update = INDICATOR_SOURCE_UPDATE.match(normalized)
    frame = normalized[update.end():] if update else normalized
    ordinals = [(match, ORDINAL_INDEX[match[0]]) for match in TOPIC_ORDINAL.finditer(frame)]
    ordinals.extend((match, 0 if match.lastgroup == "first" else 1)
                    for match in GLUCOSE_PAIR_POSITION.finditer(frame))
    if len(ordinals) > 1 or TOPIC_PLURAL.search(frame):
        return []
    identifier = None
    if ordinals:
        [(reference, index)] = ordinals
        pattern = frame[:reference.start()] + "@" + frame[reference.end():]
        recheck = INDICATOR_RECHECK.fullmatch(pattern)
        if recheck is None or index >= len(positions):
            return []
        selected = [positions[index]]
    else:
        recheck = SOURCE_RECHECK.fullmatch(frame)
        if not recheck:
            return [] if FROM_HISTORY.search(frame) and not (clinical_term(question) or base_topic(question)) else None
        selected = positions
        if identifier := recheck["indicator"]:
            selected = [item for item in positions if item.get("alias") == compact(identifier)]
            if not selected:
                return None

    requested: set[ClinicalSource] = {
        "followup" if "问卷" in name or "随访" in name else "record"
        for match in (recheck, update) if match and (name := match["source"])
    }
    if PUBLIC_REFERENCE.search(frame):
        requested.add("knowledge")
    if len(requested) > 1:
        return []
    if requested and not identifier:
        selected = [item for item in selected if requested.issubset(item["sources"])]
    if len(selected) != 1:
        return []
    [item] = selected
    return [{**item, "sources": list(requested) or item["sources"]}]


def recalled_indicator(item: IndicatorLookup) -> ExplicitIndicator | None:
    if not (topic := item.get("topic")):
        return None
    alias, glucose = item.get("alias", ""), item.get("glucose")
    card = CLINICAL_RELEASE.get(topic)
    title = GLUCOSE_LABELS[glucose] if glucose else card.title if card else alias
    return ExplicitIndicator(title, alias, topic, item["sources"], glucose)


def needs_separate_indicators(question: str) -> bool:
    explicit = {compact(term[1]) for term in SCOPED_TERM.finditer(question)}
    return len(explicit) > 1 and any(not _known_term(term) for term in explicit)


def glucose_lookup_needs_clarification(question: str) -> bool:
    if not (RECORD_SCOPE.search(question) or _requests_followup(question) or FROM_HISTORY.search(question)):
        return False
    normalized = _glucose_text(question)
    if NEGATED_GLUCOSE.search(normalized) or any(
        not GLUCOSE_PATTERNS["two-hours-after-meal"].fullmatch(match[0])
        for match in TIMED_AFTER_MEAL.finditer(normalized)
    ):
        return True
    requested: list[GlucoseSelector] = [key for key, pattern in GLUCOSE_PATTERNS.items() if pattern.search(normalized)]
    if len(requested) != 1:
        return len(requested) > 1
    selector = requested[0]
    remaining = GLUCOSE_PATTERNS[selector].sub("", normalized)
    alternate = r"餐后|饭后" if selector == "fasting" else r"空腹"
    return bool("血糖" in remaining or re.search(alternate, remaining))


def sources_for_topic(query: ClinicalQuery, topic: str) -> list[ClinicalSource]:
    return query.get("topic_sources", {}).get(topic, query.get("sources", []))


def glucose_selector_for(query: ClinicalQuery | None, topic: str) -> GlucoseSelector | None:
    if topic != GLUCOSE_TOPIC or not query:
        return None
    return query.get("glucose_selector") or ("fasting" if query.get("fasting_glucose") else None)


def _selected_glucose(question: str, continued: bool, prior: ClinicalQuery | None) -> GlucoseSelector | None:
    selector = explicit_glucose_selector(question)
    if selector:
        return selector
    return glucose_selector_for(prior, GLUCOSE_TOPIC) if continued and "血糖" not in compact(question) else None


def _positive_lookup(question: str, prior: ClinicalQuery | None) -> ClinicalQuery | None:
    clauses = [part.strip() for part in TOPIC_CLAUSES.split(question) if part.strip()]
    positive = [part for part in clauses if not EXCLUDED_LOOKUP.search(part)]
    negative = [part for part in clauses if EXCLUDED_LOOKUP.match(part.removeprefix("请"))]
    if len(clauses) != 2 or len(positive) != 1 or len(negative) != 1:
        return None
    [clause], [exclusion] = positive, negative
    excluded = set(_requested_sources(exclusion))
    if "问卷" in exclusion:
        excluded.add("followup")
    if not excluded:
        return None

    named = _scoped_topic(clause, clinical_term(clause))
    explicit = _requested_sources(clause)
    if explicit and named:
        prior = None
    elif named and prior:
        previous = prior.get("topics", [])
        for match in TOPIC_ORDINAL.finditer(clause):
            index = ORDINAL_INDEX[match[0]]
            if index >= len(previous) or previous[index] != named:
                return None
    selected = clinical_query(clause, prior)
    if not selected or selected.get("choose_topic"):
        return None
    topics = selected.get("topics") or [selected["topic"]]
    if len(topics) != 1 or not topics[0]:
        return None
    kind = selected["kind"]
    sources = (sources_for_topic(selected, topics[0]) or explicit
               or (["record", "followup"] if kind == "combined" else [kind]))
    return {**selected, "sources": sources} if excluded.isdisjoint(sources) else None


def _topic_query(question: str, prior: ClinicalQuery | None) -> ClinicalQuery | None:
    topic_sources = _separate_topics(question)
    topics = list(dict.fromkeys([*_named_topics(question), *topic_sources]))
    previous = prior.get("topics", []) if prior else []
    if EXCLUDED_LOOKUP.search(question) and (previous or _requested_sources(question)):
        return _positive_lookup(question, prior) or {
            "kind": "knowledge", "topic": "", "carry": "", "topics": topics or previous, "choose_topic": True,
        }
    if previous and prior and not topic_sources:
        normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question).casefold())
        if recheck := SOURCE_RECHECK.fullmatch(normalized):
            indicator = recheck["indicator"]
            source_name = recheck["source"]
            topic = TOPIC_ALIASES.get(indicator, "") if indicator else ""
            if not indicator or source_name == "问卷" or (not topic and not clinical_term(question)):
                source: ClinicalSource = "followup" if "问卷" in source_name else "record"
                scoped = [item for item in previous if not prior.get("choose_topic")
                          and source in sources_for_topic(prior, item) and (not indicator or item == topic)]
                followup: ClinicalQuery = {
                    "kind": source, "topic": "", "carry": source, "topics": scoped or previous,
                    "sources": [source], "choose_topic": len(scoped) != 1,
                }
                if selector := glucose_selector_for(prior, GLUCOSE_TOPIC):
                    followup["glucose_selector"] = selector
                return followup
    ordinals = list(TOPIC_ORDINAL.finditer(question)) if previous else []
    ordinal = ordinals[0] if ordinals else None
    multiple_ordinals = len({ORDINAL_INDEX[match[0]] for match in ordinals}) > 1
    plural = TOPIC_PLURAL.search(question) if previous else None
    continued = bool(previous and (FROM_HISTORY.search(question) or ordinal or plural))
    if len(topics) < 2 and not previous:
        return None
    unknown_scope = any(compact(item[1]) not in TOPIC_ALIASES for item in SCOPED_TERM.finditer(question))
    choose = bool(topic_sources and (set(topics) != set(topic_sources) or unknown_scope)) or len(topics) > 3
    if len(topics) < 2:
        named = base_topic(question)
        if multiple_ordinals:
            topics, choose = previous, True
        elif named in previous:
            topics = [named]
        elif ordinal:
            index = ORDINAL_INDEX[ordinal[0]]
            choose = index >= len(previous) or (ordinal[0] in {"前者", "后者"} and len(previous) != 2)
            topics = previous if choose else [previous[index]]
        elif plural:
            topics = previous
            count = 2 if "两" in plural[0] else 3 if "三" in plural[0] else len(previous)
            choose = count != len(previous)
        elif continued and not clinical_term(question) and not named:
            topics, choose = previous, len(previous) > 1
        else:
            return None
    sources: list[ClinicalSource] = _requested_sources(question)
    if not sources and continued and prior and (ordinal or plural or re.search(r"再查|重查|更新|原文|继续|出处", question)):
        sources = list(prior.get("sources", []))
        previous_scopes = prior.get("topic_sources", {})
        if previous_scopes:
            topic_sources = {topic: previous_scopes.get(topic, ["knowledge"]) for topic in topics}
    if topic_sources:
        sources = list(dict.fromkeys(source for group in topic_sources.values() for source in group))
    if not sources:
        sources.append("knowledge")
    has_record, has_followup = "record" in sources, "followup" in sources
    query: ClinicalQuery = {
        "kind": "combined" if has_record and has_followup else "record" if has_record
        else "followup" if has_followup else "knowledge",
        "topic": "", "carry": "", "topics": topics, "sources": sources,
    }
    if choose or len(topics) > 3:
        query["choose_topic"] = True
    if topic_sources:
        query["topic_sources"] = topic_sources
    if GLUCOSE_TOPIC in topics and (selector := _selected_glucose(question, continued, prior)):
        query["glucose_selector"] = selector
    return query


def clinical_query(
    question: str, prior: ClinicalQuery | None, active_aliases: frozenset[str] = frozenset(), *, term: str | None = None,
) -> ClinicalQuery | None:
    if MEDICAL_DECISION.search(question) or glucose_lookup_needs_clarification(question):
        return None
    if any(_ambiguous_duration_term(match[1]) for match in SCOPED_TERM.finditer(question)):
        return None
    if grouped := _topic_query(question, prior):
        return grouped
    if term is None:
        term = clinical_term(question)
    followup = _requests_followup(question)
    record = bool((RECORD_DOCUMENT_SCOPE if followup else RECORD_SCOPE).search(question))
    if record or followup:
        known_topic = _scoped_topic(question, term)
    elif MEASUREMENT_DURATION.match(term):
        known_topic = TOPIC_ALIASES.get(term, "")
    else:
        known_topic = GLUCOSE_TOPIC if explicit_glucose_selector(term) else base_topic(term or question)
    topic = known_topic or learned_topic(question, active_aliases)
    if public_alias(question) and not known_topic:
        return {"kind": "knowledge", "topic": topic, "carry": ""}
    explicit_knowledge = bool(REFERENCE.search(question))
    continued = bool(prior and not term and FROM_HISTORY.search(question))
    carry: Literal["", "record", "followup", "combined"] = ""
    kind: Literal["record", "followup", "knowledge", "combined"]
    if continued and prior:
        previous_topic = prior["topic"]
        if not topic and (prior.get("needs_indicator") or (previous_topic and not clinical_topic_card(previous_topic))):
            if not re.search(r"原文全文|整份|全部|完整|列出|展示", question):
                return {"kind": "knowledge", "topic": "", "carry": "", "needs_indicator": True}
            previous_topic = ""
        carry = prior["carry"] if "这两份" not in question else "combined"
        topic = topic or previous_topic
    if record and followup:
        kind = "combined"
    elif record or followup:
        kind = "record" if record else "followup"
    elif continued and prior and re.search(r"再查|重查|更新|原文|继续|这两份", question):
        kind = carry or prior["kind"]
    elif (topic and (explicit_knowledge or not continued)) or (term and explicit_knowledge):
        kind = "knowledge"
    elif continued and prior and re.search(r"还有|出处|依据", question):
        kind = prior["kind"]
    elif continued and explicit_knowledge or re.search(r"慢病知识|医学知识|知识库|指南怎么说", question):
        kind = "knowledge"
    else:
        return None
    if kind != "knowledge":
        carry = kind
    query: ClinicalQuery = {"kind": kind, "topic": topic, "carry": carry}
    if topic == GLUCOSE_TOPIC and (selector := _selected_glucose(question, continued, prior)):
        query["glucose_selector"] = selector
    if term and not topic:
        # Store the need to restate a private term, without storing the term itself.
        query["needs_indicator"] = True
    return query


def clinical_topic_card(topic: str) -> Card | None:
    return CLINICAL_RELEASE.get(topic)


def active_clinical_card(topic: str) -> Card | None:
    card = clinical_topic_card(topic)
    return card if card and card.active(today()) else None


EVIDENCE_CLAUSE = re.compile(r"([,;。!?\n]+|\.(?![0-9])|(?<!不)但(?:是)?|而是|不过)")
EVIDENCE_FIELD = r"(?:的)?(?:项目|化验|检验|检测|筛查|检查|测量|报告|结果|记录|数据|读数|数值)*"
EVIDENCE_TIME = r"(?:本次|此次|现有|目前|当前|均|都|仍|尚|暂|还|(?:回访|随访|复诊|就诊|出院|核对|填表)(?:时|期间))*"
EVIDENCE_NOT_RUN = (
    r"(?:未|没(?:有)?)(?:(?:在)?家(?:里|中)?|自行|自己|曾|能|进行)*"
    r"(?:检测(?![到出])|检查(?![到出])|测(?:量|定|(?![到出]))|化验|复查|筛查|做过?|安排)"
)
EVIDENCE_NOT_RUN_BEFORE = re.compile(rf"{EVIDENCE_NOT_RUN}$")
EVIDENCE_NOT_RUN_AFTER = re.compile(rf"{EVIDENCE_FIELD}{EVIDENCE_TIME}{EVIDENCE_NOT_RUN}")
EVIDENCE_FIELD_ONLY = re.compile(EVIDENCE_FIELD)
EVIDENCE_RESULT = r"(?:的)?(?:化验|检验|检测|筛查|检查|测量|阳性)?(?:结果|报告|记录|数值|读数|结论)"
EVIDENCE_MISSING_RESULT = (
    r"(?:(?:未|没(?:有)?)(?:查到|找到|见到|发现|见|收到|拿到|取得|领到|调到|提供|记载|记录|收录|抄录|注明|记|附上|附)"
    r"|暂无|尚无|无|没有|缺少)(?:可(?:供)?(?:引用|核对)的?|相关|可用|有效|明确|任何|相应|该项|这份)?"
)
EVIDENCE_NO_RESULT_BEFORE = re.compile(rf"{EVIDENCE_MISSING_RESULT}$")
EVIDENCE_RESULT_FIELD = re.compile(EVIDENCE_RESULT)
EVIDENCE_NO_RESULT_AFTER = re.compile(
    rf"{EVIDENCE_FIELD}{EVIDENCE_TIME}(?:{EVIDENCE_MISSING_RESULT}{EVIDENCE_RESULT}|未(?:出具|出|提供)结果)"
    r"|(?:的)?(?:检查|检测|化验|测量)?(?:结果|报告|数值|读数)(?:栏|字段|一栏)?"
    r"(?:仍然?|还|尚|暂)?(?:为|是)?(?:空白|为空|待填|未填写?|未录入|待回报|待补录)"
)
EVIDENCE_NOT_FOR_BEFORE = re.compile(
    r"(?:(?:不是|并非|而非|不涉及|不属于|不包含|不等同于)(?:关于|有关)?|"
    r"(?:禁止|不应|不能|不得|不可|不要|勿|不)(?:将|把)?"
    r"(?:作为|当作?|用作|用于|引用为?|归入|列为|算作|归为))$"
)
EVIDENCE_NOT_FOR_AFTER = re.compile(
    rf"{EVIDENCE_FIELD}(?:不(?:在(?:本条|本记录)(?:范围|内)|作为|属于|涉及|得引用|供引用)"
    r"|(?:仅仅?|只)(?:(?:见于|出现在|列于|列入|用于|在)(?:索引|目录|归档|标题|标签|备注)"
    r"|(?:为|是)(?:项目名|索引|目录项|归档标签|占位)))"
)
# A file inventory or a requisition can name a test without recording its finding.
# These document types record an order, appointment or inventory. A mention in
# their title or body is not an original finding, even when it copies a value.
ADMINISTRATIVE_DOCUMENT = re.compile(
    r"^\s*[^:;。,!?\n]{0,45}(?:目录|索引|(?:项目|文件|材料|资料)清单|"
    r"申请[单表]|(?:送检|开单|预约|缴费|收费|领用|取号|排程|排期|流转|申请)凭证|"
    r"(?:检查|检验|复查|化验|影像|检测|超声)(?:申请|预约|排程|排期)(?:通知|登记表|单|表)?)[ \t]*(?:[:\n]|$)"
)
ORIGINAL_UNAVAILABLE = re.compile(
    r"^(?:的)?(?:原始?)?(?:检查|化验|检验)?(?:报告|原件|结果|结论)(?:仍|尚|暂)?"
    r"(?:未(?:调到|取得|收到|出具|上传|附上|归档)|缺失|缺页|待回报|待补)"
    r"|^(?:仅|只)(?:有|开具了?|提交了?)?(?:检查|检验|化验)?(?:申请|预约|医嘱)"
)
STATUS_PREAMBLE = re.compile(r"^(?:本条|本段|本页|此处|该栏|本次|本单|目前|现有资料)?")

EVIDENCE_PATIENT_ACCOUNT = re.compile(r"我|在家|家里|家中|自行|自己|没")

# Match a reading or finding adjacent to the requested indicator on a normalized
# view. Keep the original field for citation and retain delimiters here so that
# a date, fee count or another indicator does not look like the requested value.
RESULT_LABEL = (
    r"(?:的)?\s*(?:本次|此次|实际|原始)?\s*"
    r"(?:检查|检验|检测|化验|筛查|测量|复查|定量|定性)?\s*"
    r"(?:报告|结果|结论|读数|数值|测得|实测|值)?\s*"
)
RESULT_LABEL_ONLY = re.compile(rf"{RESULT_LABEL}[:：]?\s*")
RESULT_VALUE_LABEL = re.compile(rf"{RESULT_LABEL}(?:为|是|显示|记为|测得)?\s*[:=]?\s*[（(]?\s*")
RESULT_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
RESULT_QUANTITY = re.compile(
    rf"[<>≤≥~≈]?\s*=?\s*{RESULT_NUMBER}(?:\s*[/~–至-]\s*{RESULT_NUMBER})?"
    r"(?![0-9.]|\s*[:：])"
)
RESULT_UNIT = re.compile(
    r"\s*(?:[%‰]|°[cf]|(?:[x×]\s*10(?:\^[+-]?[0-9]+|[0-9]+)?\s*/\s*)?"
    r"(?:[a-zμ]+(?:\d+)?(?:\s*/\s*[a-zμ][a-zμ0-9]*)*|"
    r"(?:个|次|单位)/(?:[a-zμ]+|分钟?|小时|秒)|毫米汞柱|摄氏度))"
    r"(?=$|[\s(）)。，,;；/]|[\u3400-\u9fff])"
)
RESULT_VALUE_END = re.compile(r"\s*(?:$|[)（(])")
RESULT_CATEGORICAL = re.compile(
    r"(?:(?:弱|强|可疑)?阳性|阴性|未检出|已检出|检出|未见异常|正常|异常|通过|未通过)"
    r"(?=\s*(?:$|[()]))"
)
RESULT_OBSERVATION = re.compile(
    r"(?:未见|可见|可探及|探及|未检出|检出|(?:未|没(?:有)?)检测到)"
    r"\s*(?P<finding>[\u3400-\u9fff]{2,24})"
    r"(?=\s*(?:$|[()]))"
)
RESULT_DETECTION_SUBJECT = re.compile(r"(?:未检出|检出|(?:未|没(?:有)?)检测到)\s*$")
RESULT_OTHER_OUTCOME = re.compile(r"阳性|阴性")
STRUCTURED_NUMBER_FIELDS = (".valueQuantity", ".valueDecimal", ".valueInteger")
EVIDENCE_MATCH_CHAR = re.compile(r"[\w\u3400-\u9fff]")
EVIDENCE_NONSPACE = re.compile(r"\S")


def _has_anchored_result(before: str, after: str, *, structured: bool) -> bool:
    # In “未检出某项” the observed indicator follows the result predicate.
    if RESULT_DETECTION_SUBJECT.search(before) and not after.strip(" )"):
        return True
    # A quotation can end the field immediately after its unit. Only trim the
    # closing delimiter on this matching view, never the returned original.
    value = RESULT_VALUE_LABEL.sub("", after, count=1).rstrip().rstrip('”’」』"')
    if quantity := RESULT_QUANTITY.match(value):
        remainder = value[quantity.end():]
        return structured or bool(RESULT_UNIT.match(remainder) or RESULT_VALUE_END.match(remainder))
    if RESULT_CATEGORICAL.match(value):
        return True
    if observation := RESULT_OBSERVATION.match(value):
        # Findings use clinical observations. Phrases such as “未见本次报告”
        # describe document availability even when placed below a result label.
        finding = observation["finding"]
        return not (EVIDENCE_RESULT_FIELD.search(finding)
                    or EVIDENCE_FIELD_ONLY.fullmatch(STATUS_PREAMBLE.sub("", finding, count=1))
                    or RESULT_OTHER_OUTCOME.search(finding))
    return False


def _eligible_evidence_mention(
    row: RecordExcerpt, indicator: re.Pattern[str], *, glucose: GlucoseSelector | None, measurement: bool,
) -> bool:
    # Evaluate an indicator only with its local qualifier. The returned citation
    # still covers the exact source field, including any neighboring clauses.
    original = unicodedata.normalize("NFKC", row["text"])
    if ADMINISTRATIVE_DOCUMENT.match(original):
        return False
    clauses = EVIDENCE_CLAUSE.split(original)
    for index in range(0, len(clauses), 2):
        raw = clauses[index].casefold()
        offsets: list[int] = []
        if measurement:
            # Project the matched name back onto the punctuated text when a
            # result must follow it. Glucose time qualifiers keep punctuation.
            characters = (EVIDENCE_NONSPACE if glucose else EVIDENCE_MATCH_CHAR).finditer(raw)
            offsets = [character.start() for character in characters]
            clause = "".join(raw[offset] for offset in offsets)
        else:
            clause = _glucose_text(raw) if glucose else compact(raw)
        for mention in indicator.finditer(clause):
            before, after = compact(clause[:mention.start()]), compact(clause[mention.end():])
            if (EVIDENCE_NOT_FOR_BEFORE.search(before) or EVIDENCE_NOT_FOR_AFTER.match(after)
                    or EVIDENCE_NO_RESULT_AFTER.match(after)
                    or (EVIDENCE_NO_RESULT_BEFORE.search(before) and EVIDENCE_RESULT_FIELD.match(after))):
                continue
            if ORIGINAL_UNAVAILABLE.match(after):
                continue
            absent_test = EVIDENCE_NOT_RUN_BEFORE.search(before) or EVIDENCE_NOT_RUN_AFTER.match(after)
            # A heading can be followed by a subjectless status (“本段未记检查结果”).
            # If the next clause names another test, it cannot qualify this one.
            has_adjacent_clause = index + 2 < len(clauses) and clauses[index + 1] in {",", "\n"}
            if EVIDENCE_FIELD_ONLY.fullmatch(after) and has_adjacent_clause:
                status = STATUS_PREAMBLE.sub("", compact(clauses[index + 2]), count=1)
                if EVIDENCE_NO_RESULT_AFTER.fullmatch(status) or ORIGINAL_UNAVAILABLE.fullmatch(status):
                    continue
                absent_test = absent_test or EVIDENCE_NOT_RUN_AFTER.fullmatch(status)
            if absent_test and (measurement or not row["patient_report"]
                                or not EVIDENCE_PATIENT_ACCOUNT.search(clause + absent_test[0])):
                continue
            if measurement:
                prefix = raw[:offsets[mention.start()]]
                suffix = raw[offsets[mention.end() - 1] + 1:]
                structured = row["locator"].endswith(STRUCTURED_NUMBER_FIELDS)
                if _has_anchored_result(prefix, suffix, structured=structured):
                    return True
                if (has_adjacent_clause and RESULT_LABEL_ONLY.fullmatch(suffix)
                        and _has_anchored_result("", clauses[index + 2].casefold(), structured=False)):
                    return True
                continue
            return True
    return False


def match_clinical(
    excerpts: list[RecordExcerpt], card: Card | None, term: str, *, glucose: GlucoseSelector | None = None,
    measurement: bool = False,
) -> list[RecordExcerpt]:
    if glucose:
        indicator = GLUCOSE_PATTERNS[glucose]
        if glucose == "post-meal":
            indicator = re.compile(indicator.pattern + "|" + TIMED_AFTER_MEAL.pattern)
    else:
        terms = [compact(value) for value in card.terms] if card else [term] if term else []
        if not terms:
            return excerpts
        pattern = "|".join(re.escape(value) for value in sorted(terms, key=len, reverse=True))
        # A private literal may begin with a measurement interval. Its first
        # digit cannot be part of a longer integer or decimal in the excerpt.
        indicator = re.compile(rf"(?<!\d){pattern}" if not card and term[0].isdecimal() else pattern)
    return [row for row in excerpts if _eligible_evidence_mention(row, indicator, glucose=glucose, measurement=measurement)]


def _display_time(value: str) -> str:
    return record_timestamp(value).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M（北京时间）")


def record_citation(revision: int, kind: RecordKind, read: ClinicalRead, row: RecordExcerpt) -> Citation:
    version = row["version"] or "摘要指纹-" + hashlib.sha256(row["text"].encode()).hexdigest()[:12]
    return {
        "reference": f"v{revision}:{row['locator']}@{version}",
        "label": "随访记录 · 患者自述" if row.get("patient_report") else SOURCE_LABELS[kind],
        "text": row["text"], "source_type": kind, "freshness": SOURCE_STATES[read["state"]],
        "retrieved_at": _display_time(read["read_at"]), "dated": _display_time(row["dated"]), "version": version,
    }


def knowledge_citation(card: Card) -> Citation:
    citation: Citation = {
        "reference": f"knowledge:{card.version}:{card.id}:{card.digest[:12]}",
        "label": "医学参考 · " + card.title, "text": card.summary, "source_type": "knowledge",
        "freshness": f"公开资料 · 核验于 {card.checked_on}", "version": card.version, "section": card.section,
        "url": card.url, "source_title": f"{card.publisher}｜{card.source_title}",
    }
    if card.credit:
        citation["credit"] = card.credit
    if card.reuse_policy:
        citation["reuse_policy"] = card.reuse_policy
    return citation


@dataclass
class ClinicalEvidence:
    query: ClinicalQuery
    view: RunView
    case: CaseView | None
    ledger: Ledger
    term: str = ""
    include_public: bool = False
    reads: dict[RecordKind, ClinicalRead] = field(default_factory=dict)
    card: Card | None = None
    cards: dict[str, Card] = field(default_factory=dict)
    searched: bool = False
    preferences: dict[str, str] = field(default_factory=dict)

    def available(self) -> list[str]:
        kind = self.query["kind"]
        if self.query.get("choose_topic"):
            return ["finish"]
        if sources := self.query.get("sources"):
            if topics := self.query.get("topics"):
                sources = [source for topic in topics if clinical_topic_card(topic)
                           for source in sources_for_topic(self.query, topic)]
            if self.case is None and kind != "knowledge":
                return ["finish"]
            if "record" in sources and "record" not in self.reads:
                return ["read_record"]
            choices = [action for action, source in ACTION_KINDS.items() if source in sources and source not in self.reads]
            if "knowledge" in sources and not self.searched:
                choices.append("search_clinical")
            return choices or ["finish"]
        if self.query.get("needs_indicator") and not self.term:
            return ["finish"]
        if kind == "knowledge":
            return ["finish"] if self.searched else ["search_clinical"]
        if self.case is None:
            return ["finish"]
        if kind == "combined":
            if "record" not in self.reads:
                # Start with the authorized HIS chart. The model can then choose the follow-up or named topic.
                return ["read_record"]
            choices = []
            if "followup" not in self.reads:
                choices.append("read_followup")
            if not self.searched and (self.query["topic"] or "followup" in self.reads):
                choices.append("search_clinical")
            return choices or ["finish"]
        action = "read_record" if kind == "record" else "read_followup"
        if not self.reads:
            return [action]
        return ["search_clinical"] if self.include_public and not self.searched else ["finish"]

    def act(self, action: str) -> tuple[str, Literal["ok", "needs_review"]]:
        if action == "search_clinical":
            self.searched = True
            if topics := self.query.get("topics"):
                public_topics = [topic for topic in topics if "knowledge" in sources_for_topic(self.query, topic)]
                self.cards = {topic: card for topic in public_topics if (card := active_clinical_card(topic))}
                if not self.cards:
                    return "publication_missing", "needs_review"
                return ("publication_found", "ok") if len(self.cards) == len(public_topics) else (
                    "publication_partial", "needs_review",
                )
            self.remember_topic()
            self.card = active_clinical_card(self.query["topic"])
            return ("publication_found", "ok") if self.card else ("publication_missing", "needs_review")
        if self.case is None:
            return "scope_missing", "needs_review"
        kind = ACTION_KINDS[action]
        result = self.ledger.clinical_read(self.view["id"], self.view["revision"], self.case["id"], kind)
        self.reads[kind] = result
        if result["state"] in {"live", "cached", "imported"}:
            return (result["state"] + "_found" if result["excerpts"] else result["state"] + "_empty"), "ok"
        return result["state"], "needs_review"

    def verify(self) -> bool:
        return self.available() == ["finish"] and (self.case is not None or self.query["kind"] == "knowledge")

    def _selected(self, topic: str | None = None) -> tuple[dict[RecordKind, list[RecordExcerpt]], bool]:
        selected_topic = self.query["topic"] if topic is None else topic
        card = clinical_topic_card(selected_topic)
        glucose = glucose_selector_for(self.query, selected_topic)
        rows: dict[RecordKind, list[RecordExcerpt]] = {
            kind: (match_clinical(read["excerpts"], card, self.term, glucose=glucose)
                   if card or (topic is None and not selected_topic) else [])
            for kind, read in self.reads.items()
            if topic is None or kind in sources_for_topic(self.query, topic)
        }
        chart, followup = rows.get("record", []), rows.get("followup", [])
        unlinked = False
        if self.query["kind"] == "combined" and "record" in rows and followup and (chart or topic is not None):
            # The document reference timestamp is the index time. It cannot decide which encounter to join.
            encounters = {row["encounter"] for row in chart}
            if len(encounters) == 1 and "" not in encounters:
                linked = [row for row in followup if row["encounter"] in encounters]
            else:
                linked = []
            unlinked = not linked
            rows["record"], rows["followup"] = chart, linked
        return {
            kind: ordered(self.reads[kind], values, self.preferences.get(kind, ""))
            for kind, values in rows.items()
        }, unlinked

    def remember_topic(self) -> None:
        if self.query["topic"] or self.term or self.query.get("topics"):
            return
        # Only a topic actually present in eligible source fields can be carried forward.
        rows, _ = self._selected()
        topics = {base_topic(row["text"]) for group in rows.values() for row in group[:2]} - {""}
        if len(topics) == 1:
            self.query["topic"] = next(iter(topics))

    def prepare(self, turn: ReviewTurn) -> list[dict]:
        if not self.reads or not self.case or not self.query["topic"]:
            return []
        self.preferences = self.ledger.case_preferences(
            self.view["id"], self.view["revision"], self.case["id"], self.query["topic"],
        )
        rows, _ = self._selected()
        feedback = []
        turn["evidence_options"] = []
        for kind, values in rows.items():
            read = self.reads[kind]
            options = []
            if read["state"] in {"live", "imported"} and len(values) > 1:
                for row in values[:MAX_OPTIONS]:
                    token = content_token(read, row)
                    turn["evidence_options"].append({"kind": kind, "token": token})
                    options.append({"token": token, **record_citation(turn['revision'], kind, read, row)})
            chosen = self.preferences.get(kind, "")
            if options or chosen:
                applies = bool(values and read["state"] in {"live", "imported"}
                               and chosen == content_token(read, values[0]))
                feedback.append({"kind": kind, "label": SOURCE_LABELS[kind], "active": applies,
                                 "saved": bool(chosen), "options": options})
        return feedback

    def topic_choices(self) -> list[dict[str, str]]:
        if not self.query.get("choose_topic"):
            return []
        return [{"topic": topic, "title": card.title} for topic in self.query.get("topics", [])
                if (card := clinical_topic_card(topic))]

    def topic_answers(self, turn: ReviewTurn) -> list[TopicAnswer]:
        if self.query.get("choose_topic") or not self.verify():
            return []
        answers: list[TopicAnswer] = []
        for topic in self.query.get("topics", []):
            card = clinical_topic_card(topic)
            if card:
                answer, citations = self._answer_topic(turn, topic)
                answers.append({"topic": topic, "title": card.title, "answer": answer, "citations": citations})
        return answers

    def answer(self, turn: ReviewTurn) -> tuple[str, list[Citation]]:
        if self.query.get("choose_topic"):
            return "你想先核对哪一项？", []
        if self.query.get("needs_indicator") and not self.term:
            return "请再写明要核对的指标名称。", []
        if not self.verify():
            return "请先选定要核对的病例。也可以直接问例如「糖化血红蛋白是什么」。", []
        if self.query.get("topics"):
            return "请写明要核对的指标和来源。", []
        return self._answer_topic(turn)

    def _answer_topic(self, turn: ReviewTurn, topic: str | None = None) -> tuple[str, list[Citation]]:
        citations: list[Citation] = []
        notes: list[str] = []
        rows, unlinked = self._selected(topic)
        for kind, matched in rows.items():
            result = self.reads[kind]
            label = SOURCE_LABELS[kind]
            state = result["state"]
            # For an empty response distinguish checked absence from outage, stale copies and unlinked data.
            if state == "cached" and (topic is None or not matched):
                notes.append(f"{label}使用上次同步内容（{_display_time(result['read_at'])}）。")
            elif state == "imported" and topic is None:
                notes.append(f"{label}来自离线导入。")
            elif state not in {"live", "cached", "imported"}:
                notes.append(f"{label}：{SOURCE_STATES[state]}。")
            if not matched and state in {"live", "cached", "imported"} and not (kind == "followup" and unlinked):
                notes.append(f"{label}中没有找到本次可引用的资料。")
            if (matched and state in {"live", "imported"} and self.preferences.get(kind)
                    == content_token(result, matched[0])):
                notes.append(f"{label}优先显示已核对的引用。")
            citations.extend(record_citation(turn['revision'], kind, result, row) for row in matched[:3])
        if unlinked:
            notes.append("这项随访无法核对为同次就诊。可以单独查随访原文。" if topic is not None else
                         "未找到与病历具有同一就诊编号的随访记录。可单独查询随访，但无法将它归到这次就诊。")
        card = self.card if topic is None else self.cards.get(topic)
        if card:
            citations.append(knowledge_citation(card))
        elif self.searched and (topic is None or "knowledge" in sources_for_topic(self.query, topic)):
            notes.append("本地医学知识库没有找到可对应的条目。" +
                         ("" if self.term else "可补充指标名称。"))
        if citations and topic is None:
            notes.insert(0, "按来源列出可核对的原文和参考资料。")
        return " ".join(notes), citations
