from datetime import date, timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server

from continucare_v2.harness import CareHarness
from continucare_v2.pilot_store import PilotStore, local_day

CARD = "home-temperature-recording"
SOURCE = ("https://www.zhoukou.gov.cn/page_pc/zwgk/zdlygk/shgysy/jbylws/jkkp/"
          "article26aac295aee94bdebbee92e355b96e58.html")


@pytest.mark.parametrize("wording, expected", [
    ("在家量的体温怎么记给护士？", True),
    ("额温读数要怎么写到居家记录？", True),
    ("家里用体温计测完了，随访要记下什么？", True),
    ("我腋下量的体温是不是正常？", False),
    ("家里测到体温了，要不要吃退烧药？", False),
    ("我突然喘不上气了，体温读数怎么记录？", False),
])
def test_home_temperature_recording_uses_the_local_source(wording, expected):
    [answer] = CareHarness().inquire(wording, allow_model=False, current=date(2026, 12, 1))["answers"]
    matches = [source for source in answer["citations"] if source["id"] == CARD]
    assert bool(matches) is expected
    if expected:
        assert answer["decision"] == "grounded"
        assert matches[0]["url"] == SOURCE


def test_patient_can_add_their_exact_temperature_to_a_draft_while_offline(tmp_path, browser):
    store = PilotStore(tmp_path / "temperature-draft.sqlite")
    _, doctor_key = store.issue_staff("合成复诊医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成测温记录", "instruction": "合成准备说明。",
        "provenance": "合成出院小结", "appointment": (local_day() + timedelta(days=4)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    measured = (local_day() - timedelta(days=1)).isoformat() + "T21:15"
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        body = page.get_by_label("想告诉护士的变化")
        original = "合成：昨天在家休息。"
        body.fill(original)
        page.get_by_label("我想问").fill("在家量的体温怎么记给护士？")
        page.get_by_role("button", name="提问", exact=True).click()
        expect(page.get_by_role("link", name="居家体温怎样记录", exact=False)).to_have_attribute("href", SOURCE, timeout=2_500)
        page.get_by_role("button", name="把体温记录加到近况", exact=True).click()
        panel = page.locator("#home-temperature-panel")
        phone.set_offline(True)
        reading = panel.get_by_label("体温计读数")
        expect(reading).to_be_focused()
        reading.fill("９８．２０")
        panel.get_by_label("体温计的单位").select_option("F")
        panel.get_by_label("测温部位").select_option("ear")
        panel.get_by_label("测温时间（北京时间）").fill(measured)
        panel.get_by_role("button", name="加到独立近况", exact=True).click()
        exact = original + "\n\n家庭测温 " + measured.replace("T", " ") + "（北京时间）\n耳温 98.20 ℉"
        expect(body).to_have_value(exact)
        expect(body).to_be_focused()
        assert store.checkins(nurse, visit)["entries"] == []
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        phone.set_offline(False)
        with page.expect_response(lambda response: response.url.endswith("/checkins")
                                   and response.request.method == "POST") as saved:
            page.get_by_role("button", name="提交近况", exact=True).click()
        assert saved.value.ok and saved.value.request.post_data_json["separate"] == "1"
        assert [item["body"] for item in store.checkins(nurse, visit)["entries"]] == [exact]
