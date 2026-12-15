"""Repeated paperwork actions retain both the repetition and the particular task."""

import pytest
from test_preparation_semantics import case, query

from continucare_v2.preparation_semantics import project


@pytest.mark.parametrize(("verb", "action"), [("传", "upload"), ("发", "upload"), ("交", "supply"), ("拍", "capture")])
def test_repeated_action_survives_projection_and_a_not_a_questions(verb, action):
    short = "重" + verb
    assert project(short) == project("重新" + verb) == [["redo", action]]
    for particle in ("不", "没"):
        assert project(short + particle + short) == [["redo", action, "question"]]


def test_unspecified_repetition_does_not_imply_an_operation():
    assert project("重来") == project("重新") == project("补") == [["redo"]]
    assert project("重发不重传") == [["redo", "upload", "not", "redo", "upload"]]


@pytest.mark.parametrize(("asked", "waived", "covered"), [
    ("重拍", "重交", False),
    ("重传", "重拍", False),
    ("重交", "重拍", False),
    ("重发", "重传", True),
    ("重拍", "重新拍", True),
])
def test_patient_cannot_use_a_waiver_for_another_action(tmp_path, asked, waived, covered):
    signed = f"社保卡不必{waived}。"
    with case(tmp_path, signed, intent="verification", decision="supported") as (patient, path, _, planner):
        planner.choices = ["previous", "agenda", "replies", "finish"]
        result = query(patient, path, f"社保卡我还要{asked}吗？").raise_for_status().json()["preparation"]
        step = next(s for s in result["steps"] if s["tool"] == "replies")
        assert step["items"][0]["text"] == signed
        assert step["resolution"]["mode"] == "model"
        assert (step["resolution"]["status"] == "supported") is covered


def test_frequency_after_repeated_action_does_not_rename_a_document():
    from continucare_v2.semantic_references import reference_scope

    scope = reference_scope("回诊时需要重交一次出院记录吗？")
    assert scope.requested == {"discharge"}
    assert scope.topics("出院记录需要上传") == scope.requested
