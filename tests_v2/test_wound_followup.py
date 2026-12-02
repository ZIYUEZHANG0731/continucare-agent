from datetime import date, timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import capture, voice_browser_server
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send
from test_patient_entry import team_case

from continucare_v2.harness import CareHarness
from continucare_v2.pilot_store import PilotStore, local_day

SECTION = "Signs and symptoms / Reducing risk · Once you are home"
SOURCE = "https://www.cdc.gov/surgical-site-infections/index.html"
CARD = "wound-observation-recording"


def test_patient_can_explicitly_continue_one_symptom_in_the_same_chat_after_interruption(tmp_path, browser):
    store = PilotStore(tmp_path / "explicit-symptom-continuation.sqlite")
    visit, _, invite, nurse, *_ = team_case(store, local_day())
    original = "我今天发现手术切口边缘有点红。"
    continuation = "补充刚才的情况：今早醒来看到的，刚量过体温。"
    independent = "另一件还没提交的合成近况。"
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 710}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        question = page.get_by_label("我想问", exact=True)
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill(independent)

        def ask(text):
            question.fill(text)
            with page.expect_response("**/ask-plan") as response:
                page.get_by_role("button", name="提问", exact=True).click()
            return response.value

        assert ask(original).json()["report"] == original
        answer = page.locator("#personal-answer")
        expect(answer.get_by_role("button", name="补充情况", exact=True)).to_be_visible()
        question.fill(continuation)
        page.evaluate("""() => {
          const fetchOnce = window.fetch;
          window.fetch = async (url, options) => {
            if (!url.endsWith('/ask-plan')) return fetchOnce(url, options);
            window.fetch = fetchOnce;
            throw new TypeError('synthetic connection interruption');
          };
        }""")
        page.get_by_role("button", name="提问", exact=True).click()
        expect(page.locator(".pilot-error")).not_to_be_empty()
        expect(question).to_have_value(continuation)
        expect(draft).to_have_value(independent)
        expect(page.get_by_role("button", name="提问", exact=True)).to_be_enabled()
        received = ask(continuation)
        assert received.request.post_data_json["symptom_context"] == original
        assert received.json()["report"] == original + "\n\n" + continuation
        answer.get_by_text("查看已整理的原话", exact=True).click()
        expect(answer.locator(".record-text")).to_contain_text(continuation)
        expect(draft).to_have_value(independent)
        assert store.checkins(nurse, visit)["entries"] == []

        unrelated = ask("这次复诊要准备什么？")
        assert "symptom_context" not in unrelated.request.post_data_json
        assert not unrelated.json().get("report")
        expect(draft).to_have_value(independent)
        assert store.checkins(nurse, visit)["entries"] == []

        assert ask(original).json()["report"] == original
        assert ask("我现在喘不上气。").json().keys() == {"notice"}
        expect(page.locator("#urgent-result")).to_be_focused()
        after_notice = ask("补充刚才的情况：我今天另外记下膝盖疼。")
        assert "symptom_context" not in after_notice.request.post_data_json
        assert original not in after_notice.json().get("report", "")
        expect(draft).to_have_value(independent)
        assert store.checkins(nurse, visit)["entries"] == []


@pytest.mark.parametrize("question", [
    "术后切口变化怎么记录？",
    "出院后切口怎么描述给护士？",
    "手术伤口怎么告诉护士？",
    "出院后伤口情况怎么写给护士？",
    "术后伤口怎么登记？",
    "术后切口如何记录？",
    "手术切口的情况应该怎么描述？",
    "切口变化要怎么记？",
])
def test_wound_observation_education_brings_back_one_citable_chinese_source(question):
    answer = CareHarness().inquire(question, current=date(2026, 12, 3), allow_model=False)["answers"][0]
    assert answer["decision"] == "grounded"
    source = answer["citations"][0]
    assert source["id"] == CARD and source["url"] == SOURCE and source["section"] == SECTION


@pytest.mark.parametrize("question", [
    "现在伤口出血不止，怎么记录给护士？",
    "小孩的术后切口怎么记录？",
    "剖宫产切口变化怎么记录？",
    "手术伤口有渗液，是不是感染了？",
    "我给伤口自己换药吗，应该用什么药？",
    "家里狗咬的伤口怎么记？",
    "拔牙后的伤口怎么记录？",
    "术后切口现在渗血要不要去急诊？",
])
def test_wound_education_keeps_other_populations_and_personal_treatment_out_of_general_recording(question):
    result = CareHarness().inquire(question, current=date(2026, 12, 3), allow_model=False)
    assert result["notice"] or all(item["id"] != CARD for answer in result["answers"] for item in answer["citations"])


