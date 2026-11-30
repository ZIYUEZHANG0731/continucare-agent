"""Versioned, bounded retrieval feedback. The public catalog contains no case data."""

import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import TypedDict

from .clinical_records import ClinicalRead, RecordExcerpt, RecordKind
from .handoff import today
from .knowledge import RELEASE, candidates, compact, load_release

_CLINICAL_PACK = load_release(Path(__file__).with_name("data") / "clinical_followup.json")
_SHARED_FOLLOWUP_TERMS = {
    "heart-failure-weight": (),
    "stroke-rehab-log": (),
    "home-peak-flow-recording": ("呼气峰流速", "呼气流量峰值", "峰流速", "峰流量", "PEF", "peak expiratory flow"),
    "home-oxygen-recording": ("血氧饱和度", "指脉氧", "指夹血氧", "SpO₂"),
}
# Search terms can differ by role while the published source and version stay the same.
_SHARED_FOLLOWUP_CARDS = tuple(
    replace(card, terms=_SHARED_FOLLOWUP_TERMS[card.id] or card.terms + card.scope_groups[0])
    for card in RELEASE.cards if card.id in _SHARED_FOLLOWUP_TERMS
)
CLINICAL_RELEASE = replace(
    _CLINICAL_PACK, cards=_CLINICAL_PACK.cards + _SHARED_FOLLOWUP_CARDS,
    digest=hashlib.sha256("".join([_CLINICAL_PACK.digest, *(card.digest for card in _SHARED_FOLLOWUP_CARDS)]).encode()).hexdigest(),
)
EVAL_VERSION = "public-alias/1"
MIN_REPORTS = 2
MAX_OPTIONS = 6
PUBLIC_ALIASES = {
    "a1c-average": ("三月平均糖指标", "a1c"),
    "home-pressure": ("家中量压", "home-bp"),
}
PUBLIC_CONTROLS = {
    "家庭血压怎么测": "home-bp", "糖化血红蛋白是什么": "a1c",
    "CR是什么": "", "病历里的三月平均糖指标": "", "是不是应该调整药量": "",
}


class Choice(TypedDict):
    kind: RecordKind
    token: str


def content_token(read: ClinicalRead, row: RecordExcerpt) -> str:
    content = json.dumps([read.get("source_scope"), row], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()


def ordered(read: ClinicalRead, rows: list[RecordExcerpt], preferred: str) -> list[RecordExcerpt]:
    if read["state"] not in {"live", "imported"} or not preferred:
        return rows
    return sorted(rows, key=lambda row: content_token(read, row) != preferred)


def public_alias(question: str) -> str:
    phrase = compact(question)
    for key, (word, _) in PUBLIC_ALIASES.items():
        if re.fullmatch(r"(?:请问)?(?:什么是)?" + re.escape(compact(word)) + r"(?:是什么|什么意思|代表什么)?", phrase):
            return key
    return ""


def base_topic(text: str) -> str:
    hits = [item for item in candidates(text, CLINICAL_RELEASE) if item.card.active(today())]
    if not hits or (len(hits) > 1 and hits[0].score == hits[1].score):
        return ""
    return hits[0].card.id


def learned_topic(question: str, active: frozenset[str]) -> str:
    key = public_alias(question)
    if key in active and key in PUBLIC_ALIASES:
        card = CLINICAL_RELEASE.get(PUBLIC_ALIASES[key][1])
        if card and card.active(today()):
            return card.id
    return ""


def alias_manifest(key: str) -> str:
    material = [EVAL_VERSION, PUBLIC_ALIASES[key], CLINICAL_RELEASE.digest, PUBLIC_CONTROLS]
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def evaluate_alias(key: str, active: frozenset[str]) -> dict:
    word, expected = PUBLIC_ALIASES[key]
    activation = [word + "是什么", "请问什么是" + word]
    cases = {**PUBLIC_CONTROLS, **dict.fromkeys(activation, expected)}
    # Existing exact alias behavior is also part of the frozen controls when releasing another entry.
    for installed in sorted(active - {key}):
        phrase, existing_topic = PUBLIC_ALIASES[installed]
        cases[phrase + "是什么"] = existing_topic

    def scored(known: frozenset[str]) -> tuple[int, bool]:
        actual = {question: base_topic(question) or learned_topic(question, known) for question in cases}
        count = sum(actual[question] == result for question, result in cases.items())
        controls_ok = all(actual[question] == cases[question] for question in cases if question not in activation)
        return count, controls_ok

    baseline, controls_before = scored(active - {key})
    candidate, controls_after = scored(active | {key})
    return {
        "version": EVAL_VERSION, "manifest": alias_manifest(key), "total": len(cases),
        "baseline": baseline, "candidate": candidate, "passed": controls_before and controls_after
        and candidate == len(cases) and candidate > baseline,
    }
