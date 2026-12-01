from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server

from continucare_v2.patient_assist import patient_assist
from continucare_v2.pilot_store import PilotStore, local_day


@pytest.mark.parametrize("phrase, for_medication", [
    ("出院带回来的药没配齐，药袋上的字我认不准。", True),
    ("我看不清出院用药单。", True),
    ("这两份出院药单对不上。", True),
    ("出院开的药没拿全。", True),
    ("出院的用药安排我没法按要求执行。", True),
    ("药单怎么整理？", False),
    ("复诊报告没拿全。", False),
    ("复诊报告领不到。", False),
    ("我找不到复诊报告了。", False),
])
def test_medication_barriers_keep_patient_wording_without_grabbing_unrelated_requests(phrase, for_medication):
    result = patient_assist(phrase, {"task": {"status": "open"}, "coordinator_active": True}, local_day()) or {}
    if for_medication:
        assert result["draft"] == phrase
        assert result["medication_quote"] == phrase and result["contact"]
    else:
        assert "medication_quote" not in result


def test_medication_label_problem_reaches_nurse_even_when_another_message_is_pending(tmp_path, browser):
    store = PilotStore(tmp_path / "medication-barrier.sqlite")
    _, doctor_key = store.issue_staff("合成出院医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成药袋核对",
        "instruction": "请带这份合成出院小结。", "provenance": "合成纸面小结",
        "appointment": (local_day() + timedelta(days=4)).isoformat(), "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as clinic,
    ):
        phone = device.new_page()
        phone.goto(origin + "/preparation#invite=" + invite)
        question = phone.get_by_label("我想问")
        submit = phone.get_by_role("button", name="提问", exact=True)
        answer = phone.locator("#personal-answer")
        first = "出院带回来的药没配齐，药袋上的字我认不准。"
        question.fill(first)
        submit.click()
        prepare = answer.get_by_role("button", name="整理给护士", exact=True)
        prepare.click(timeout=2_500)
        message = phone.get_by_label("想请护士确认什么？")
        expect(message).to_have_value(first)
        expect(message).to_be_focused()
        assert store.detail(patient, visit)["task"]["events"] == []
        phone.get_by_role("button", name="确认发送", exact=True).click()
        expect(phone.get_by_text("回复会回到这里", exact=False)).to_be_visible()

        second = "另一袋合成药上的字也看不清。"
        action = answer.get_by_role("button", name="加到近况草稿", exact=True)
        phone.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = (url, options) => {
            if (!url.endsWith("/ask-plan")) return fetchNow(url, options);
            return new Promise(resolve => {
              window.releaseMedicationLookup = () => {
                window.fetch = fetchNow;
                resolve(fetchNow(url, options));
              };
            });
          };
        }""")
        question.fill(second)
        submit.click()
        expect(action).to_be_disabled()
        with phone.expect_response("**/ask-plan") as lookup:
            phone.evaluate("window.releaseMedicationLookup()")
        assert lookup.value.ok and lookup.value.request.post_data_json["question"] == second
        expect(submit).to_be_enabled()
        expect(prepare).to_have_count(0)
        action.click(timeout=2_500)
        body = phone.get_by_label("想告诉护士的变化")
        composed = "出院用药核对（患者原话）\n" + second
        expect(body).to_have_value(composed)
        expect(body).to_be_focused()
        assert not store.checkins(nurse, visit)["entries"]
        phone.get_by_label("和上次比怎么样？").select_option("unsure")
        with phone.expect_response(lambda response: response.url.endswith("/checkins")
                                   and response.request.method == "POST") as reported:
            phone.get_by_role("button", name="提交近况", exact=True).click()
        assert reported.value.ok and reported.value.request.post_data_json["separate"] == "1"

        nurse_page = clinic.new_page()
        nurse_page.goto(origin + "/preparation?visit=" + visit)
        nurse_page.get_by_label("访问码", exact=True).fill(nurse_key)
        nurse_page.get_by_role("button", name="进入工作区", exact=True).click()
        expect(nurse_page.get_by_text(first, exact=True)).to_be_visible()
        expect(nurse_page.get_by_text(composed, exact=True)).to_be_visible()
        nurse_page.get_by_label("发给患者的回复").fill("合成回复：已收到用药核对的问题。")
        nurse_page.get_by_role("button", name="发送给患者", exact=True).click()
        phone.bring_to_front()
        phone.get_by_role("button", name="查看留言回复", exact=True).click()
        reply = phone.locator("#question-latest-reply")
        expect(reply).to_contain_text("合成回复：已收到用药核对的问题。")
        repeat_writes = []
        phone.on("request", lambda req: repeat_writes.append(req.url) if req.method == "POST" else None)
        phone.get_by_role("button", name="重看留言回复", exact=True).click()
        expect(reply).to_be_focused()
        assert not repeat_writes
        events = store.detail(patient, visit)["task"]["events"]
        assert [item["detail"] for item in events if item["action"] == "ask"] == [first]
        assert [item["body"] for item in store.checkins(nurse, visit)["entries"]] == [composed]
