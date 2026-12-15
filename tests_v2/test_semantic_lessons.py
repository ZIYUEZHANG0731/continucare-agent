"""Lessons are derived only from labeled synthetic mistakes, never from live requests."""

import json
from copy import deepcopy

import pytest

from continucare_v2.semantic_lessons import examples, learn, validate_lessons


def receipt(document="insurance", *, approved=False):
    return {
        "intent": "verification",
        "document_match": "full",
        "requested": [document],
        "question": [[document, "approval", "question"]],
        "replies": [[{
            "concepts": [document, "approval", "accepted"] if approved else [document, "received"],
            "topics": [document],
            "signals": ["complete"] if approved else ["ack"],
        }]],
    }


def training():
    return [(receipt(), "supported", "unsupported"), (receipt(approved=True), "supported", "supported")]


def test_transfer_to_a_new_item_and_phrasing_with_a_correct_counterexample():
    samples = training()
    saved = deepcopy(samples)
    lessons = learn(iter(samples))
    assert samples == saved
    assert "insurance" not in json.dumps(lessons)
    loaded = json.loads(json.dumps(lessons))
    validate_lessons(loaded)

    query = receipt("payment")
    query["question"] = [["mine", "current", "payment"], ["still", "approval", "question"]]
    query["replies"][0][0]["concepts"] = ["staff", "received", "payment"]
    hints = examples(loaded, query)
    assert [h["decision"] for h in hints] == ["unsupported", "supported"]
    assert all(h["requested"] == h["replies"][0][0]["topics"] == ["item1"] for h in hints)
    assert "payment" not in json.dumps(hints)
    assert all(set(h) == set(query) | {"decision"} for h in hints)
    hints[0]["question"].clear()
    assert lessons == loaded
    assert examples(loaded, receipt("chart", approved=True)) == []


def test_same_topic_alone_cannot_activate_a_lesson():
    query = receipt("payment")
    query["question"] = [["payment", "received", "question"]]
    query["replies"][0][0].update(concepts=["payment", "upload", "done"], signals=["complete"])
    assert examples(learn(training()), query) == []
    assert examples(learn(training()), {**receipt(), "intent": "progress"}) == []
    assert learn([training()[1]]) == []


def test_aliases_preserve_which_document_is_answered_and_the_order_of_actions():
    case = receipt()
    case["question"] = [["insurance", "upload", "payment", "approval"]]
    case["requested"] = ["payment", "insurance"]
    case["document_match"] = "partial"
    bank = learn([(case, "supported", "uncertain")])
    assert bank[0]["question"] == [["item1", "upload", "item2", "approval"]]
    assert bank[0]["replies"][0][0]["topics"] == ["item1"]
    assert examples(bank, case)[0]["decision"] == "uncertain"
    assert not examples(bank, receipt())


def test_duplicates_cannot_vote_and_contradictory_labels_are_excluded():
    wrong, control = training()
    repeated = (receipt("payment"), "uncertain", "unsupported")
    assert learn([wrong, control]) == learn([repeated, control, wrong] * 2)
    contradiction = (receipt("chart"), "supported", "supported")
    assert learn([wrong, control, contradiction]) == []
    with pytest.raises(ValueError):
        validate_lessons(learn([wrong]) * 2)


@pytest.mark.parametrize("edit", [
    lambda case: case.update(raw="free text"),
    lambda case: case.update(question=[["free text"]]),
    lambda case: case.update(replies=[[{"concepts": [], "topics": [], "signals": [], "text": "free text"}]]),
    lambda case: case["replies"][0][0].update(topics=["free text"]),
    lambda case: case["replies"][0][0].update(signals=["free text"]),
    lambda case: case.update(requested=["free text"]),
    lambda case: case.update(intent="free text"),
    lambda case: case.update(document_match="partial"),
    lambda case: case.update(question=[["carry"]] * 1000),
    lambda case: case.update(replies=[[None]]),
])
def test_reject_free_text_and_malformed_records_before_training_or_use(edit):
    sample = receipt()
    edit(sample)
    with pytest.raises(ValueError):
        learn([(sample, "uncertain", "supported")])
    bank = learn(training())
    edit(bank[0])
    with pytest.raises(ValueError):
        validate_lessons(bank)
    with pytest.raises(ValueError):
        examples(bank, receipt())


