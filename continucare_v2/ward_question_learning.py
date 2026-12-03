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

ROUTES_SCHEMA_VERSION = 2
MINIMUM_MATCHING_FEATURES = 3
MINIMUM_SIMILARITY = 0.20
MINIMUM_MARGIN = 0.08
EVIDENCE_INTENTS = frozenset({"transfers", "candidates"})
CHINESE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
QUESTION_FRAME = re.compile(
    r"(?:还|再|也|现在|目前|眼下)?(?:值不值得|该不该|要不要|用不用|能不能|可不可以|有没有)|"
    r"(?:请|麻烦|烦请|帮我|劳烦|替我)(?:问问|看一下|查一下|核一下|核对一下|看看|查查|看|查|问|核对)?|"
    r"[吗么呢吧嘛](?=[^\u3400-\u4dbf\u4e00-\u9fff]|$)"
)



def question_features(question: str) -> frozenset[str]:
    """Extract hashed text fragments after removing case references and question framing."""
    if not 1 <= len(question) <= 400:
        return frozenset()
    question = unicodedata.normalize("NFKC", question)
    segments = CHINESE.findall(QUESTION_FRAME.sub(" ", DEICTIC.sub(" ", question)))
    return frozenset(
        hashlib.sha256(segment[start:start + size].encode()).hexdigest()[:16]
        for segment in segments
        for size in (3, 4)
        for start in range(len(segment) - size + 1)
    )


@dataclass(frozen=True)
class WardQuestionRoutes:
    version: str
    examples: tuple[tuple[str, frozenset[str]], ...]

    @classmethod
    def parse(cls, document: dict) -> WardQuestionRoutes:
        if document["schema_version"] != ROUTES_SCHEMA_VERSION:
            raise ValueError("unsupported ward question routes schema")
        examples = []
        for example in document["examples"]:
            intent, features = example["intent"], example["features"]
            if intent not in EVIDENCE_INTENTS or not isinstance(features, list) or not features:
                raise ValueError("invalid ward question route example")
            if any(not re.fullmatch("[0-9a-f]{16}", item) for item in features):
                raise ValueError("invalid ward question route feature")
            examples.append((intent, frozenset(features)))
        if {label for label, _ in examples} != EVIDENCE_INTENTS:
            raise ValueError("both ward question routes require verified examples")
        version = document["version"]
        digest = hashlib.sha256(
            json.dumps(document["examples"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:12]
        if version != f"ward-question-routes/{ROUTES_SCHEMA_VERSION}-{digest}":
            raise ValueError("ward question routes version does not match contents")
        label_features = {
            label: frozenset().union(*(features for intent, features in examples if intent == label))
            for label in EVIDENCE_INTENTS
        }
        common = frozenset.intersection(*label_features.values())
        return cls(version, tuple((label, features - common) for label, features in examples))

    def predict(self, question: str) -> list[str]:
        query = question_features(question)
        similarities = {label: 0.0 for label in EVIDENCE_INTENTS}
        for intent, features in self.examples:
            matching = len(query & features)
            if matching >= MINIMUM_MATCHING_FEATURES:
                score = matching / math.sqrt(len(query) * len(features))
                similarities[intent] = max(similarities[intent], score)
        best, next_best = sorted(similarities, key=similarities.__getitem__, reverse=True)
        if (similarities[best] < MINIMUM_SIMILARITY
                or similarities[best] - similarities[next_best] < MINIMUM_MARGIN):
            return []
        return [best]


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
