from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414


@pytest.mark.parametrize("already_signed", [False, True], ids=["next-patient", "answered-elsewhere"])
def test_doctor_can_continue_to_another_patients_pending_report_after_signing(browser, cadence, already_signed):
    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成接诊医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成转交护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = move(0, 8).date()
    cases = []
    for label in ("合成交班甲", "合成交班乙"):
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": label,
            "instruction": "合成安排。", "provenance": "合成签署", "contact": "010-55550123",
            "appointment": (day + timedelta(days=5)).isoformat(),
        }, uuid4().hex, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        actor = store.login(invite, role="patient")
        submitted = "仅用于" + label + "的合成自述。"
        report = store.record_checkin(actor, visit, 1, "same", submitted, uuid4().hex)
        store.refer_checkin(nurse, visit, report)
        cases.append((visit, report, submitted))
    first_visit, first_report, first_source = cases[0]
    second_visit, second_report, second_source = cases[1]

    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 390, "height": 740}, has_touch=True,
    ) as device:
        page = device.new_page()
        page.goto(origin + "/preparation?visit=" + second_visit)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        editor = page.get_by_label("写下给患者的近况回复", exact=True)
        previous_draft = "乙病例自己之前留下的合成草稿。"
        editor.fill(previous_draft)
        page.get_by_role("button", name="返回计划列表", exact=True).click()
        page.get_by_role("button", name="合成交班甲", exact=False).click()
        expect(page).to_have_url(origin + "/preparation?visit=" + first_visit)
        editor.fill("甲病例正式签发的合成回复。")
        writes = []
        page.on("request", lambda sent: writes.append(sent.post_data_json["checkin"])
                if sent.method == "POST" and sent.url.endswith("/checkins/reply") else None)
        page.get_by_role("button", name="回复这条近况", exact=True).click()
        signed = page.locator("#report-reply-" + first_report)
        expect(signed).to_be_focused()
        jump = signed.get_by_role("button", name="打开下一位的待回复近况", exact=True)
        expect(jump).to_be_visible(timeout=2500)
        if already_signed:
            store.reply_checkin(doctor, second_visit, second_report, "乙的另一工作站签发的合成回复。")
        with page.expect_response("**/api/visits") as fresh:
            jump.click()
        assert fresh.value.request.method == "GET"
        if already_signed:
            expect(signed.get_by_role("status")).to_contain_text("当前没有其他待回复的近况")
            expect(signed.get_by_role("status")).to_be_focused()
            assert page.url.endswith("visit=" + first_visit)
        else:
            expect(page.locator("#report-" + second_report)).to_be_focused()
            expect(editor).to_have_value(previous_draft)
            expect(page.locator("#checkin-" + second_report)).to_contain_text(second_source)
            expect(page.get_by_text(first_source, exact=True)).to_have_count(0)
            assert page.url.endswith("visit=" + second_visit)
        assert writes == [first_report]


@pytest.mark.parametrize("next_state", ["open", "answered", "amended"])
def test_doctor_can_open_the_next_exact_referred_report_after_signing(browser, cadence, next_state):
    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成接诊医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成转交护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成多条转交",
        "instruction": "合成安排。", "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (day + timedelta(days=5)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    scheduler.sign(doctor, visit, fields)

    move(0, 10)
    first = store.record_checkin(patient, visit, 1, "worse", "第一条合成近况，护士转交。", uuid4().hex)
    store.refer_checkin(nurse, visit, first)
    move(1, 10)
    second = store.record_checkin(patient, visit, 1, "worse", "第二条合成近况，稍作更正。", uuid4().hex)
    correction = store.amend_checkin(patient, visit, second, "", "worse", "第二条合成近况的最新更正。", uuid4().hex)
    store.act_on_amendment(nurse, visit, second, correction, "refer", "")
    store.advance(patient, visit, 1, 0, uuid4().hex, "ask", "合成独立留言，供区分其他待办。")
    store.escalate(nurse, visit, 1, 1)

    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 810}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        first_record = page.locator("#checkin-" + first)
        first_reply = "第一条合成近况的署名回复。"
        first_record.get_by_label("写下给患者的近况回复", exact=True).fill(first_reply)
        first_record.get_by_role("button", name="回复这条近况", exact=True).click()
        signed = page.locator("#report-reply-" + first)
        expect(signed).to_be_focused()
        expect(signed).to_contain_text(first_reply)
        jump = signed.get_by_role("button", name="打开下一条待回复近况", exact=True)
        expect(jump).to_be_visible()
        expect(jump).to_be_in_viewport()
        next_editor = page.locator("#checkin-" + second).get_by_label("写下给患者的更正回复", exact=True)
        if next_state != "open":
            if next_state == "answered":
                store.act_on_amendment(doctor, visit, second, correction, "reply", "另一工作站已写好的合成回复。")
            else:
                store.amend_checkin(patient, visit, first, "", "same", "第一条合成近况后来更正。", uuid4().hex)
                store.amend_checkin(patient, visit, second, correction, "same", "第二条合成近况后来再更正。", uuid4().hex)
            jump.click()
            expect(signed.get_by_role("status")).to_contain_text("这条近况已更新")
            expect(signed.get_by_role("status")).to_be_focused()
            if next_state == "answered":
                expect(jump).to_have_count(0)
                expect(next_editor).to_have_count(0)
            else:
                expect(page.locator("#checkin-" + second)).not_to_have_attribute("data-checkin-amendment", correction)
                expect(next_editor).not_to_be_focused()
            expect(signed).to_contain_text(first_reply)
        else:
            jump.click()
            expect(next_editor).to_be_focused()
            expect(page.locator("#checkin-" + second)).to_have_attribute("data-checkin-amendment", correction)
            next_editor.fill("第二条最新更正的合成回复。")
            page.locator("#checkin-" + second).get_by_role("button", name="回复这次更正", exact=True).click()
            second_signed = page.locator("#report-reply-" + second + "-" + correction)
            expect(second_signed).to_be_focused()
            expect(page.get_by_role("button", name="打开下一条待回复近况", exact=True)).to_have_count(0)
            expect(signed).to_contain_text(first_reply)
