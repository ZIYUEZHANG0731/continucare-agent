"""Changing what has already happened must not change the current question."""

import asyncio
import time
from threading import BoundedSemaphore

import pytest
from test_timeline_workspace import Script

from continucare_v2.answer_resolution import assess


def review(question, reply, *, decision="supported", intent="requirements"):
    model = Script()
    model.choices = [{"decision": decision}]
    step = {"tool": "replies", "items": [{"text": reply}]}
    return asyncio.run(assess(question, step, model, BoundedSemaphore(1),
                             time.monotonic() + 3, intent=intent))


@pytest.mark.parametrize("document", ["随访卡", "转诊单", "病历"])
@pytest.mark.parametrize("background", ["我上传的{}，这次还得带吗？", "上回填过{}，这趟需要带吗？",
                                        "我已经提交了{}，复诊还用拿上吗？"])
def test_an_earlier_action_is_context_for_the_new_request(background, document):
    question = background.format(document)
    assert review(question, f"复诊请带上{document}。")["status"] == "supported"
    assert review(question, f"这次请提交{document}。")["status"] != "supported"


@pytest.mark.parametrize("question", [
    "需要上传随访卡，还要带去吗？", "随访卡需要填写吗，还得带吗？",
    "随访卡之前交过吗，这次还得带吗？",
])
def test_a_second_live_request_is_never_dropped(question):
    assert review(question, "请带上随访卡。")["status"] != "supported"


def test_coverage_is_bound_to_each_requested_item():
    question = "表格要填吗，病历要带吗？"
    assert review(question, "请填写表格，带上病历。")["status"] == "supported"
    assert review(question, "请带上表格，填写病历。")["status"] != "supported"


def test_scope_stops_at_a_new_subject_or_a_disagreement():
    for reply in ("随访卡，复诊请带来。", "随访卡，这次不用带。"):
        assert review("随访卡还要带吗？", reply)["status"] == "supported"
        assert review("随访卡还要带吗？", reply, decision="uncertain")["status"] == "uncertain"
    for reply in ("随访卡，复诊请带来病历。", "随访卡，能不能带得再确认。", "随访卡和病历，复诊请带来。"):
        assert review("随访卡还要带吗？", reply)["status"] != "supported"


def test_approval_and_receipt_are_different_answers():
    assert review("病历交过，收到没？", "病历已收到。", intent="verification")["status"] == "supported"
    assert review("病历交过，审核通过了吗？", "病历已收到。", intent="verification")["status"] != "supported"
    assert review("病历收到没？", "病历已上传成功。", intent="verification")["status"] != "supported"


@pytest.mark.parametrize(("question", "reply"), [
    ("身份证还带吗？", "身份证已收到，记得带上水杯。"),
    ("身份证还带吗？", "身份证已收到，护士给您带来。"),
    ("身份证还带吗？", "复诊请护士带来身份证。"),
    ("我上传过申请表，现在还要带吗？", "申请表已审核通过。"),
    ("我上传过申请表，现在还要带吗？", "申请表已上传成功。"),
    ("复诊要不要带身份证和医保卡，后者得是原件吗？", "请带医保卡原件。"),
    ("身份证和医保卡，后者通过了吗？", "医保卡已收齐。"),
    ("复诊要带身份证并上传申请表吗？", "请上传身份证并带申请表。"),
    ("复诊还要带原件吗？", "您上传的原件已收到。"),
])
def test_a_shared_word_or_wrong_actor_cannot_fill_a_gap(question, reply):
    assert review(question, reply)["status"] != "supported"


@pytest.mark.parametrize(("question", "reply"), [
    ("我提交过的申请表复诊还带吗？", "请带申请表。"),
    ("复诊要带身份证并上传申请表吗？", "请带身份证，请上传申请表。"),
    ("复诊要带身份证并上传申请表吗？", "请带身份证并上传申请表。"),
    ("复诊还要自己填申请表吗？", "申请表不用您填。"),
    ("病历是要上传还是带来？", "病历不必上传，带上就行。"),
])
def test_document_relations_are_preserved(question, reply):
    assert review(question, reply)["status"] == "supported"


@pytest.mark.parametrize("action", ["提交", "填写", "携带"])
def test_staff_still_deciding_the_actor_is_not_an_instruction(action):
    reply = f"这次表格由谁{action}还要再确认。先把表格带上。"
    assert review(f"表格是我{action}吗？", reply)["status"] == "uncertain"


@pytest.mark.parametrize("operation", ["签名", "签字", "打印"])
def test_a_form_has_distinct_operations(operation):
    assert review("需要填写申请表吗？", f"请{operation}申请表。")["status"] != "supported"
    assert review(f"需要{operation}申请表吗？", "请填写申请表。")["status"] != "supported"
    assert review(f"需要{operation}申请表吗？", f"请{operation}申请表。")["status"] == "supported"


def test_missing_subject_on_both_sides_does_not_confirm_completion():
    reply = "您那一轮复诊的清单材料已经全部收齐。"
    assert review("我隔壁那轮复诊，准备妥帖了没？", reply, intent="progress")["status"] != "supported"
