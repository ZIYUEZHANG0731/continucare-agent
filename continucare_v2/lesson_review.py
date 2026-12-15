"""Opt-in, reviewed procedures or examples for the signed-reply reader only."""

import json
from hashlib import sha256
from pathlib import Path
from time import monotonic

from .answer_resolution import RELATION
from .handoff_review import Planner
from .preparation_semantics import CONCEPTS, INTERPRET
from .reply_binding import COMPARE, BindingReview, qualified
from .review_strategy import PROPOSE, prompt_for, validate
from .semantic_lessons import examples, validate_lessons

WITH_EXAMPLES = RELATION + """
The examples are corrected synthetic cases, not evidence about this patient.
item1, item2 etc. refer to different documents within each example only. Compare relationships,
especially what changed. Independently judge ONLY the current question and its replies."""


def contract(model: str) -> str:
    settings = ["signed-reply/2", model, INTERPRET, WITH_EXAMPLES, sorted(CONCEPTS)]
    return sha256(json.dumps(settings).encode()).hexdigest()


def binding_contract(model: str) -> str:
    return sha256(("adjacent-subject/4:" + COMPARE + contract(model)).encode()).hexdigest()


def strategy_contract(model: str) -> str:
    settings = ["review-procedure/1", contract(model), PROPOSE]
    return sha256(json.dumps(settings).encode()).hexdigest()


class StrategyReview:
    """A procedure can add review questions only, within its validated scope."""

    def __init__(self, reader: Planner, strategy: dict, intents: list[str]):
        validate(strategy)
        self.approval = ""
        self.reader = reader
        self.strategy = strategy
        self.intents = frozenset(intents)

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        deadline = monotonic() + timeout
        if (prompt == RELATION and isinstance(observations, dict)
                and observations.get("intent") in self.intents):
            prompt += prompt_for(self.strategy, observations)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return self.reader.complete_json(prompt, observations, timeout=remaining)


class LessonReview:
    """Never pass a learned answer directly to the application or modify a tool request."""

    def __init__(self, reader: Planner, lessons: list[dict]):
        validate_lessons(lessons)
        self.approval = ""
        self.reader = reader
        self.lessons = lessons

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        deadline = monotonic() + timeout
        if prompt == RELATION and isinstance(observations, dict):
            hints = examples(self.lessons, observations)
            if hints:
                prompt = WITH_EXAMPLES
                observations = {**observations, "examples": hints}
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return self.reader.complete_json(prompt, observations, timeout=remaining)


def load_review(reader: Planner, model: str, filename: str, approved_digest: str) -> LessonReview | StrategyReview | BindingReview:
    """The operator supplies the digest separately after inspecting the local report."""
    try:
        with Path(filename).open("rb") as stream:
            raw = stream.read(512_001)
        if len(raw) > 512_000 or sha256(raw).hexdigest() != approved_digest:
            raise ValueError
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError
        if set(data) == {"contract", "bindings", "validation"}:
            policy = BindingReview(reader, data["bindings"], compare=True)
            if data["contract"] != binding_contract(model) or not qualified(policy.bindings, data["validation"]):
                raise ValueError
            policy.approval = approved_digest
            return policy
        if set(data) == {"contract", "strategy", "validation", "intents"}:
            if data["contract"] != strategy_contract(model) or not qualifies(data["validation"]):
                raise ValueError
            split = data["validation"]["by_intent"]
            enabled = sorted(intent for intent, group in split.items() if group["gains"])
            if data["intents"] != enabled or any(g["hinted"] and not g["gains"] for g in split.values()):
                raise ValueError
            review = StrategyReview(reader, data["strategy"], enabled)
            review.approval = approved_digest
            return review
        if (set(data) != {"contract", "lessons", "validation"}
                or data["contract"] != contract(model) or not data["lessons"]
                or not qualifies(data["validation"], data["lessons"])):
            raise ValueError
        examples_review = LessonReview(reader, data["lessons"])
        examples_review.approval = approved_digest
        return examples_review
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise ValueError("无法核验语义纠错包，请检查复测结果、模型和审核摘要。") from error


def qualifies(report: dict, lessons: list[dict] | None = None) -> bool:
    """Require the complete paired check and a verified gain per enabled intent."""
    counts = {"cases", "hinted", "gains", "losses", "false_support", "raw_false_support",
              "new_raw_false_support", "unavailable", "unstable"}
    if (not isinstance(report, dict) or set(report) != counts | {"by_intent"}
            or any(type(report[k]) is not int or report[k] < 0 for k in counts)):
        return False
    split = report["by_intent"]
    sizes = {"requirements": 12, "verification": 6}
    if not isinstance(split, dict) or split.keys() != sizes.keys():
        return False
    fields = {"cases", "hinted", "gains"}
    for intent, size in sizes.items():
        group = split[intent]
        if (not isinstance(group, dict) or set(group) != fields
                or any(type(group[k]) is not int for k in fields)
                or not 0 <= group["gains"] <= group["hinted"] <= group["cases"] == size):
            return False
    if any(report[k] != sum(group[k] for group in split.values()) for k in fields):
        return False
    # Twelve checks are deliberately not supported. Existing model errors on these
    # may survive only when the resolver still prevents a patient-facing false claim.
    if (not report["gains"] or report["raw_false_support"] > 12 or report["new_raw_false_support"]
            or report["losses"] or report["false_support"] or report["unavailable"] or report["unstable"]):
        return False
    if lessons is None:
        return True
    enabled = {intent for intent, group in split.items() if group["gains"]}
    return (isinstance(lessons, list)
            and all(isinstance(item, dict) and isinstance(item.get("intent"), str) for item in lessons)
            and {item["intent"] for item in lessons} == enabled
            and all(not group["hinted"] or group["gains"] for group in split.values()))
