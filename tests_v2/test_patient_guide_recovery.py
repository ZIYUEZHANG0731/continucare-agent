import re
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_first_invitation import bedside_case as bedside_case  # noqa: PLC0414
from test_patient_evidence_sequences import KIDNEY, SAME_TURN


@pytest.mark.parametrize("different_recipient", [False, True])
def test_mixed_reply_preserves_only_the_shown_reference_when_hospital_is_offline(browser, bedside_case, different_recipient):
    case = bedside_case
    store = case["store"]
    nurse = store.login(case["nurse"])
    invite = store.release_invitation(nurse, case["visit"], 1, uuid4().hex)
    with (
        voice_browser_server(store.path, None, hospital=case["reader"]) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
    ):
        phone = device.new_page()
        phone.goto(address + "/preparation#invite=" + invite)
        expect(phone.locator('[data-appointment="time"]')).to_have_text("09:40")
        question = phone.get_by_label("我想问", exact=True)
        ask = phone.get_by_role("button", name="提问", exact=True)
        question.fill(KIDNEY)
        with phone.expect_response(lambda response: response.url.endswith("/guide") and response.request.method == "POST") as initial:
            ask.click()
        initial_run = initial.value.request.post_data_json["request_id"]
        reference = "ckd-followup"
        assert initial.value.json()["answers"][0]["citations"][0]["reference"] == reference
        history = phone.locator("#patient-guide-history")
        guide = history.get_by_role("button", name=re.compile("^追问这条资料 · "))
        guide.click()
        expect(question).to_be_focused()
        case["hospital"]["status"] = 503
        prefix = "前面那份资料现在是给我七岁的儿子看的。" if different_recipient else ""
        question.fill(prefix + "我的复诊几点到？" + SAME_TURN)
        with phone.expect_response("**/ask-plan") as mixed:
            ask.click()
        replies = mixed.value.json()["replies"]
        assert mixed.value.json()["appointment_status"] == "unavailable"
        seen = [card["reference"] for reply in replies for card in reply.get("citations", [])]
        assert seen == ([] if different_recipient else [reference])
        answer = phone.locator("#personal-answer")
        expect(answer).to_be_visible()
        expect(answer).not_to_contain_text("09:40")
        context_label = phone.locator("#guide-source-context")
        if different_recipient:
            expect(context_label).to_be_empty()
        else:
            expect(context_label).to_contain_text("接着问")
            expect(answer.get_by_role("button", name=re.compile("^追问这条资料 · "))).to_be_visible()
        question.fill(SAME_TURN)
        with phone.expect_response(lambda response: response.url.endswith("/guide") and response.request.method == "POST") as next_turn:
            ask.click()
        sent = next_turn.value.request.post_data_json
        citations = next_turn.value.json()["answers"][0]["citations"]
        if different_recipient:
            assert "evidence_card" not in sent and not citations
        else:
            assert sent["evidence_card"] == reference and sent["evidence_run"] == initial_run
            assert [card["reference"] for card in citations] == [reference]
            expect(history.get_by_role("link", name=re.compile("国家卫生健康委办公厅")).first).to_be_visible()
