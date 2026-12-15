"""Changing what has already happened must not change the current question."""

import asyncio
import time
from threading import BoundedSemaphore

import pytest
from test_reply_recovery import OLDER, earlier, patient_case
from test_reply_recovery import review as patient_review
from test_timeline_workspace import Script

from continucare_v2.answer_resolution import assess
from continucare_v2.preparation_semantics import project
from continucare_v2.reply_recovery import can_expand


def review(question, reply, *older, decision="supported", intent="requirements", evidence=None):
    model = Script()
    model.choices = [{"decision": decision}]
    step = {"tool": "replies", "items": [{"text": text} for text in (reply, *older)]}
    return asyncio.run(assess(question, step, model, BoundedSemaphore(1),
                             time.monotonic() + 3, intent=intent, evidence=evidence))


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


@pytest.mark.parametrize("notices", [
    ("门诊楼的东侧有无障碍通道。", "导诊台旁边设有等候座椅。"),
    ("候诊厅西侧有无障碍卫生间。", "等候室位于二楼。"),
    ("门口的等候区设在右边。", "无障碍车位在北门。"),
    ("抵达等候区后请在旁边就坐。", "无障碍通道在一楼，不过等候室在二楼。"),
    ("门诊停车场还没恢复开放。", "寄存服务能不能搬到门诊楼，目前还在等答复。"),
    ("地下车库暂时无法使用。", "门诊大厅的饮水机能否继续使用，还在等确认。"),
])
def test_facilities_do_not_prevent_a_scoped_earlier_lookup(tmp_path, notices):
    with patient_case(tmp_path, (OLDER, *notices)) as (patient, path, reader, _):
        first = patient_review(patient, path)
        ticket = earlier(first)
        assert ticket and OLDER not in str(first)
        plan = patient_review(patient, path, ticket=ticket)
        extra, = [s for s in plan["steps"] if s["tool"] == "earlier"]
        assert extra["resolution"]["status"] == "supported"
        assert [item["text"] for item in extra["items"]] == [OLDER]
        assert all(text not in str(reader.calls) for text in notices + (OLDER,))


@pytest.mark.parametrize("notice", [
    "门诊停车场还没恢复开放。", "寄存服务能不能搬到门诊楼，目前还在等答复。",
    "院内班车尚未恢复运行。", "一楼的哺乳室何时开放仍待确认。", "地下车库暂时无法使用。",
    "门诊区的电梯是否恢复使用，还在核实。", "轮椅租借处的开放时间暂未确定。",
    "门诊停车场暂时不开放，院内班车尚未恢复。二楼电梯还在检修。",
    "门诊楼一楼的轮椅借用处还没恢复服务。", "停车场明天会不会开放，还没有答复。",
])
def test_only_the_facility_status_is_pending_on_the_same_page(notice):
    evidence = {}
    question = "护照需要带吗？"
    assert review(question, notice, OLDER, evidence=evidence)["status"] == "supported"
    assert evidence["replies"][0] == [{"topics": [], "signals": [], "concepts": ["logistics"]}]
    assert review(question, notice)["status"] != "supported"


@pytest.mark.parametrize("notice", [
    "无障碍通道旁请等待新通知。", "请等候核实后再决定。", "等候区旁暂时无定论。",
    "之前的要求已调整。", "原要求改成线上。", "原通知撤回。", "如果条件允许再办理。",
    "等候室在楼上，原通知已撤回。", "无障碍卫生间在二楼，之前那条别照做了。",
    "等候座椅旁的工作人员会通知您，之前的决定尚待确认。",
    "请等候室内人员确认后再办。", "等候区在一楼，要求有变。", "请按新要求办理。",
    "原来的要求改为带身份证。", "无障碍通道在东边，复诊不用带护照。",
    "门诊停车场还没开放，暂时别办。", "门诊停车场还没开放，原通知已撤回。",
    "寄存服务能否搬到门诊楼，请等答复。", "寄存处的那份是否还要带，正在确认。",
    "二楼的材料领取窗口还没开放。", "如果门诊停车场尚未开放。", "寄存处旁暂时无法办理。",
    "寄存服务能不能搬到门诊楼，目前还在等答复。原要求已取消。",
    "寄存服务能不能搬到门诊楼。这一项还在等答复。", "门诊楼还在等答复。",
    "门诊停车场尚未开放，家属的申请也在等答复。", "核对地点是否搬到门诊楼尚未确认。",
    "停车场目前无法使用，护照不用带。", "电梯尚未开放，之前的指引有变。",
    "入口还没开放。", "上传通道尚未恢复。", "停车场能否开放。正在等回复。",
    "门诊停车场还没开放，正在等通知。", "二楼电梯还没恢复运行，请等候补办通知。",
])
def test_real_deferrals_still_block_both_pages(notice):
    evidence = {}
    question = "护照需要带吗？"
    result = review(question, notice, "复诊请带医保卡。", decision="unsupported", evidence=evidence)
    assert not can_expand(result, evidence)
    assert review(question, notice, OLDER)["status"] != "supported"


@pytest.mark.parametrize("item,other", [
    ("护照", "身份证"), ("外院检查报告", "本院检查报告"), ("门诊卡", "随访卡"),
    ("住院结算单", "门诊结算单"),
])
def test_carrying_directions_preserve_specific_document_names(item, other):
    question = f"复诊时我还得揣着{item}去吗？"
    assert "carry" in project(question)[0]
    assert review(question, f"请带上{item}。")["status"] == "supported"
    assert review(question, f"请带上{other}。")["status"] != "supported"
    assert review(question, f"请上传{item}。")["status"] != "supported"


@pytest.mark.parametrize("notice", [
    "二楼没有自动售货机。", "地下一层的直梯不在西门旁边。", "餐厅不在三楼，在四楼。",
    "综合楼的接驳车发车时间尚未确定。", "母婴室的开放时间还没定。",
    "东门扶梯还在检修，恢复时间尚未确认。", "本周食堂几点营业，还不确定。",
])
def test_facility_location_and_schedule_do_not_displace_a_signed_request(notice):
    assert review("护照需要带吗？", notice, OLDER)["status"] == "supported"


@pytest.mark.parametrize("notice", [
    "二楼没有打印申请表的机器。", "餐厅在三楼，之前那份不用交。", "东门扶梯还在检修，别照原来的做了。",
    "本周餐厅何时营业，这份是否还用带还没定。", "接驳车的发车时间未定，您的准备要求稍后再发。",
])
def test_a_place_does_not_override_a_changed_or_unclear_request(notice):
    assert review("护照需要带吗？", notice, OLDER)["status"] != "supported"


@pytest.mark.parametrize("subject,distractor", [("足底压力图", "眼底图"), ("睡眠记录", "运动记录")])
def test_unfamiliar_documents_share_no_topic_by_suffix_alone(subject, distractor):
    question = f"我复诊时还得带那份{subject}吗？"
    assert review(question, f"请带上{subject}。")["status"] == "supported"
    assert review(question, f"请带上{distractor}。")["status"] != "supported"
