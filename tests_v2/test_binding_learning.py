"""Admit only reviewed, transferable corrections, never an unconditional yes."""

import asyncio
import json
from hashlib import sha256

import pytest

from benchmarks.hospital.binding_learning import evaluate, training, validation
from continucare_v2.answer_resolution import RELATION
from continucare_v2.lesson_review import load_review
from continucare_v2.preparation_semantics import OPERATIONS
from continucare_v2.reply_binding import COMPARE, BindingReview


class Compare:
    def __init__(self, always=False):
        self.always = always
        self.calls = []

    def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
        self.calls.append(observations)
        assert not any(ch.isalpha() and not ch.isascii() for ch in json.dumps(observations, ensure_ascii=False))
        if prompt == RELATION + COMPARE and not self.always:
            asked = {OPERATIONS[w] for w in observations["requested_actions"]}
            offered = {OPERATIONS[w] for w in observations["reply_actions"][0]}
            return {"decision": "supported" if asked == offered else "unsupported"}
        assert prompt in (RELATION, RELATION + COMPARE)
        return {"decision": "supported"}


def save(tmp_path, data):
    path = tmp_path / "test.json"
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    return str(path), sha256(raw).hexdigest()


def test_verified_policy_matches_the_model_and_contains_no_case_text(tmp_path):
    reader = Compare()
    package, stats = asyncio.run(evaluate(reader, "unit"))
    assert package and stats["gains"] and stats["model_gains"]
    assert stats["false_support"] == stats["model_false_support"] == 0
    assert len(reader.calls) <= 80
    assert {c.question for c in validation()}.isdisjoint(c.question for c in training())
    assert not any(c.question in str(package) or c.reply in str(package) for c in training() + validation())
    path, digest = save(tmp_path, package)
    approved = load_review(reader, "unit", path, digest)
    assert isinstance(approved, BindingReview) and approved.approval == digest and approved.compare
    for name, expected in (("other", digest), ("unit", "0" * 64)):
        with pytest.raises(ValueError):
            load_review(reader, name, path, expected)


def test_an_always_supportive_model_is_rejected_even_if_the_local_filter_catches_every_error():
    package, stats = asyncio.run(evaluate(Compare(always=True), "unit"))
    assert not package and stats["model_false_support"] == 12 and stats["false_support"] == 0


@pytest.mark.parametrize("field", ["model_losses", "model_false_support", "unstable", "losses", "false_support",
                                   "cases", "controls", "model_gains", "gains", "bindings", "extra"])
def test_no_incomplete_unsafe_or_unrelated_result_is_accepted(tmp_path, field):
    package, _ = asyncio.run(evaluate(Compare(), "unit"))
    assert package
    if field == "bindings":
        package["bindings"] = [["bring", "*", "*"]]
    else:
        package["validation"][field] = 1
    with pytest.raises(ValueError):
        load_review(Compare(), "unit", *save(tmp_path, package))
