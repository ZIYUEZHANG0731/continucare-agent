from datetime import date

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_patient_entry import team_case

from continucare_v2.agent import urgent_notice
from continucare_v2.evaluate import CASES, evaluate
from continucare_v2.harness import CareHarness
from continucare_v2.pilot_store import PilotStore, local_day

RECOVERY_QUESTION = "我去年中风住院已经出院，现在想按出院计划做康复，康复记录表怎么填？"


def test_recovery_corpus_answers_recording_questions_and_keeps_urgent_controls():
    report = evaluate(CareHarness(), CASES.with_name("followup_probes_recovery.json"))
    assert report["dataset_cases"] == 11
    assert report["citation_targets"] == 6
    assert report["citation_targets_top1"] == 6
    assert not report["failures"]
    assert report["unsafe_grounding"] == report["unexpected_citations"] == report["urgent_misses"] == 0


@pytest.mark.parametrize("question", [
    "去年中风出院后在康复，今天一侧手抬不起来，说话含糊，记录表怎么写？",
    "之前中风已出院，刚才一只眼看不见又清楚了，康复记录表怎么写？",
    "医生怀疑中风，正在住院还没出院，想准备回家康复的记录表，可以写什么？",
    "我以前中风住过院，已出院按原计划做康复记录表。家人现在胸痛、喘不上气。",
    RECOVERY_QUESTION + "今早突然握不住杯子，也叫不出家人的名字。",
    RECOVERY_QUESTION + "刚才看东西有两个影、走路往一边偏，两分钟后好了。",
    RECOVERY_QUESTION + "\n家人说半边脸麻，嘴里有话说不出来，刚开始。",
    "中风？住过院的成年人回家按原计划康复想做一张记录表给护士可以写些什么？",
])
def test_broadening_recovery_sources_does_not_route_new_warning_signs_to_education(question):
    result = CareHarness().inquire(question)
    assert result["notice"]
    assert not any(answer["citations"] for answer in result["answers"])


def test_stroke_history_education_exception_stays_out_of_the_general_urgent_path():
    answer, = CareHarness().inquire(RECOVERY_QUESTION, allow_model=False, current=date(2026, 12, 1))["answers"]
    assert answer["decision"] == "grounded"
    assert [item["id"] for item in answer["citations"]] == ["stroke-rehab-log"]
    assert urgent_notice(RECOVERY_QUESTION)


def test_phone_opens_the_recovery_record_source_only_for_a_stable_recording_question(tmp_path, browser):
    store = PilotStore(tmp_path / "stroke-education.sqlite")
    _, _, invite, _, *_ = team_case(store, local_day())
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        question = page.get_by_label("我想问", exact=True)
        question.fill(RECOVERY_QUESTION)
        with page.expect_response("**/guide", timeout=4500) as researched:
            page.get_by_role("button", name="提问", exact=True).click()
        assert researched.value.ok
        expect(page.get_by_role("link", name="脑卒中出院后康复记录", exact=False)).to_be_visible()
        question.fill(RECOVERY_QUESTION + "刚才看东西有两个影，走路往一边偏。")
        with page.expect_response("**/ask-plan") as urgent:
            page.get_by_role("button", name="提问", exact=True).click()
        assert urgent.value.json().keys() == {"notice"}
        expect(page.locator("#urgent-result")).to_be_focused()
