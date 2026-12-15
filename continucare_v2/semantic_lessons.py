"""Retrieve contrastive examples learned from labeled synthetic review failures."""

import json
from collections import defaultdict
from collections.abc import Iterable
from copy import deepcopy
from itertools import pairwise
from math import fsum

from .preparation_semantics import CONCEPTS, DOCUMENTS, INTENTS, OPERATIONS, SAME_ITEM
from .semantic_references import OTHER_ITEM

_INPUT = {"intent", "requested", "document_match", "question", "replies"}
_VERDICTS = ("supported", "unsupported", "uncertain")
_SIGNALS = {"bring", "waive", "complete", "missing", "past", "current", "ack", "unclear",
            "self_report", "conditional", "invalid", "missing_context"}
_DOCS = set(DOCUMENTS) | {"paperwork", SAME_ITEM, OTHER_ITEM}
_ITEMS = {f"item{i + 1}" for i in range(len(_DOCS))}
_MAX_LESSONS = 128
_MIN_SIMILARITY = 0.5
_MIN_MARGIN = 0.05


def _require(test) -> None:
    if not test:
        raise ValueError("invalid semantic lesson")


def _array(value, limit: int) -> list:
    _require(isinstance(value, list) and len(value) <= limit)
    return value


def _abstract(data: dict, *, saved: bool = False) -> dict:
    """Rename by first mention across the question and all replies, retaining co-reference."""
    fields = _INPUT | {"decision", "mistake"} if saved else _INPUT
    _require(isinstance(data, dict) and data.keys() == fields)
    _require(data["intent"] in INTENTS and data["intent"] != "other")
    documents = _ITEMS if saved else _DOCS
    aliases = {}

    def tokens(values, *, topics=False):
        result = []
        for word in _array(values, len(documents) if topics else 160):
            _require(isinstance(word, str))
            if word in documents:
                word = aliases.setdefault(word, f"item{len(aliases) + 1}")
            else:
                _require(not topics and word in CONCEPTS and word not in _DOCS)
            result.append(word)
        return sorted(set(result), key=lambda k: int(k[4:])) if topics else result

    question = [tokens(part) for part in _array(data["question"], 12)]
    _require(sum(map(len, question)) <= 64)
    requested = tokens(data["requested"], topics=True)
    replies = []
    mentioned = set()
    count = words = 0
    for reply in _array(data["replies"], 24):
        rows = []
        for row in _array(reply, 24):
            _require(isinstance(row, dict) and row.keys() == {"signals", "topics", "concepts"})
            signals = _array(row["signals"], len(_SIGNALS))
            _require(all(isinstance(s, str) and s in _SIGNALS for s in signals))
            concepts = tokens(row["concepts"])
            topics = tokens(row["topics"], topics=True)
            mentioned.update(topics)
            count += 1
            words += len(concepts)
            _require(count <= 24 and words <= 160)
            rows.append({"topics": topics, "signals": sorted(set(signals)), "concepts": concepts})
        replies.append(rows)
    match = ("open" if not requested else "full" if mentioned.issuperset(requested)
             else "disjoint" if mentioned.isdisjoint(requested) else "partial")
    _require(data["document_match"] == match)
    return {"intent": data["intent"], "requested": requested, "document_match": match,
            "question": question, "replies": replies}


def _features(case: dict) -> frozenset:
    """Keep word order and document-to-action links. Framing words still reach the model."""
    result = set()

    def clause(role, concepts):
        words = [c for c in concepts if c not in {"visit", "current", "question", "still", "unknown", "request"}]
        result.update((role, word) for word in words if word not in _ITEMS)
        result.update((role, a, b) for a, b in pairwise(words))

    for part in case["question"]:
        clause("ask", [w for w in part if w != "mine"])
    for reply in case["replies"]:
        for row in reply:
            clause("answer", row["concepts"])
            result.update(("signal", tuple(row["topics"]), signal) for signal in row["signals"] if signal != "current")
    return frozenset(result)


def _key(case: dict):
    return case["intent"], case["document_match"], tuple(case["requested"]), _features(case)