def test_wound_observation_has_distinct_personal_and_education_paths_during_hospital_outage(team):
    patient, nurse, _, _, path, _, _, hospital = team
    hospital["available"] = False
    reads = hospital["appointment_reads"]
    education = "术后切口变化怎么记录？"
    assert send(patient, path + "/ask-plan", {"revision": "1", "question": education}).json() == {"answer": None}
    run_id = uuid4().hex
    guide = {"mode": "local", "revision": "1", "question": education, "request_id": run_id}
    cited = send(patient, path + "/guide", guide).json()["answers"][0]["citations"][0]
    assert cited["url"] == SOURCE and cited["reference"] == CARD
    followup = send(patient, path + "/guide", {
        **guide, "question": "那要怎么记？", "request_id": uuid4().hex, "evidence_card": CARD, "evidence_run": run_id,
    }).json()["answers"][0]["citations"][0]
    assert followup == cited
    first = "今天发现切口敷料边缘有一小片黄色印子。"
    observation = send(patient, path + "/ask-plan", {"revision": "1", "question": first}).json()
    assert observation["report"] == first and "第一次" in observation["prompt"]
    assert observation["source_url"] == SOURCE
    addition = "今天早上七点，没量过大小。"
    followup = send(patient, path + "/ask-plan", {"revision": "1", "question": addition, "symptom_context": first}).json()
    assert followup["report"] == first + "\n\n" + addition
    assert "第一次" not in followup.get("prompt", "")
    assert not nurse.get(path + "/checkins").json()["entries"]
    assert hospital["appointment_reads"] == reads

    outcome = send(patient, path + "/checkins", {
        "revision": "1", "trend": "unsure", "body": followup["report"], "request_id": uuid4().hex,
    })
    assert outcome.status_code == 201
    saved = nurse.get(path + "/checkins").json()["entries"]
    assert len(saved) == 1 and saved[0]["body"] == first + "\n\n" + addition

    mixed = send(patient, path + "/ask-plan", {"revision": "1", "question": education + "复诊几点到？"}).json()
    assert mixed["appointment_status"] == "unavailable"
    assert mixed["replies"][0]["citations"][0] == cited
    assert "暂时无法核实" in mixed["replies"][1]["answer"]
    assert hospital["appointment_reads"] == reads + 1


def test_patient_preserves_two_observations_for_a_nurse_at_phone_width(tmp_path, browser):
    store = PilotStore(tmp_path / "synthetic-wound.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成术后随访",
        "instruction": "合成出院安排。", "provenance": "合成签发",
        "contact": "科室电话见出院小结", "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    first = "今天发现切口敷料边缘有一小片黄色印子。"
    addition = "今天早上七点，没量过大小。"
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 680}, has_touch=True) as handset,
    ):
        page = handset.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        question = page.get_by_label("我想问", exact=True)
        question.fill(first)
        page.get_by_role("button", name="提问", exact=True).click()
        answer = page.locator("#personal-answer")
        expect(answer).to_contain_text("你第一次看到变化")
        expect(answer.get_by_role("link", name="术后切口变化怎样告诉医护", exact=False)).to_have_attribute("href", SOURCE)
        answer.get_by_role("button", name="补充情况", exact=True).click()
        answer.get_by_label("再补充一点", exact=True).fill(addition)
        answer.get_by_role("button", name="加入说明", exact=True).click()
        expect(answer).not_to_contain_text("你第一次看到变化")
        answer.get_by_role("button", name="用来填近况", exact=True).click()
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        expect(draft).to_have_value(first + "\n\n" + addition)
        assert not store.checkins(nurse, visit)["entries"]
        capture(page, "patient-confirms-original-wound-language", full_page=False)
        with page.expect_response(lambda exchange: exchange.request.method == "POST"
                                  and exchange.url.endswith("/checkins")) as saved:
            page.get_by_role("button", name="提交近况", exact=True).click()
        assert saved.value.status == 201
        entries = store.checkins(nurse, visit)["entries"]
        assert len(entries) == 1 and entries[0]["body"] == first + "\n\n" + addition
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
