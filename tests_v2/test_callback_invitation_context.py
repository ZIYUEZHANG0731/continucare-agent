from datetime import timedelta
from uuid import uuid4

from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414


def test_open_nurse_callback_distinguishes_the_first_cutoff_from_current_invitation(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成复诊医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成回访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成两日漏签",
        "instruction": "合成准备说明。", "provenance": "合成出院安排",
        "appointment": (first + timedelta(days=4)).isoformat(), "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    move(0, 17, 1)
    task = scheduler.status(nurse, visit)["tasks"][0]
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 760}, has_touch=True,
    ) as clinic:
        page = clinic.new_page()
        page.goto(origin + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        card = page.locator("#cadence-work-" + task["id"])
        reason = card.locator(".cadence-contact-reason")
        historical = f"{first.month}月{first.day}日签到截止时未生成邀请。"
        expect(reason).to_contain_text(historical, timeout=2_500)
        expect(reason).to_contain_text("当前尚未生成邀请")
        card.focus()
        move(1, 9, 30)
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        expect(reason).to_contain_text("邀请已生成，尚未收到患者端打开请求", timeout=9_500)
        expect(card).to_be_focused()
        patient = store.login(invite, role="patient")
        store.detail(patient, visit)
        expect(reason).to_contain_text("已收到患者端打开请求", timeout=9_500)
        expect(reason).to_contain_text(historical)
        expect(reason).not_to_contain_text("请先核对患者入口")
        move(1, 17, 2)
        expect(card).to_contain_text("2 天待核对", timeout=9_500)
        expect(reason).to_contain_text("已收到患者端打开请求")
        tasks = scheduler.status(nurse, visit)["tasks"]
        assert len(tasks) == 1 and tasks[0]["id"] == task["id"]
        assert tasks[0]["reason"] == "not_invited" and tasks[0]["attempt_count"] == 0