def learn(samples: Iterable[tuple[dict, str, str]]) -> list[dict]:
    """Each sample is (review input, actual model decision, human label). Repeats get no vote."""
    groups = defaultdict(list)
    for data, actual, expected in samples:
        _require(actual in _VERDICTS and expected in _VERDICTS)
        view = _abstract(data)
        key = _key(view)
        if key[-1]:
            groups[key].append({**view, "mistake": actual != expected, "decision": expected})
    lessons = []
    for group in groups.values():
        if len({item["decision"] for item in group}) == 1:
            # Retain a verified error in preference to a successful repeat.
            lessons.append(min(group, key=lambda x: (not x["mistake"], json.dumps(x, sort_keys=True))))
    failed = {item["intent"] for item in lessons if item["mistake"]}
    lessons = [item for item in lessons if item["intent"] in failed]
    _require(len(lessons) <= _MAX_LESSONS)
    return sorted(lessons, key=lambda x: json.dumps(x, sort_keys=True))


def validate_lessons(lessons: list[dict]) -> None:
    """Reject noncanonical artifacts, including conflicting labels and raw document names."""
    seen = set()
    failed = set()
    for item in _array(lessons, _MAX_LESSONS):
        view = _abstract(item, saved=True)
        _require(item["decision"] in _VERDICTS and type(item["mistake"]) is bool)
        _require(all(item[k] == v for k, v in view.items()))
        key = _key(view)
        _require(key[-1] and key not in seen)
        seen.add(key)
        if item["mistake"]:
            failed.add(item["intent"])
    _require(all(item["intent"] in failed for item in lessons))


def _relation(case: dict) -> tuple | None:
    """Describe the overlap between the requested and instructed operations.

    Only compare a single, definite instruction about one item. The training
    label supplies the outcome. Neither a shared verb nor a mismatch votes.
    """
    if case["document_match"] != "full" or len(case["requested"]) != 1:
        return None
    rows = [row for reply in case["replies"] for row in reply if row["topics"] or row["signals"]]
    if len(rows) != 1 or set(rows[0]["signals"]) - {"bring", "current"} or "bring" not in rows[0]["signals"]:
        return None
    answer = set(rows[0]["concepts"])
    question = {word for part in case["question"] for word in part}
    if answer & {"not", "none_needed", "unclear", "condition", "question", "pending", "withdrawn", "past"}:
        return None
    asked = frozenset(OPERATIONS[w] for w in question if w in OPERATIONS)
    offered = {OPERATIONS[w] for w in answer if w in OPERATIONS}
    if not asked or not offered:
        return None
    return asked, asked & offered, bool(offered - asked)


def examples(lessons: list[dict], observations: dict) -> list[dict]:
    """Only a nearby failure can trigger a hint. A closer correct control suppresses it."""
    validate_lessons(lessons)
    query = _abstract(observations)
    target = _features(query)
    pool = [(item, _features(item)) for item in lessons if item["intent"] == query["intent"]]
    # A cue shared across decisions distinguishes them less than one unique to a label.
    labels = defaultdict(set)
    for item, features in pool:
        for feature in features:
            labels[feature].add(item["decision"])

    def weight(features):
        return fsum(1 / max(1, len(labels[f])) for f in features)

    def similarity(left, right):
        shared = left & right
        return 2 * weight(shared) / (weight(left) + weight(right)) if shared else 0

    relation = _relation(query)
    ranked = []
    for item, features in pool:
        if item["document_match"] != query["document_match"]:
            continue
        score = similarity(features, target)
        if relation is not None and _relation(item) == relation:
            # Generalize across another document or different word order. A
            # contradictory label for the same relationship forces abstention.
            score = 1.0
        ranked.append((score, item))
    ranked.sort(key=lambda pair: -pair[0])
    if not ranked or ranked[0][0] < _MIN_SIMILARITY or not ranked[0][1]["mistake"]:
        return []
    score, best = ranked[0]
    if any(score - s < _MIN_MARGIN and other["decision"] != best["decision"] for s, other in ranked):
        return []
    anchor = _features(best)
    if not any(f[0] != "ask" for f in anchor & target):
        return []

    # Pair the mistake with a different outcome for a similar question OR similar evidence.
    question = {f for f in anchor if f[0] == "ask"}

    def contrast(features):
        ask = {f for f in features if f[0] == "ask"}
        return max(similarity(question, ask), similarity(anchor - question, features - ask))

    others = [(contrast(features), item) for item, features in pool if item["decision"] != best["decision"]]
    selected = [best]
    if others:
        overlap, alternative = max(others, key=lambda pair: pair[0])
        if overlap >= _MIN_SIMILARITY:
            selected.append(alternative)
    return [deepcopy({k: v for k, v in item.items() if k != "mistake"}) for item in selected]