def test_labels_and_learned_examples_are_closed():
    for pair in (("err", "uncertain"), ("uncertain", "yes")):
        with pytest.raises(ValueError):
            learn([(receipt(), *pair)])
    for patch in ({"requested": ["insurance"]}, {"decision": "wrong"}, {"mistake": 1}, {"mistake": False}):
        bank = learn(training()[:1])
        bank[0].update(patch)
        with pytest.raises(ValueError):
            validate_lessons(bank)


def test_near_tie_between_labels_abstains_even_when_both_are_errors():
    left, right = receipt("chart"), receipt("followup")
    left["replies"][0][0]["concepts"].append("done")
    right["replies"][0][0]["concepts"].append("gap")
    samples = [(left, "supported", "uncertain"), (right, "supported", "unsupported")]
    bank = learn(samples)
    assert bank == learn(reversed(samples))
    assert not examples(bank, receipt())
    assert examples(bank, left)[0]["decision"] == "uncertain"
    assert examples(bank, right)[0]["decision"] == "unsupported"


def test_matching_a_long_question_does_not_replace_the_evidence():
    wrong = receipt()
    wrong["question"] = [["visit", "mine", "insurance", "copy", "upload", "approval", "review", "done"]]
    bank = learn([(wrong, "supported", "unsupported")])
    other = deepcopy(wrong)
    other["replies"][0][0].update(concepts=["accepted"], signals=["complete"])
    assert not examples(bank, other)


def test_can_contrast_the_same_reply_against_two_different_requests():
    wrong = receipt()
    control = receipt("form")
    control["question"] = [["form", "received", "question"]]
    bank = learn([(wrong, "supported", "unsupported"), (control, "supported", "supported")])
    result = examples(bank, receipt("imaging"))
    assert [hint["decision"] for hint in result] == ["unsupported", "supported"]
    assert result[0]["replies"] == result[1]["replies"]
    assert result[0]["question"] != result[1]["question"]


def test_new_generic_document_can_transfer_without_a_concrete_category():
    case = receipt("specific_document")
    case["question"] = [["demonstrative", "approval"]]
    case["replies"][0][0]["concepts"] = ["received"]
    bank = learn([(case, "supported", "unsupported")])
    assert "specific_document" not in json.dumps(bank)
    assert examples(bank, case)[0]["requested"] == ["item1"]


def operation(document, question, reply):
    return {"intent": "requirements", "requested": [document], "document_match": "full",
            "question": question, "replies": [[{"topics": [document], "signals": ["bring"], "concepts": reply}]]}


def test_an_action_mismatch_transfers_across_word_order_and_objects():
    wrong = operation("referral", [["current", "referral", "responsible", "fill", "question"]],
                      ["request", "carry", "referral"])
    control = operation("referral", wrong["question"], ["request", "fill", "referral"])
    bank = learn([(wrong, "supported", "unsupported"), (control, "supported", "supported")])
    query = operation("chart", [["mine", "fill", "question"], ["or", "staff", "fill", "chart"]],
                      ["chart", "request", "supply", "recipient", "staff"])
    assert [hint["decision"] for hint in examples(bank, query)] == ["unsupported", "supported"]
    for key in ("not", "condition", "none_needed"):
        reply = deepcopy(query)
        reply["replies"][0][0]["concepts"].insert(1, key)
        assert not examples(bank, reply)
    # Switching the current request or supplying a second instruction breaks the analogy.
    query["question"] = [["mine", "supply", "chart", "question"]]
    assert not examples(bank, query)
