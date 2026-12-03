from uuid import uuid4

import pytest
from test_ward_question_scope import ward as ward  # noqa: PLC0414 — shared staffed ward fixture

from continucare_v2 import ward_handoff_skill as skill
from continucare_v2.store import WorkflowError


def test_feedback_only_routes_unrecognized_read_intents_in_a_bound_case(ward, monkeypatch):
    ask, visit, _, _ = ward
    predictions = []

    def infer(question):
        predictions.append(question)
        return ["candidates"]

    monkeypatch.setattr(skill, "predict_evidence_intents", infer)
    question = "这份回访还有积压，空岗补位排得进吗？"
    response = ask(question, visit)
    assert response["intent_source"] == "verified_feedback" and response["routing_version"]
    assert response["tools"] == ["shift_window"] and response["scope"]["visit"] == visit
    assert response["status"] == "no_record"
    assert predictions == [question]
    for text, selected in ((question, ""), ("这份回访的床位是靠窗那位吗？", visit),
                           ("这份回访空岗补位，接手人的名字是什么？", visit),
                           ("这份回访还有积压，空岗补位是给马明的吗？", visit),
                           ("这份回访还有积压，空岗补位上岗健康怎么查？", visit),
                           ("这份回访还有积压，空岗补位请先打给护士行吗？", visit),
                           ("这份回访我想问用药，是不是可以补位？", visit),
                           ("这份回访，空岗补位吗？另外帮我办一下。", visit)):
        reply = ask(text, selected)
        assert reply["status"] in ("clarify", "partial") and not reply["tools"] and not reply["facts"], text
    assert not ask(question, visit, route="legacy")["tools"]
    assert "intent_source" not in ask("所选病例的交班原件列一下。", visit)
    assert predictions == [question]


def test_inferred_intent_cannot_read_for_an_unknown_selected_visit(ward, monkeypatch):
    ask, _, _, _ = ward
    monkeypatch.setattr(skill, "predict_evidence_intents", lambda _: ["candidates"])
    monkeypatch.setattr(skill, "read_shift_window", lambda *args, **kwargs: pytest.fail("unverified case reached the queue"))
    with pytest.raises(WorkflowError) as error:
        ask("这份回访还有积压，空岗补位排得进吗？", uuid4().hex)
    assert error.value.status == 404
