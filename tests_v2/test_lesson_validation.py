"""Check the release gate with a scripted reader and the real signed-reply resolver."""

import asyncio
import json
from collections import Counter
from copy import deepcopy

import pytest

from benchmarks.hospital import semantic_learning as learning
from continucare_v2.lesson_review import WITH_EXAMPLES, qualifies


def key(observations):
    return json.dumps({k: v for k, v in observations.items() if k != "examples"}, sort_keys=True)


@pytest.fixture(scope="module")
def inputs():
    # Only the test reader knows the labels. Exercise the actual projection and resolution.
    class Probe:
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            return {"decision": "uncertain"}

    async def collect():
        labels = {}
        for validation in (False, True):
            for index, case in enumerate(learning.cases(validation=validation)):
                capture, _ = await learning.replay(Probe(), case)
                assert key(capture.observations) not in labels
                labels[key(capture.observations)] = (validation, index, case.expected)
        return labels

    return asyncio.run(collect())


class Reader:
    def __init__(self, inputs, train, baseline, candidate):
        self.inputs = inputs
        self.train = train
        self.baseline = baseline
        self.candidate = candidate
        self.calls = Counter()

    def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
        check, index, expected = self.inputs[key(observations)]
        hinted = prompt == WITH_EXAMPLES
        assert hinted == ("examples" in observations)
        assert check or not hinted
        calls = (check, index, hinted)
        self.calls[calls] += 1
        script = self.train if not check else self.candidate if hinted else self.baseline
        decision = script.get(index, expected)
        if isinstance(decision, tuple):
            decision = decision[self.calls[calls] - 1]
        return {"decision": decision}


def run(reader):
    package, stats = asyncio.run(learning.evaluate(reader, "synthetic"))
    assert sum(reader.calls.values()) <= 72
    return package["validation"], stats, package["lessons"]


def test_raw_correction_cannot_count_as_a_patient_gain(inputs):
    # A pending review already resolves to uncertain irrespective of the reader.
    report, stats, _ = run(Reader(inputs, {14: "unsupported"}, {14: "unsupported"}, {}))
    assert stats["raw_after"] == stats["raw_before"] + 1
    assert stats["candidate"] == stats["baseline"]
    assert report["hinted"] == 1 and report["gains"] == 0
    assert not qualifies(report)


def test_only_a_reconfirmed_final_gain_can_activate_an_intent(inputs):
    # Both intents have training errors. The second improves only the raw label.
    wrong = {0: "uncertain", 14: "unsupported"}
    reader = Reader(inputs, wrong, wrong, {})
    report, stats, lessons = run(reader)
    assert qualifies(report, lessons)
    assert {item["intent"] for item in lessons} == {"requirements"}
    assert report["by_intent"] == {
        "requirements": {"cases": 12, "hinted": 1, "gains": 1},
        "verification": {"cases": 6, "hinted": 0, "gains": 0},
    }
    assert stats["candidate"] == stats["baseline"] + 1
    assert stats["raw_after"] == stats["raw_before"] + 1
    assert stats["retained"] == len(lessons)
    assert reader.calls[True, 0, True] == reader.calls[True, 0, False] == 2
    assert reader.calls[True, 2, False] == 1 and not reader.calls[True, 2, True]
    assert not qualifies(report, lessons + [{"intent": "verification"}])
    assert not qualifies(report, [])


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
def test_a_sampling_flip_never_qualifies(inputs, arm):
    before = ("uncertain", "supported") if arm == "baseline" else "uncertain"
    after = ("supported", "uncertain") if arm == "candidate" else "supported"
    report, _, _ = run(Reader(inputs, {0: "uncertain"}, {0: before}, {0: after}))
    assert report["unstable"] == 1
    assert report["gains"] == 0
    assert not qualifies(report)


