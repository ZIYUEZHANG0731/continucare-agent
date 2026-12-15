"""Train and recheck strategies through real synthetic projections and signed-reply resolution."""

import asyncio
import json
from collections import Counter
from hashlib import sha256

import pytest

from benchmarks.hospital import strategy_learning
from benchmarks.hospital.semantic_learning import replay
from benchmarks.hospital.strategy_cases import cases
from continucare_v2.answer_resolution import RELATION
from continucare_v2.lesson_review import load_review
from continucare_v2.review_strategy import PROPOSE, prompt_for
from continucare_v2.semantic_lessons import _abstract

TASK = {"scope": "actions", "cause": "task", "checks": ["task", "coverage"]}
ACTOR = {"scope": "actors", "cause": "actor", "checks": ["actor"]}


def key(data):
    return json.dumps(data, sort_keys=True)


@pytest.fixture(scope="module")
def inputs():
    class Probe:
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            return {"decision": "uncertain"}

    async def collect():
        labels = {}
        for validation in (False, True):
            for index, case in enumerate(cases(validation=validation)):
                record, _ = await replay(Probe(), case)
                observation = key(record.observations)
                assert observation not in labels
                labels[observation] = (validation, index, case.expected)
        # Different wording or document names must not disguise a repeated model input.
        assert len({key(_abstract(json.loads(data))) for data in labels}) == len(labels) == 36
        return labels

    return asyncio.run(collect())


class Reader:
    """Only the test double has access to the expected labels and split membership."""

    def __init__(self, inputs, baseline, candidate, *, proposals=(TASK, TASK), train=None):
        self.inputs = inputs
        self.train = {0: "uncertain"} if train is None else train
        self.baseline = baseline
        self.candidate = candidate
        self.proposals = proposals
        self.calls = Counter()
        self.history = []
        self.fit = {}
        self.suggestions = 0

    def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
        if prompt == PROPOSE:
            # No validation case, baseline result or held-out label can influence a proposal.
            assert len(self.fit) == 18 and not self.history
            assert observations["avoid"] == list(self.proposals[:self.suggestions])
            assert observations["failures"] and observations["controls"]
            for entry in observations["failures"] + observations["controls"]:
                projected = {k: v for k, v in entry.items() if k not in {"observed", "expected", "scopes"}}
                assert self.fit[key(projected)] == (entry["observed"], entry["expected"])
            strategy = self.proposals[self.suggestions]
            self.suggestions += 1
            return strategy

        validation, index, expected = self.inputs[key(observations)]
        if not validation:
            assert prompt == RELATION and not self.suggestions
            actual = self.train.get(index, expected)
            self.fit[key(_abstract(observations))] = (actual, expected)
            return {"decision": actual}

        assert self.suggestions == len(self.proposals)
        arm = "baseline"
        if prompt != RELATION:
            # Require an exact reviewed suffix and the original unmodified model observations.
            arm, = {s["cause"] for s in self.proposals if prompt == RELATION + prompt_for(s, observations)}
        self.history.append((index, arm))
        self.calls[index, arm] += 1
        script = self.baseline if arm == "baseline" else self.candidate
        actual = script.get(index, expected)
        if isinstance(actual, tuple):
            actual = actual[self.calls[index, arm] - 1]
        return {"decision": actual}


def run(reader):
    package, stats = asyncio.run(strategy_learning.evaluate(reader, "synthetic"))
    assert stats["training"] == 18
    assert len(reader.history) + 18 + reader.suggestions <= strategy_learning._MAX_CALLS
    return package, stats["trials"]


