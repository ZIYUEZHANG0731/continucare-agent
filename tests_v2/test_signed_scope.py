"""An optimistic first judgment cannot erase time or an opposing clause."""

import pytest
from test_reply_binding import Reader, check


@pytest.mark.parametrize(("question", "reply"), [
    ("明天我还要带缴费单据吗？", "上次复诊，您带来了缴费单据。"),
    ("明天我还要带医保卡吗？", "之前，您带来过医保卡。"),
    ("下次去还用带就诊卡吗？", "上回就诊，您带上了就诊卡。"),
])
def test_past_topic_applies_to_the_next_action(question, reply):
    assert check(Reader(), question, reply) == "unsupported"


@pytest.mark.parametrize(("question", "reply"), [
    ("这次我要再上传转诊单吗？", "请您上传转诊单，另一份通知却说不用上传。"),
    ("明天还得带上身份证吗？", "医生要求带上身份证，但通知说您不必携带。"),
])
def test_opposing_instruction_without_repeated_subject_can_veto_an_answer(question, reply):
    assert check(Reader(), question, reply) == "uncertain"


@pytest.mark.parametrize(("question", "reply"), [
    ("下周复诊还用带就诊卡吗？", "上次复诊，您带来了就诊卡。这次请带上就诊卡。"),
    ("这次还要带上身份证吗？", "请带上身份证，但不必上传。"),
    ("还要带转诊单吗？", "请带上转诊单，但不用带上病历本。"),
    ("还要上传申请表吗？", "请提交申请表。"),
])
def test_separate_visit_or_action_is_not_a_conflict(question, reply):
    assert check(Reader(), question, reply) == "supported"
