from datetime import date, timedelta

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import interrupt_report, voice_browser_server
from test_patient_entry import team_case

from continucare_v2.harness import CareHarness
from continucare_v2.pilot_store import PilotStore, local_day

CARD = "home-oxygen-recording"
SOURCE = "https://www.btch.edu.cn/xxdt/mtbd/1c4086cc11e7461ba5d7c2d0e07b9fea.htm"


@pytest.mark.parametrize(("question", "expected"), [
    ("家里用指夹血氧仪测过，血氧饱和度怎么记给护士？", "grounded"),
    ("SpO₂读数要怎么登记到随访？", "grounded"),
    ("成人指脉氧结果怎么写到近况？", "grounded"),
    ("指夹血氧仪上PR78怎么记到血氧一栏？", "clarify"),
    ("医院做了血气，PaO₂ 80怎么写到血氧记录？", "clarify"),
    ("智能手环上的血氧怎么记到指夹血氧记录里？", "clarify"),
    ("宝宝用指夹血氧仪测了怎么记给护士？", None),
    ("我血氧现在88要不要吸氧？怎么记？", "care"),
    ("血氧一天要测几次，怎么记录？", "care"),
    ("我的血氧比平时掉了很多，怎么写给护士？", "care"),
    ("今天比平时喘。已经测的血氧怎么记？", "care"),
    ("屏幕同时显示 PI% 和 SpO₂%，护士问血氧，我该抄哪一个？", "clarify"),
    ("血气单上是 SaO₂，指夹是 SpO₂。可以把两种血氧放在同一栏吗？", "clarify"),
    ("我晚上在家用氧。今天指夹测的比我平时低一点，要把氧气机调大吗？", "care"),
    ("血氧仪可以设报警。我想按我出院后的情况设定，警报低到多少才该响？", "care"),
    ("指夹血氧怎么记？这个读数正常吗？", "care"),
    ("家里测过血氧怎么记？要不要吸氧？", "care"),
    ("家里测过血氧怎么记？我现在有点喘。", "care"),
    ("家里测出来血氧95正常吗？", "care"),
    ("我现在喘不过气了，血氧仪要怎么记？", "urgent"),
    ("血氧98，我现在喘憋很严重，怎么记？", "urgent"),
])
def test_fingertip_oxygen_support_records_the_right_display_without_interpreting_it(question, expected):
    result = CareHarness().inquire(question, allow_model=False, current=date(2026, 12, 1))
    answer = result["answers"][0]
    citations = [source for source in answer["citations"] if source["id"] == CARD]
    assert bool(citations) is (expected == "grounded")
    if expected:
        assert answer["decision"] == expected
    if citations:
        assert citations[0]["url"] == SOURCE
        assert all(word in citations[0]["summary"] for word in ("SpO₂", "PR", "时间"))


@pytest.mark.parametrize("boundary", ["？", "。"])
def test_an_unrelated_temperature_question_does_not_take_away_verified_oxygen_recording_guidance(boundary):
    question = "家里测过血氧怎么记" + boundary + "体温要隔多久测？"
    response = CareHarness().inquire(question, allow_model=False, current=date(2026, 12, 1))
    first, second = response["answers"]
    assert [source["id"] for source in first["citations"]] == [CARD]
    assert all(source["id"] != CARD for source in second["citations"])


def test_patient_transcribes_a_fingertip_reading_offline_and_checks_it_before_sending(tmp_path, browser):
    store = PilotStore(tmp_path / "oxygen-draft.sqlite")
    visit, _, invite, nurse, *_ = team_case(store, local_day())
    measured = (local_day() - timedelta(days=1)).isoformat() + "T20:20"
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("合成：傍晚在家测过。")
        page.get_by_label("我想问", exact=True).fill("家里用指夹血氧仪测过，血氧饱和度怎么记给护士？")
        page.get_by_role("button", name="提问", exact=True).click()
        expect(page.get_by_role("link", name="指夹血氧仪的读数怎样记录", exact=False)).to_have_attribute("href", SOURCE)
        page.get_by_role("button", name="把指夹血氧加到近况", exact=True).click()
        panel = page.locator("#home-oxygen-panel")
        reading = panel.get_by_label("血氧仪显示的 SpO₂（%）", exact=True)
        expect(reading).to_be_focused()
        phone.set_offline(True)
        reading.fill("101")
        panel.get_by_label("测量时间（北京时间）", exact=True).fill(measured)
        add = panel.get_by_role("button", name="加到独立近况", exact=True)
        add.click()
        expect(panel.get_by_role("status")).to_contain_text("请核对")
        expect(draft).to_have_value("合成：傍晚在家测过。")
        reading.fill("97/72")
        add.click()
        expect(panel.get_by_role("status")).to_contain_text("请核对")
        expect(draft).to_have_value("合成：傍晚在家测过。")
        reading.fill("９７．０％")
        panel.get_by_label("测量时是否在吸氧（选填）", exact=True).select_option("unknown")
        add.click()
        exact = ("合成：傍晚在家测过。\n\n家庭指夹血氧 " + measured.replace("T", " ") +
                 "（北京时间）\nSpO₂ 97.0%\n测量时是否吸氧：不清楚")
        expect(draft).to_have_value(exact)
        expect(draft).to_be_focused()
        assert store.checkins(nurse, visit)["entries"] == []
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        phone.set_offline(False)
        interrupt_report(page, "/checkins", lose_receipt=True)
        with page.expect_response(lambda reply: reply.request.method == "POST" and reply.url.endswith("/checkins")) as sent:
            page.get_by_role("button", name="提交近况", exact=True).click()
        assert sent.value.status == 201 and sent.value.request.post_data_json["separate"] == "1"
        receipt = page.get_by_role("region", name="本次近况提交")
        expect(receipt).to_contain_text("提交结果待确认")
        with page.expect_request(lambda req: req.method == "POST" and req.url.endswith("/checkins")) as retry:
            receipt.get_by_role("button", name="重试这次提交").click()
        assert retry.value.post_data_json == sent.value.request.post_data_json
        expect(page.get_by_role("region", name="近况记录")).to_contain_text("SpO₂ 97.0%")
        assert [item["body"] for item in store.checkins(nurse, visit)["entries"]] == [exact]
        question = page.get_by_label("我想问", exact=True)
        question.fill("今天比平时喘。已经测的血氧怎么记？")
        with page.expect_response("**/ask-plan") as symptom:
            page.get_by_role("button", name="提问", exact=True).click()
        assert symptom.value.json()["report"] == "今天比平时喘。已经测的血氧怎么记？"
        expect(page.get_by_role("button", name="把指夹血氧加到近况", exact=True)).to_have_count(0)
        expect(page.get_by_text("请把这次呼吸不适和变化告诉负责随访的医护。", exact=True)).to_be_visible()
        question.fill("血氧98，我现在喘憋很严重，怎么记？")
        with page.expect_response("**/ask-plan") as urgent:
            page.get_by_role("button", name="提问", exact=True).click()
        assert urgent.value.json().keys() == {"notice"}
        expect(page.locator("#urgent-result")).to_be_focused()
