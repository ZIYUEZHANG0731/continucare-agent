from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_entry import team_case


@pytest.mark.parametrize(("width", "activate_after_open"), [(320, False), (390, True)])
def test_patient_can_start_todays_checkin_from_the_first_screen(browser, cadence, width, activate_after_open):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    visit, _, invite, *_ = team_case(scheduler.store, day, scheduler, fields)
    patient = scheduler.store.login(invite, role="patient")
    scheduler.store.detail(patient, visit)
    if not activate_after_open:
        move(0, 10)
    with (
        voice_browser_server(scheduler.store.path, None) as address,
        browser.new_context(viewport={"width": width, "height": 780}, has_touch=True) as device,
    ):
        phone = device.new_page()
        phone.goto(address + "/preparation#invite=" + invite)
        expect(phone.get_by_role("heading", name="验收用随访", exact=True)).to_be_visible()
        phone.goto(address + "/preparation")
        entrance = phone.get_by_role("link", name="填写今天的签到", exact=True)
        if activate_after_open:
            expect(entrance).to_have_count(0)
            move(0, 10)
        expect(entrance).to_have_count(1, timeout=10_000)
        expect(entrance).to_be_in_viewport(ratio=1)
        bounds = entrance.bounding_box()
        assert phone.evaluate("window.scrollY") == 0
        assert phone.evaluate("node => node.contains(document.elementFromPoint(node.getBoundingClientRect().x + 5,"
                              "node.getBoundingClientRect().y + 5))", entrance.element_handle())
        assert bounds is not None and 0 <= bounds["y"] <= 780 - bounds["height"]

        entrance.click()
        card = phone.get_by_role("region", name="出院计划签到", exact=True)
        expect(card.get_by_role("heading", name="今天怎么样？", exact=True)).to_be_focused()
        quick = card.get_by_label("选择今天的变化", exact=True)
        expect(quick).to_be_in_viewport()
        quick.select_option("same")
        card.get_by_role("button", name="确认签到", exact=True).click()
        expect(card.get_by_role("heading", name="今天已记录", exact=True)).to_be_visible()
        expect(entrance).to_have_count(0)


@pytest.mark.parametrize("change", ["plan-stopped", "unread-reply"])
def test_patient_first_screen_tracks_plan_change_and_unread_priority(browser, cadence, change):
    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成今天的随访",
        "instruction": "合成安排。", "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (day + timedelta(days=5)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    move(0, 8, 30)
    checkin = store.record_checkin(patient, visit, 1, "same", "一条与签到分开的合成患者近况。",
                                  uuid4().hex, separate=True)
    store.refer_checkin(nurse, visit, checkin)
    move(0, 10)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        home_action = page.locator("#patient-home-action").get_by_role("link", name="填写今天的签到", exact=True)
        expect(home_action).to_be_in_viewport()
        if change == "plan-stopped":
            home_action.focus()
            store.withdraw(doctor, visit, 1)
            expect(home_action).to_have_count(0, timeout=9_000)
            expect(page.get_by_role("heading", name="合成今天的随访", exact=True)).to_be_focused()
        else:
            choice = page.get_by_label("选择今天的变化", exact=True)
            choice.focus()
            expect(choice).to_be_focused()
            store.reply_checkin(doctor, visit, checkin, "合成的署名回复。")
            expect(page.get_by_role("button", name="查看近况回复", exact=True)).to_be_visible(timeout=9_000)
            expect(home_action).to_have_count(0)
            expect(choice).to_be_focused()
            page.locator("#checkin-" + checkin).get_by_role("button", name="更正这条近况", exact=True).click()
            expect(page.get_by_role("button", name="查看近况回复", exact=True)).to_be_visible()
            expect(home_action).to_have_count(0)


@pytest.mark.parametrize("callback_due", [False, True])
def test_patient_can_take_the_next_action_from_a_signed_reply(browser, cadence, callback_due):
    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成回复后继续随访", "instruction": "合成出院安排。",
        "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (day + timedelta(days=5)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    entry = store.record_checkin(patient, visit, 1, "same", "合成的独立近况。", uuid4().hex, separate=True)
    store.refer_checkin(nurse, visit, entry)
    original = "合成医生署名答复。"
    store.reply_checkin(doctor, visit, entry, original)
    move(0, 17)
    callback = next(task for task in scheduler.status(nurse, visit)["tasks"] if not task["closed_at"])
    scheduler.act(nurse, visit, callback["id"], "no_answer", uuid4().hex, "", callback["basis"])
    callback = next(task for task in scheduler.status(nurse, visit)["tasks"] if not task["closed_at"])
    scheduler.plan_callback(nurse, visit, callback["id"], (day + timedelta(days=1)).isoformat() + "T14:00",
                            uuid4().hex, callback["basis"])
    move(1, 14 if callback_due else 10)

    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        expect(page.locator("#patient-home-action")).to_be_hidden()
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("合成另写的近况，尚未提交。")
        page.get_by_role("button", name="查看近况回复", exact=True).click()
        signed = page.locator("#checkin-" + entry + " .checkin-reply")
        expect(signed.get_by_text(original, exact=True)).to_be_visible()
        if callback_due:
            signed.get_by_role("link", name="查看回访进展", exact=True).click(timeout=3000)
            expect(page.get_by_role("region", name="护士回访进展", exact=True)).to_be_focused()
        else:
            quick = signed.get_by_role("link", name="填写今天的签到", exact=True)
            quick.click(timeout=3000)
            form = page.get_by_role("region", name="出院计划签到", exact=True)
            expect(form.get_by_role("heading", name="今天怎么样？", exact=True)).to_be_focused()
            form.get_by_label("选择今天的变化", exact=True).select_option("same")
            form.get_by_role("button", name="确认签到", exact=True).click()
            expect(form.get_by_role("heading", name="今天已记录", exact=True)).to_be_visible()
            expect(quick).to_have_count(0)
        expect(draft).to_have_value("合成另写的近况，尚未提交。")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
