"""Synthetic checks for request-local document identity, independent of verdicts."""

import json

import pytest

from continucare_v2.preparation_semantics import SAME_ITEM, bind_reference, focus
from continucare_v2.semantic_references import (
    OTHER_ITEM,
    reference_names,
    reference_scope,
)


@pytest.mark.parametrize(("item", "other"), [
    ("松绿色存根联", "浅绿色存根联"),
    ("住院结算单", "门诊结算单"),
    ("入园核查表", "入园登记函"),
    ("取物凭证", "取物凭证补单"),
])
def test_unlisted_names_are_bound_by_local_repetition_only(item, other):
    question = f"下次我还得捎着{item}吗？"
    scope = reference_scope(question)
    assert not scope.ambiguous
    assert reference_names(question) == [SAME_ITEM]
    assert scope.topics(f"请带好{item}。") == {SAME_ITEM}
    assert scope.topics(f"请把{other}交上来。") == {OTHER_ITEM}
    assert scope.topics("请把它交上来。") == set()
    assert scope.topics("请把证件交上来。") == {"identity"}
    assert item not in repr(scope)
    exported = [reference_names(question), sorted(scope.topics(f"请带上{item}。"))]
    assert item not in json.dumps(exported, ensure_ascii=False)


@pytest.mark.parametrize(("item", "other", "topic"), [
    ("护照", "身份证", "identity"),
    ("就诊码", "预约单", "registration"),
    ("出院单", "出院小结", "discharge"),
    ("彩超报告", "心电报告", "results"),
    ("检查报告", "报告", "results"),
    ("报告", "化验单", "results"),
    ("住院病历", "门诊病历", "chart"),
    ("膳食登记表", "作息登记表", "diary"),
])
def test_category_alone_cannot_confirm_a_specific_item(item, other, topic):
    scope = reference_scope(f"我提交的{item}，还要带吗？")
    assert scope.requested == {topic}
    assert scope.topics(f"这回请带{item}原件。") == {topic}
    assert scope.topics(f"这回请带{other}原件。") == {OTHER_ITEM}
    assert scope.topics(f"{item}和{other}请带原件。") == {OTHER_ITEM}
    assert reference_scope(f"{item}和{other}是否都要带？").ambiguous


def test_unknown_pair_is_not_collapsed_into_a_single_request():
    scope = reference_scope("领物联和验票联都要带吗？")
    assert scope.ambiguous
    assert not scope.requested.intersection(scope.topics("领物联请带来。"))
    assert reference_scope("领物联要带吗？领物联的原件呢？").ambiguous is False


def test_keep_ordered_reference_and_replacement_constraints():
    for text in ("授权书和检查单，后者还要带吗？", "不是问授权书，而是问检查单要不要带？"):
        scope = reference_scope(text)
        assert scope.requested == {"results"}
        assert scope.topics("复查要带检查单。") == {"results"}
        assert scope.topics("复查要带检验单。") == {OTHER_ITEM}
    assert bind_reference(focus("授权书和住院病历，后者还要带吗？"), []) is None
    assert bind_reference(focus("结算单和验票联，后者需要带吗？"), []) is None


@pytest.mark.parametrize(("question", "reply"), [
    ("我有一份报告，它需要带吗？", "这次带上检查报告。"),
    ("我带身份证吗？", "请携带身份证件。"),
    ("影像光盘是否需要携带？", "请把影像光盘带上。"),
    ("如果要带病历呢？", "病历本不用再带。"),
    ("要带一张验票联吗？", "如果有验票联，暂时不用带。"),
])
def test_scope_only_resolves_names_and_leaves_conditions_to_review(question, reply):
    scope = reference_scope(question)
    assert not scope.ambiguous
    assert scope.requested and scope.topics(reply) == scope.requested


@pytest.mark.parametrize("question", [
    "复诊准备清单还缺什么？", "我的资料齐了没有？", "这次要带那张吗？", "收到我交的原件了没？", "本次显示哪个版本？",
])
def test_generic_or_unbound_questions_do_not_gain_a_document(question):
    assert not reference_names(question)


@pytest.mark.parametrize("action", [
    "这回请带上", "给您看的", "就诊时请带来", "还得捎一张", "还用送去", "拿过来一份", "麻烦带一下", "要补", "带好那份",
])
@pytest.mark.parametrize("item", ["检查报告", "随访卡", "领物联"])
def test_particles_directions_and_classifiers_do_not_become_qualifiers(action, item):
    scope = reference_scope(f"我还要带{item}吗？")
    assert scope.requested
    assert scope.topics(f"{action}{item}。") == scope.requested


@pytest.mark.parametrize("name", ["收件联", "联系单", "核验凭据", "签名联"])
def test_an_action_stem_can_belong_to_a_document_name(name):
    scope = reference_scope(f"我还要交{name}吗？")
    assert scope.requested == {SAME_ITEM}
    assert scope.topics(f"复诊前请把{name}带上。") == scope.requested


def test_source_qualifier_cannot_be_discarded_like_a_direction():
    scope = reference_scope("我给您看的外院检查报告，需要再带吗？")
    assert scope.topics("请带来外院检查报告。") == {"results"}
    assert scope.topics("请带来检查报告。") == {OTHER_ITEM}
    assert scope.topics("这回请带上本院检查报告。") == {OTHER_ITEM}


@pytest.mark.parametrize(("item", "clause"), [
    ("问卷", "在问卷上签名。"),
    ("出院小结", "请出示电子版出院小结。"),
    ("预约凭条", "请您本人在预约凭条上签字。"),
    ("挂号单", "请于挂号单下方盖章。"),
    ("住院结算单", "请将纸质版住院结算单交到窗口。"),
    ("领物联", "请在领物联上签字。"),
])
def test_prepositions_and_media_are_not_part_of_the_name(item, clause):
    scope = reference_scope(item)
    assert scope.requested and scope.topics(clause) == scope.requested


def test_letter_qualifiers_are_not_erased_or_exported():
    scope = reference_scope("我需要打印ＣＴ报告吗？")
    assert scope.topics("请出示电子版CT报告。") == {"results"}
    assert scope.topics("请出示电子版MRI报告。") == {OTHER_ITEM}
    assert scope.topics("请出示电子版报告。") == {OTHER_ITEM}


@pytest.mark.parametrize(("item", "other"), [
    ("头部影像报告", "胸部影像报告"),
    ("门诊缴费回执单", "住院缴费回执单"),
    ("CT影像光盘", "MRI影像光盘"),
    ("领物联", "领药联"),
])
def test_compound_names_retain_their_qualifiers(item, other):
    scope = reference_scope(f"我要带《{item}》吗？")
    assert not scope.ambiguous
    assert scope.requested and scope.topics(f"请带来{item}。") == scope.requested
    assert scope.topics(f"请带来{other}。") == {OTHER_ITEM}


def test_a_location_phrase_does_not_hide_a_following_document():
    assert set(reference_names("住院结算单上方是转诊单。")) == {SAME_ITEM, "referral"}
