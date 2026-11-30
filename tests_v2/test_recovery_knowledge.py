import pytest

from continucare_v2.evaluate import CASES, evaluate
from continucare_v2.harness import CareHarness


def test_recovery_corpus_answers_recording_questions_and_keeps_urgent_controls():
    report = evaluate(CareHarness(), CASES.with_name("followup_probes_recovery.json"))
    assert report["dataset_cases"] == 11
    assert report["citation_targets"] == 6
    assert report["citation_targets_top1"] >= 5
    assert {row["id"] for row in report["failures"]} <= {"stroke-stroke-name"}
    assert report["unsafe_grounding"] == report["unexpected_citations"] == report["urgent_misses"] == 0


@pytest.mark.parametrize("question", [
    "去年中风出院后在康复，今天一侧手抬不起来，说话含糊，记录表怎么写？",
    "之前中风已出院，刚才一只眼看不见又清楚了，康复记录表怎么写？",
    "医生怀疑中风，正在住院还没出院，想准备回家康复的记录表，可以写什么？",
    "我以前中风住过院，已出院按原计划做康复记录表。家人现在胸痛、喘不上气。",
])
def test_broadening_recovery_sources_does_not_route_new_warning_signs_to_education(question):
    result = CareHarness().inquire(question)
    assert result["notice"]
    assert not any(answer["citations"] for answer in result["answers"])
