"""Local, abstaining evidence intent model for verified synthetic ward feedback."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files

from .ward_question_scope import DEICTIC

LEGACY_ROUTES_SCHEMA_VERSION = 2
ROUTES_SCHEMA_VERSION = 3
MINIMUM_MATCHING_FEATURES = 3
MINIMUM_SIMILARITY = 0.20
MINIMUM_MARGIN = 0.08
EVIDENCE_INTENTS = frozenset({"transfers", "candidates"})
CHINESE_CHARACTERS = r"[\u3400-\u4dbf\u4e00-\u9fff]"
CHINESE = re.compile(rf"{CHINESE_CHARACTERS}+")
QUESTION_FRAME = re.compile(
    r"(?:还|再|也|现在|目前|眼下)?(?:值不值得|该不该|要不要|用不用|能不能|可不可以|有没有)|"
    r"(?:请|麻烦|烦请|帮我|劳烦|替我)(?:问问|看一下|查一下|核一下|核对一下|看看|查查|看|查|问|核对)?|"
    r"[吗么呢吧嘛](?=[^\u3400-\u4dbf\u4e00-\u9fff]|$)"
)
CURRENT = r"(?:眼下|当下|目前|当前|现在|此刻|手头|眼前)(?:还)?"
WORK_NOUN = r"(?:待办(?:事项)?|任务|事项|工作(?:项)?|活(?:儿)?|单子)"
WHICH = r"哪(?:些|几(?:项|件|条|单|份|个)?)"
WORK_ITEMS = rf"(?:{WHICH}{WORK_NOUN}|哪几(?:项|件(?:事)?|单))"
ABILITY = r"(?:可以|能够|可|能)(?:(?:让|由)(?:别人|他人|人|同事)(?:来)?|(?:拿|用)?来)?"
ACTION = rf"(?P<action>{CHINESE_CHARACTERS}{{4,12}}?)"
CURRENT_WORK = (
    re.compile(rf"{CURRENT}有?{WORK_ITEMS}{ABILITY}{ACTION}"),
    re.compile(rf"{CURRENT}{ABILITY}{ACTION}的(?:是|有){WORK_ITEMS}"),
    re.compile(rf"{CURRENT}有?{WHICH}{ABILITY}{ACTION}的{WORK_NOUN}"),
)
READ_ONLY_TAIL = re.compile(r"(?:我(?:先|就)?|只)(?:看看|看一下|看一眼)")


def _fragment_digest(fragment: str) -> str:
    return hashlib.sha256(fragment.encode()).hexdigest()[:16]


def question_features(question: str) -> frozenset[str]:
    """Extract hashed text fragments after removing case references and question framing."""
    if not 1 <= len(question) <= 400:
        return frozenset()
    question = unicodedata.normalize("NFKC", question)
    segments = CHINESE.findall(QUESTION_FRAME.sub(" ", DEICTIC.sub(" ", question)))
    return frozenset(
        _fragment_digest(segment[start:start + size])
        for segment in segments
        for size in (3, 4)
        for start in range(len(segment) - size + 1)
    )


def local_question_features(question: str) -> frozenset[str]:
    """Hash the action in an affirmative query for current, enumerable work."""
    if not 1 <= len(question) <= 400:
        return frozenset()
    body, separator, tail = unicodedata.normalize("NFKC", question).partition("?")
    tail = tail.strip(" 。.!！")
    if not separator or (tail and not READ_ONLY_TAIL.fullmatch(tail)):
        return frozenset()
    if subject := DEICTIC.match(body):
        body = body[subject.end():]
    for pattern in CURRENT_WORK:
        if match := pattern.fullmatch(body.strip()):
            action = match["action"]
            if QUESTION_FRAME.search(action) or DEICTIC.search(action):
                return frozenset()
            return frozenset(_fragment_digest(action[start:start + 4]) for start in range(len(action) - 3))
    return frozenset()


@dataclass(frozen=True)
class WardQuestionRoutes:
    version: str
    examples: tuple[tuple[str, frozenset[str]], ...]
    local_examples: tuple[tuple[str, frozenset[str]], ...] = ()

    @classmethod
    def parse(cls, document: dict) -> WardQuestionRoutes:
        schema = document["schema_version"]
        if schema not in (LEGACY_ROUTES_SCHEMA_VERSION, ROUTES_SCHEMA_VERSION):
            raise ValueError("unsupported ward question routes schema")
        examples = []
        local_examples = []
        evidence_features = {}
        for example in document["examples"]:
            intent, features = example["intent"], example["features"]
            if intent not in EVIDENCE_INTENTS or not isinstance(features, list) or not features:
                raise ValueError("invalid ward question route example")
            if any(not isinstance(item, str) or not re.fullmatch("[0-9a-f]{16}", item) for item in features):
                raise ValueError("invalid ward question route feature")
            hashed = frozenset(features)
            evidence_features.setdefault(intent, set()).update(hashed)
            if "local_features" not in example:
                examples.append((intent, hashed))
                continue
            local = example["local_features"]
            if (schema != ROUTES_SCHEMA_VERSION or not isinstance(local, list) or not local
                    or any(not isinstance(item, str) or item not in hashed for item in local)):
                raise ValueError("invalid ward question local feature")
            local_examples.append((intent, frozenset(local)))
        if evidence_features.keys() != EVIDENCE_INTENTS:
            raise ValueError("both ward question routes require verified examples")
        version = document["version"]
        digest = hashlib.sha256(
            json.dumps(document["examples"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:12]
        if version != f"ward-question-routes/{schema}-{digest}":
            raise ValueError("ward question routes version does not match contents")
        label_features = {
            label: frozenset().union(*(features for intent, features in examples if intent == label))
            for label in EVIDENCE_INTENTS
        }
        common = frozenset.intersection(*label_features.values())
        return cls(
            version,
            tuple((label, features - common) for label, features in examples),
            tuple(
                (label, anchors)
                for label, anchors in local_examples
                if all(anchors.isdisjoint(features) for other, features in evidence_features.items() if other != label)
            ),
        )

    def predict(self, question: str) -> list[str]:
        query = question_features(question)
        similarities = {label: 0.0 for label in EVIDENCE_INTENTS}
        for intent, features in self.examples:
            matching = len(query & features)
            if matching >= MINIMUM_MATCHING_FEATURES:
                score = matching / math.sqrt(len(query) * len(features))
                similarities[intent] = max(similarities[intent], score)
        best, next_best = sorted(similarities, key=similarities.__getitem__, reverse=True)
        if similarities[best] >= MINIMUM_SIMILARITY:
            return [best] if similarities[best] - similarities[next_best] >= MINIMUM_MARGIN else []
        # Keep weak local evidence from overriding a known or ambiguous global match.
        if self.local_examples:
            anchors = local_question_features(question)
            labels = {intent for intent, expected in self.local_examples if anchors == expected}
            if len(labels) == 1:
                return list(labels)
        return []


@lru_cache(maxsize=1)
def _load_default_model() -> WardQuestionRoutes | None:
    asset = files("continucare_v2").joinpath("data/ward_question_routes.json")
    try:
        return WardQuestionRoutes.parse(json.loads(asset.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def ward_question_routes_version() -> str | None:
    model = _load_default_model()
    return model.version if model else None


def predict_evidence_intents(question: str) -> list[str]:
    """Return one read-only evidence intent when nearby labeled examples agree."""
    model = _load_default_model()
    return model.predict(question) if model else []