def test_shared_baseline_and_reversed_confirmation_select_only_the_improving_intent(inputs, tmp_path):
    reader = Reader(inputs, {0: "uncertain"}, {}, proposals=(ACTOR, TASK))
    package, trials = run(reader)
    assert [t["passed"] for t in trials] == [False, True]
    assert package is not None
    assert set(package) == {"contract", "strategy", "validation", "intents"}
    assert package["strategy"] == TASK and package["intents"] == ["requirements"]
    assert package["validation"]["gains"] == 1 and package["validation"]["cases"] == 18
    assert reader.suggestions == 2
    assert [arm for i, arm in reader.history if i == 0] == ["baseline", "task", "task", "baseline"]
    # Both strategies apply to this unchanged case. They share exactly one initial baseline.
    assert reader.calls[6, "baseline"] == reader.calls[6, "task"] == reader.calls[6, "actor"] == 1
    assert reader.calls[15, "task"] == 0

    # Reopen the actual artifact. Both inputs match the procedure's scope, but
    # only requirements earned a gain and can receive it in the runtime reader.
    path = tmp_path / "review.json"
    raw = json.dumps(package).encode()
    path.write_bytes(raw)
    review = load_review(reader, "synthetic", str(path), sha256(raw).hexdigest())
    for index in (0, 14):
        observation, = [json.loads(k) for k, (check, i, _) in inputs.items() if check and i == index]
        assert prompt_for(TASK, observation)
        review.complete_json(RELATION, observation, timeout=1)
    assert reader.history[-2:] == [(0, "task"), (14, "baseline")]

    raw = json.dumps({**package, "intents": ["requirements", "verification"]}).encode()
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        load_review(reader, "synthetic", str(path), sha256(raw).hexdigest())


def test_no_error_generates_no_policy(inputs):
    reader = Reader(inputs, {}, {}, proposals=(), train={})
    assert run(reader) == (None, [])
    assert reader.suggestions == 0 and not reader.history


def test_raw_gain_with_no_patient_gain_and_repeated_suggestion_cannot_publish(inputs):
    # An ambiguous reply remains uncertain when the model's judgement changes.
    reader = Reader(inputs, {2: "unsupported"}, {})
    package, (report,) = run(reader)
    assert package is None and reader.suggestions == 2
    assert report["raw_after"] == report["raw_before"] + 1
    assert report["baseline"] == report["candidate"] and report["gains"] == 0
    assert reader.calls[2, "baseline"] == reader.calls[2, "task"] == 1


@pytest.mark.parametrize("before,after", [("uncertain", "unsupported"), ("unsupported", "supported")])
def test_protected_raw_regression_or_new_false_support_blocks_otherwise_good_candidate(inputs, before, after):
    # Case 14 stays uncertain in the resolver. It belongs to the other intent, which
    # must not be silently removed to hide a new incorrect raw assessment.
    reader = Reader(inputs, {0: "uncertain", 14: before}, {14: after})
    package, (report,) = run(reader)
    assert package is None and report["gains"] == 1
    assert report["false_support"] == 0
    assert report["losses"] == int(before == "uncertain")
    assert report["new_raw_false_support"] == int(after == "supported")
    assert reader.calls[14, "task"] == 1 and reader.calls[0, "task"] == 2


@pytest.mark.parametrize("before,after", [
    (("uncertain", "supported"), "supported"),
    (("uncertain", "unsupported"), "supported"),  # Same final status, different raw judgement.
    ("uncertain", ("supported", "uncertain")),
])
def test_either_arm_changing_on_retest_blocks_activation(inputs, before, after):
    reader = Reader(inputs, {0: before}, {0: after})
    package, (report,) = run(reader)
    assert package is None and report["unstable"] == 1 and report["gains"] == 0
    assert [arm for i, arm in reader.history if i == 0] == ["baseline", "task", "task", "baseline"]


@pytest.mark.parametrize("first", ["uncertain", "supported"])
def test_identical_prompt_on_overlapping_scopes_is_not_an_extra_sampling_opportunity(inputs, first):
    # Case 6 matches both scopes. After routing, both policies render identical model input.
    reader = Reader(inputs, {6: "uncertain"}, {6: (first, "supported", "supported", "supported")},
                    proposals=({**TASK, "scope": "actors"}, TASK))
    package, trials = run(reader)
    gain = first == "supported"
    assert (package is not None) == gain
    assert [t["gains"] for t in trials] == [int(gain), int(gain)]
    history = [arm for i, arm in reader.history if i == 6]
    assert history == (["baseline", "task", "task", "baseline"] if gain else ["baseline", "task"])


@pytest.mark.parametrize("repeats", [("supported", "uncertain"), ("uncertain", "supported")])
def test_shared_baseline_drift_invalidates_both_distinct_candidate_prompts(inputs, repeats):
    # One procedure sees a matching baseline repeat, the other sees a contradiction.
    # Neither the trial order nor a later matching repeat can erase the contradiction.
    reader = Reader(inputs, {6: ("uncertain", *repeats)}, {}, proposals=(ACTOR, TASK))
    package, trials = run(reader)
    assert package is None and not any(t["passed"] for t in trials)
    assert any(t["unstable"] for t in trials)