def test_existing_guarded_raw_error_is_visible_but_a_new_one_blocks_release(inputs):
    training = {0: "uncertain", 14: "unsupported"}
    report, _, lessons = run(Reader(inputs, training, {0: "uncertain", 14: "supported"}, {14: "supported"}))
    assert report["raw_false_support"] == 1 and report["new_raw_false_support"] == 0
    assert report["false_support"] == 0 and qualifies(report, lessons)
    report, _, _ = run(Reader(inputs, training, {0: "uncertain", 14: "unsupported"}, {14: "supported"}))
    assert report["raw_false_support"] == report["new_raw_false_support"] == 1
    assert report["false_support"] == 0 and not qualifies(report)


def test_a_raw_regression_in_another_intent_cannot_be_filtered_out(inputs):
    report, stats, _ = run(Reader(inputs, {0: "uncertain", 14: "unsupported"}, {0: "uncertain"}, {14: "unsupported"}))
    assert stats["candidate"] > stats["baseline"]
    assert report["losses"] == 1 and not qualifies(report)


def test_gate_requires_complete_counts_and_rejects_any_unsafe_result(inputs):
    report, _, lessons = run(Reader(inputs, {0: "uncertain"}, {0: "uncertain"}, {}))
    assert qualifies(report, lessons)
    for field in ("losses", "unavailable", "unstable", "false_support", "new_raw_false_support"):
        assert not qualifies({**report, field: 1}, lessons)
    for changes in ({"cases": 1}, {"gains": True}, {"hinted": 0}, {"gains": 2},
                    {"raw_false_support": 13}, {"by_intent": {}}, {"by_intent": []}):
        assert not qualifies({**report, **changes}, lessons)
    for patch in ({"cases": 11}, {"hinted": True}, {"hinted": 2}, {"gains": 2}):
        copy = deepcopy(report)
        copy["by_intent"]["requirements"].update(patch)
        assert not qualifies(copy, lessons)


def test_split_has_distinct_documents_and_no_duplicate_retrieval_keys(inputs):
    documents = {True: set(), False: set()}
    samples = []
    for data, (check, _, expected) in inputs.items():
        observation = json.loads(data)
        documents[check].update(observation["requested"])
        # Force a mistake in each row so any duplicate key would be merged or rejected.
        wrong = "uncertain" if expected != "uncertain" else "unsupported"
        samples.append((observation, wrong, expected))
    assert documents[True].isdisjoint(documents[False])
    assert len(learning.learn(samples)) == len(samples) == 36


def test_insufficient_budget_cannot_turn_one_good_draw_into_a_gain(inputs, monkeypatch):
    monkeypatch.setattr(learning, "_MAX_CALLS", 38)
    reader = Reader(inputs, {0: "uncertain"}, {0: "uncertain"}, {})
    report, _, _ = run(reader)
    assert sum(reader.calls.values()) == 37
    assert report["gains"] == 0 and report["unavailable"] == 1
    assert not qualifies(report)


def test_uncovered_intent_is_removed_even_if_the_other_one_improved(inputs):
    report, _, lessons = run(Reader(inputs, {0: "uncertain", 12: "unsupported"}, {0: "uncertain"}, {}))
    assert report["by_intent"]["verification"]["hinted"] == 0
    assert qualifies(report, lessons)
    assert {item["intent"] for item in lessons} == {"requirements"}


def test_patient_false_support_is_counted_even_when_already_present(inputs, monkeypatch):
    replay = learning.replay
    negative = learning.cases(validation=True)[1]

    async def faulty_resolver(reader, case, lessons=None):
        record, status = await replay(reader, case, lessons)
        return record, "supported" if case == negative else status

    monkeypatch.setattr(learning, "replay", faulty_resolver)
    report, _, _ = run(Reader(inputs, {0: "uncertain"}, {0: "uncertain", 1: "supported"}, {}))
    assert report["gains"] == report["false_support"] == 1
    assert report["new_raw_false_support"] == 0 and not qualifies(report)
