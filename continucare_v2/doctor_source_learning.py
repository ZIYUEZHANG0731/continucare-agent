"""Use reviewed source names only inside a single, explicit doctor lookup."""

import json
import re
import unicodedata
from pathlib import Path
from typing import cast

from .clinical_rag import TOPIC_WORD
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
METRIC = re.compile(rf"(?:血清|血浆|尿液)(?:肌酐|尿素氮|白蛋白|总蛋白)|{TOPIC_WORD}")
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


def source_lookup(question: str, routes: dict[str, RecordKind]) -> str:
    slot = source_slot(question)
    if slot and (kind := routes.get(slot[0])):
        normalized = unicodedata.normalize("NFKC", question).strip()
        if any(frame.fullmatch(normalized.casefold()) for frame in FRAMES):
            return normalized.replace(slot[0], CANONICAL[kind], 1)
        field = "数值" if re.search(r"数值|原数|原值|读数|多少", normalized) else "原文"
        return f"查{CANONICAL[kind]}里关于{slot[1]}的{field}。"
    return question
