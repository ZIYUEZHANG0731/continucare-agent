"""Meaning-preserving changes to the local projection used by visit preparation."""

import json

import pytest

from continucare_v2.preparation_review import interpretation_input
from continucare_v2.preparation_semantics import (
    CONCEPTS,
    bind_reference,
    focus,
    project,
)
from continucare_v2.semantic_references import reference_names


def test_speaker_addressee_and_responsibility_are_distinguishable_on_the_wire():
    mine = project("这张表由我来填。")
    theirs = project("这张表由您来填。")
    delegated = project("这张表由您替我填。")
    assert mine != theirs != delegated
    assert "mine" in mine[0] and "addressee" in theirs[0]
    assert "for_someone" in delegated[0] and "by" in delegated[0]
    assert "responsible" in project("护士负责填写。")[0]


def test_past_background_format_and_sequence_survive_in_order():
    prior, request = project("我上传过的申请表，明天还要带纸质的吗？")
    assert prior == ["mine", "upload", "completed_action", "modifier", "form"]
    assert "carry" in request and "physical" in request
    assert project("登记表先填后交") != project("登记表填了就交")
    assert "object" in project("请把表格填写好。")[0]


@pytest.mark.parametrize("verb", ["带", "捎", "上传", "填", "提交"])
def test_spoken_alternatives_are_questions_not_refusals(verb):
    ask, = project(f"申请表{verb}不{verb}呀")
    refuse, = project(f"申请表不{verb}。")
    assert "question" in ask and "not" not in ask
    assert "not" in refuse
    assert set(ask) - {"question"} == set(refuse) - {"not"}


def test_compound_cues_win_over_their_single_character_prefix():
    reminder, = project("您别忘了把护照带上。")
    assert "request" in reminder and not {"not", "gap"} & set(reminder)
    assert "ready" in project("格式没问题。")[0]
    assert "not" not in project("申请表收到没？")[0]
    assert "not" in project("申请表没收到。")[0]


@pytest.mark.parametrize("pair", [("病历", "委托书"), ("医保卡", "登记表"), ("门诊本", "出院小结")])
@pytest.mark.parametrize(("pronoun", "index"), [("前者", 0), ("后者", 1)])
def test_only_the_selected_member_of_an_ordered_pair_is_requested(pair, pronoun, index):
    a, b = pair
    raw = f"复诊时{a}和{b}，{pronoun}还得带吗？"
    focused = focus(raw)
    assert reference_names(raw) == reference_names(pair[index])
    assert pair[1 - index] not in focused
    assert bind_reference(focused, []) == ""
    assert "carry" in project(focused)[-1]


@pytest.mark.parametrize("question", [
    "申请表和折页联，后者需要带吗？",
    "病历与病历，前者要带吗？",
    "报告和委托书，后者要交吗，前者又要带吗？",
    "出院记录、委托书、病历，后者需要填写吗？",
    "申请表，后者要带吗？",
    "申请表、报告，它带着就行吗？",
    "申请表，报告，它带着就行吗？",
])
def test_non_unique_reference_does_not_borrow_a_nearby_document(question):
    assert bind_reference(focus(question), [{"text": "请带上申请表、报告和病历。"}]) is None


def test_a_single_subject_survives_a_parenthesis_but_a_new_item_breaks_it():
    assert bind_reference("报告，我已经拿到了，它要给大夫看吗？", []) == ""
    assert bind_reference("报告，我还有一份资料，它要给大夫看吗？", []) is None


def test_unknown_content_has_only_one_boundary_and_cannot_add_a_model_token():
    subject = "我合成甲乙丙000999🌐已提交申请表"
    projected = project(subject)
    assert projected == project("我合成丁壬己戊已提交申请表")
    assert "unknown" in projected[0]
    assert all(set(row) <= CONCEPTS for row in projected)
    assert not any(c in json.dumps(projected) for c in ("000999", "甲", "🌐"))
    assert project("合成境外编号000999🌐") == []


def test_new_local_name_can_be_routed_without_exporting_the_literal():
    text = "那张蓝色核销联呢？"
    assert reference_names(text) == ["specific_document"]
    clauses = interpretation_input(text, recognized=False)
    assert clauses and all(set(row) <= CONCEPTS for row in clauses)
    assert "核销" not in json.dumps(clauses, ensure_ascii=False)
    assert bind_reference(text, [{"text": "请带上红色核销联。"}]) is None
    assert bind_reference(text, [{"text": "请带上蓝色核销联。"}]) == "蓝色核销联"


def test_grammar_markers_do_not_split_longer_meanings():
    assert "unknown" not in project("请您再问。")[0]
    assert "unclear" in project("请您再问。")[0]
    assert "also" in project("病历再加申请表。")[0]
    assert "staff" in project("我院负责填写。")[0]
    assert "completed_action" not in project("别忘了上传。")[0]
    assert "other_person" not in project("还有其他的要交吗？")[0]


@pytest.mark.parametrize("subject", ["我父亲", "我母亲", "她", "他"])
def test_someone_elses_request_does_not_leave_the_local_router(subject):
    assert not interpretation_input(f"{subject}的病历还需要带吗？", recognized=True)


@pytest.mark.parametrize("subject", ["委托书和回单", "病历和病历", "报告和小蓝联"])
def test_ambiguity_in_a_partly_recognized_pair_is_retained(subject):
    assert bind_reference(f"{subject}，它要带吗？", []) is None
