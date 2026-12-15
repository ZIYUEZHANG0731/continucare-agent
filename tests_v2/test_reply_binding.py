"""Cross-clause recovery can only reuse the subject of one signed reply."""

import asyncio
from threading import BoundedSemaphore
from time import monotonic

import pytest

from continucare_v2.answer_resolution import assess
from continucare_v2.reply_binding import BindingReview, Example, induce


class Reader:
    def __init__(self, decision="supported"):
        self.decision = decision
        self.inputs = []

    def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
        self.inputs.append(observations)
        return {"decision": self.decision}


def check(reader, question, *replies, intent="requirements"):
    step = {"tool": "replies", "items": [{"text": t} for t in replies]}
    return asyncio.run(assess(question, step, reader, BoundedSemaphore(1), monotonic() + 3, intent=intent))["status"]


def test_learning_needs_distinct_documents_and_operations_and_respects_counterexamples():
    a = Example("identity", "carry", ("waive", "repeat", "plain"), True)
    b = Example("insurance", "submit", ("waive", "repeat", "form"), True)
    assert not induce([a, a, a])
    assert not induce([a, a._replace(subject="form")])
    assert not induce([a, b._replace(subject=a.subject)])
    assert induce([a, b]) == [["waive", "repeat", "*"]]
    assert not induce([a, b, b._replace(gain=False)])
    assert not induce([a, b, a._replace(subject="diary", gain=False)])


@pytest.mark.parametrize(("question", "reply"), [
    ("复诊那份转诊单我还要再交吗？", "转诊单，不必再交了。"),
    ("我复查时还要把随访卡再拍一遍吗？", "随访卡，不必重新拍了。"),
    ("复诊时就诊卡照片我还得补传吗？", "就诊卡照片清晰，无需再补传。"),
])
def test_unseen_subject_needs_both_a_reviewed_relation_and_model_support(question, reply):
    reader = Reader()
    rule = [["waive", "repeat", "*"]]
    assert check(reader, question, reply) != "supported"
    assert check(BindingReview(reader, rule), question, reply) == "supported"
    assert reader.inputs[0] == reader.inputs[1]
    assert question not in str(reader.inputs) and reply not in str(reader.inputs)
    for verdict in ("uncertain", "unsupported"):
        assert check(BindingReview(Reader(verdict), rule), question, reply) != "supported"


@pytest.mark.parametrize("replies", [
    ("转诊单。", "不必再交了。"),
    ("转诊单，不必重新拍了。",),
    ("转诊单或随访卡，不必再交了。",),
    ("转诊单，其他证明不用再交。",),
    ("转诊单，若已收到就不用再交了。",),
    ("转诊单上次不清楚，无需再交了。",),
    ("转诊单已撤销，不用再交了。",),
    ("转诊单，不必再交了。", "这次请补交转诊单。"),
    ("转诊单，护照不用再交了。",),
])
def test_never_transfer_across_subjects_actions_or_uncertainty(replies):
    reader = BindingReview(Reader(), [["waive", "repeat", "*"]])
    assert check(reader, "复诊时转诊单还要再交吗？", *replies) != "supported"


def test_receipt_alone_cannot_answer_a_request_to_repeat_an_action():
    question = "复诊时医保卡我还得补传吗？"
    assert check(Reader(), question, "医保卡已收到。", intent="verification") != "supported"
    assert check(Reader(), question, "这次医保卡请您补传。", intent="verification") == "supported"


@pytest.mark.parametrize(("question", "reply"), [
    ("身份证正面还需要补传吗？", "身份证背面，不用补传了。"),
    ("申请表第一页还需要补传吗？", "申请表第二页，不用补传了。"),
    ("身份证还需要补传吗？", "身份证，表不用补传了。"),
    ("身份证还需要补传吗？", "身份证只是举例，不用补传了。"),
    ("身份证需要上传吗？", "身份证，不用补传了。"),
    ("我补传的身份证你们现在能看清了吗？", "请上传身份证。"),
    ("我已经补传身份证了，还能看清吗？", "请上传身份证。"),
    ("申请表第一页需要补传吗？", "申请表第二页请补传。"),
    ("之前说需要补传身份证，现在能看到了吗？", "请上传身份证。"),
    ("需要补传身份证，我现在能查看结果吗？", "请上传身份证。"),
    ("明天还要重交转诊单吗？", "转诊单，今天不用重交了。"),
    ("身份证还需要当面补交吗？", "身份证，不用补传了。"),
    ("复诊要再上传委托书吗？", "委托书不必再次提交。"),
])
def test_binding_and_repeated_action_preserve_scope(question, reply):
    for reader in (Reader(), BindingReview(Reader(), [["waive", "repeat", "*"]])):
        assert check(reader, question, reply, intent="verification") != "supported"


def test_completed_repeat_is_still_a_receipt_or_approval_question():
    assert check(Reader(), "我重新上传身份证，你们收到没？", "身份证已收到。", intent="verification") == "supported"
    assert check(Reader(), "重新提交申请表审核通过了吗？", "申请表审核已通过。", intent="verification") == "supported"
    for intent in ("progress", "verification", "requirements"):
        assert check(BindingReview(Reader(), [["waive", "repeat", "*"]]), "我勾选的是补传身份证吗？",
                     "身份证，不用补传了。", intent=intent) != "supported"


@pytest.mark.parametrize(("question", "reply"), [
    ("回诊时我得把复诊卡装订起来吗？", "请您上传复诊卡。"),
    ("我需要把介绍信塑封好么？", "请把介绍信交到服务台。"),
])
def test_an_unrecognized_task_cannot_be_filled_by_an_unrelated_instruction(question, reply):
    assert check(Reader(), question, reply) != "supported"


@pytest.mark.parametrize(("question", "reply"), [
    ("下回复诊时还需要重新填写问卷吗？", "这张问卷，您不用重新填写了。"),
    ("我复诊时需要再带授权书吗？", "那份授权书，无需再带了。"),
    ("复诊我需要重新拍下就诊卡吗？", "我们核对了就诊卡。您不必重新拍了。"),
    ("复诊还要补交一次转诊单吗？", "关于转诊单，这回您无需重复提交。"),
    ("检查报告的照片我复诊前还要再传吗？", "检查报告照片已收到。您不用再传了。"),
    ("委托书原件我还需要再带吗？", "这回说的是委托书原件。无需再带了。"),
])
def test_subject_link_respects_discourse_and_honorifics(question, reply):
    assert check(BindingReview(Reader(), [["waive", "repeat", "*"]]), question, reply) == "supported"


@pytest.mark.parametrize("intent", ["requirements", "verification", "progress"])
@pytest.mark.parametrize("outcome", ["现在能看到了吗？", "我现在能查到结果吗？"])
def test_an_instruction_in_the_background_does_not_answer_an_outcome_question(intent, outcome):
    question = "上回说需要重新上传转诊单，" + outcome
    for reply in ("请上传转诊单。", "转诊单无需再传。"):
        assert check(Reader(), question, reply, intent=intent) != "supported"
        assert check(BindingReview(Reader(), [["waive", "repeat", "*"]]), question,
                     reply, intent=intent) != "supported"
