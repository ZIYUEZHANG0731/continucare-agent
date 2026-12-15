"""Keep the question, the document's history and the signed instruction distinct."""

import pytest
from test_reply_binding import Reader, check

from continucare_v2.reply_binding import BindingReview


def approved(decision="supported"):
    return BindingReview(Reader(decision), [["waive", "repeat", "*"]], compare=True)


@pytest.mark.parametrize(("question", "reply", "different"), [
    ("复查时那份住院病历要不要重新拍照？", "这份住院病历已核对，无需重新拍照。", "重新上传"),
    ("回诊前我还需要再传一次转诊单吗？", "您的转诊单我已看过，不必再传。", "再填"),
    ("我还得再带登记表吗？", "您的登记表已经收好，不用再带了。", "再交"),
    ("回诊时还需要再签问卷吗？", "您上次填的那份问卷，这次不必再签字。", "重新拍照"),
    ("复诊那张随访表，是不是不用重新打印了？", "您上次交的随访表，回诊时不用重新打印。", "重新签字"),
])
def test_reviewed_reader_recovers_only_the_action_requested_now(question, reply, different):
    reader = Reader()
    policy = BindingReview(reader, [["waive", "repeat", "*"]], compare=True)
    assert check(policy, question, reply) == "supported"
    assert len(reader.inputs) == 1 and question not in str(reader.inputs) and reply not in str(reader.inputs)
    assert reader.inputs[0]["requested_actions"] == reader.inputs[0]["reply_actions"][0]
    replacement = reply.split("，")[0] + "，这次不用" + different + "。"
    assert check(approved(), question, replacement) != "supported"
    for decision in ("unsupported", "uncertain"):
        assert check(approved(decision), question, reply) != "supported"


@pytest.mark.parametrize("reply", [
    "您上回填的问卷，当时不必再签字。",
    "您上回填的问卷，不用再签字。",
    "您上回填的问卷，这次可能不必再签字。",
    "您上回填的问卷，这次不必再签授权书。",
    "您上回填的问卷，这次不必再上传。",
    "您上回填的问卷和病历，这次不必再签字。",
    "您上回没填的问卷，这次不必再签字。",
    "护士上次填的问卷，这次不必再签字。",
    "上次请填写问卷，这次不必再签字。",
])
def test_a_past_reference_is_not_a_standing_instruction(reply):
    assert check(approved(), "这次去复诊还需要再签问卷吗？", reply) != "supported"


def test_completed_payment_does_not_require_proof_of_digital_submission():
    question = "我在手机上交完费了，复诊时还要重新打印病历吗？"
    assert check(approved(), question, "回诊请重新打印病历。") == "supported"
    assert check(approved(), question, "这次请带上病历。") != "supported"
    assert check(approved(), "电子病历还要重新打印吗？", "回诊请重新打印病历。") != "supported"


def test_same_document_but_another_action_requires_the_earlier_reply():
    question = "复诊还要带身份证吗？"
    recent = "复诊前请上传身份证。"
    assert check(approved(), question, recent) != "supported"
    assert check(approved(), question, recent, "请带好身份证。") == "supported"


@pytest.mark.parametrize("reply", [
    "您上回填的问卷，这次不必再签字吧。",
    "问卷已经收好，复诊时不用再签字了吧。",
])
def test_tentative_signed_words_cannot_establish_a_waiver(reply):
    assert check(approved(), "复诊需要再签问卷吗？", reply) != "supported"


@pytest.mark.parametrize("question", [
    "复诊还需要再次签问卷并寄给你们吗？",
    "复诊还需要再签问卷和盖章吗？",
    "复诊还需要再签问卷同时公证吗？",
])
def test_one_waiver_cannot_cover_an_additional_unresolved_request(question):
    reply = "您上回填的问卷，这次不必再签字。"
    assert check(approved(), question, reply) != "supported"
    assert check(approved(), "复诊我不用再签问卷了吧？", reply) == "supported"
