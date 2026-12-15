"""Opt-in, reviewed examples for the signed-reply reader only."""

import json
from hashlib import sha256
from pathlib import Path
from time import monotonic

from .answer_resolution import RELATION
from .handoff_review import Planner
from .preparation_semantics import CONCEPTS, INTERPRET
from .semantic_lessons import examples, validate_lessons

WITH_EXAMPLES = RELATION + """
The examples are corrected synthetic cases, not evidence about this patient.
item1, item2 etc. refer to different documents within each example only. Compare relationships,
especially what changed. Independently judge ONLY the current question and its replies."""


def contract(model: str) -> str:
    settings = ["signed-reply/2", model, INTERPRET, WITH_EXAMPLES, sorted(CONCEPTS)]
    return sha256(json.dumps(settings).encode()).hexdigest()


class LessonReview:
    """Never pass a learned answer directly to the application or modify a tool request."""

    def __init__(self, reader: Planner, lessons: list[dict]):
        validate_lessons(lessons)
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


def load_review(reader: Planner, model: str, filename: str, approved_digest: str) -> LessonReview:
    """The operator supplies the digest separately after inspecting the local report."""
    try:
        with Path(filename).open("rb") as stream:
            raw = stream.read(512_001)
        if len(raw) > 512_000 or sha256(raw).hexdigest() != approved_digest:
            raise ValueError
        data = json.loads(raw)
        if (not isinstance(data, dict) or set(data) != {"contract", "lessons", "validation"}
                or data["contract"] != contract(model) or not data["lessons"]
                or not qualifies(data["validation"], data["lessons"])):
            raise ValueError
        return LessonReview(reader, data["lessons"])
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
