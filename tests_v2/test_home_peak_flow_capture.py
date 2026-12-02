from datetime import date, timedelta

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_patient_entry import team_case

from continucare_v2.harness import CareHarness
from continucare_v2.pilot_store import PilotStore, local_day

CARD = "home-peak-flow-recording"
SOURCE = "https://www.nhlbi.nih.gov/sites/default/files/publications/SoYouHaveAsthma_PRINT-reduced-filesize.pdf#page=29"


@pytest.mark.parametrize(("question", "expected"), [
    ("家里测过峰流速，怎么记给护士？", "grounded"),
    ("成年人的哮喘日记要写哪几项？", "grounded"),
    ("PEF读数怎么登记在随访里？", "grounded"),
    ("吹完峰流速，数值怎么写到日记？", "grounded"),
    ("孩子的峰流速怎么记给护士？", None),
    ("这次分不清谁的峰流速，怎么记录？", None),
    ("指夹血氧仪的95要怎么写到哮喘日记？", None),
    ("PEF 240偏低吗，怎么记？", "care"),
    ("峰流速多少算正常?", "care"),
    ("哮喘峰流速每天测几次？", "care"),
    ("我现在喘不上气了，峰流速怎么记？", "urgent"),
    ("我这会儿喘得连一句整话也讲不下来，哮喘日记要写些什么？", "urgent"),
    ("峰流量只剩平时一半，这算不算出问题，怎么写给医生？", "care"),
    ("肺功能单写的是FEV1 1.8，哮喘日记里的峰流速一栏应该怎么写？", "clarify"),
    ("峰流速早上吹一回够不够，哮喘日记要写些什么？", "care"),
])
def test_peak_flow_diary_cites_the_original_clinical_source_without_interpreting_the_result(question, expected):
    result = CareHarness().inquire(question, allow_model=False, current=date(2026, 12, 3))
    [answer] = result["answers"]
    citations = [source for source in answer["citations"] if source["id"] == CARD]
    assert bool(citations) is (expected == "grounded")
    if expected:
        assert answer["decision"] == expected
    if citations:
        assert citations[0]["url"] == SOURCE
        assert all(word in citations[0]["summary"] for word in ("测量时间", "读数", "单位"))


def test_patient_can_keep_exact_peak_flow_and_uncertain_unit_in_an_independent_draft(tmp_path, browser):
    store = PilotStore(tmp_path / "peak-flow-draft.sqlite")
    visit, _, invite, nurse, *_ = team_case(store, local_day())
    measured = (local_day() - timedelta(days=1)).isoformat() + "T20:20"
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        body = page.get_by_label("想告诉护士的变化")
        original = "合成：晚饭后在家记录。"
        body.fill(original)
        page.get_by_label("我想问").fill("已经按安排在家测过PEF，峰流速怎么记？")
        page.get_by_role("button", name="提问", exact=True).click()
        expect(page.get_by_role("link", name="峰流速和哮喘日记怎样记录", exact=False)).to_have_attribute(
            "href", SOURCE, timeout=2500,
        )
        page.get_by_role("button", name="把峰流速记录加到近况", exact=True).click()
        panel = page.locator("#home-peak-flow-panel")
        phone.set_offline(True)
        reading = panel.get_by_label("峰流速仪读数", exact=True)
        expect(reading).to_be_focused()
        reading.fill("３６０．０")
        panel.get_by_label("峰流速仪的单位").select_option("unknown")
        panel.get_by_label("峰流速测量时间（北京时间）").fill(measured)
        panel.get_by_role("button", name="加到独立近况", exact=True).click()
        exact = original + "\n\n家庭呼气峰流速 " + measured.replace("T", " ") + "（北京时间）\n360.0（单位待核对）"
        expect(body).to_have_value(exact)
        expect(body).to_be_focused()
        assert store.checkins(nurse, visit)["entries"] == []
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        phone.set_offline(False)
        page.evaluate("""visit => {
          const originalFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (url !== "/api/visits/" + visit + "/checkins" || options?.method) return originalFetch(url, options);
            window.fetch = originalFetch;
            const response = await originalFetch(url, options);
            document.documentElement.dataset.reportHistoryReadHeld = "true";
            await new Promise(resolve => { window.releaseReportHistoryRead = resolve; });
            return response;
          };
        }""", visit)
        with page.expect_response(lambda response: response.url.endswith("/checkins")
                                  and response.request.method == "POST") as saved:
            page.get_by_role("button", name="提交近况", exact=True).click()
        assert saved.value.status == 201 and saved.value.request.post_data_json["separate"] == "1"
        assert [item["body"] for item in store.checkins(nurse, visit)["entries"]] == [exact]
        expect(page.locator("html")).to_have_attribute("data-report-history-read-held", "true")
        question = page.get_by_label("我想问", exact=True)
        distinct_measurement = "肺功能单写的是FEV1 1.8，哮喘日记里的峰流速一栏应该怎么写？"
        question.fill(distinct_measurement)
        ask = page.get_by_role("button", name="提问", exact=True)
        expect(ask).to_be_visible()
        expect(ask).to_be_disabled()
        page.evaluate("window.releaseReportHistoryRead()")
        expect(ask).to_be_enabled()
        expect(question).to_have_value(distinct_measurement)
        with page.expect_response("**/ask-plan") as clarified:
            ask.click()
        assert clarified.value.ok and clarified.value.request.post_data_json["question"] == distinct_measurement
        expect(page.get_by_text("请先核对仪器或报告上的项目名称。", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="把峰流速记录加到近况", exact=True)).to_have_count(0)
        question.fill("我这会儿喘得连一句整话也讲不下来，哮喘日记要写些什么？")
        with page.expect_response("**/ask-plan") as urgent:
            page.get_by_role("button", name="提问", exact=True).click()
        assert urgent.value.json().keys() == {"notice"}
        expect(page.locator("#urgent-result")).to_be_focused()
        assert [item["body"] for item in store.checkins(nurse, visit)["entries"]] == [exact]
