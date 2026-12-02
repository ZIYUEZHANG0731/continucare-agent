from datetime import timedelta
from uuid import uuid4

from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared signed-plan clock
from test_followup_cadence import reassign, send, status
from test_followup_cadence import team as team  # noqa: PLC0414 — shared hospital fixture
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414


def pending(client, visit):
    return bool(next((item.get("invitation_unopened_since") for item in client.get("/api/visits").json()["visits"]
                      if item["id"] == visit), None))


def test_invite_queue_uses_server_recorded_access_and_preserves_the_existing_callback(team_on_controlled_clock, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, source = team_on_controlled_clock
    fields, move, scheduler = cadence
    assert pending(nurse, visit)
    assert not pending(doctor, visit) and not pending(patient, visit)
    assert "invitation_unopened_since" not in terminal.get("/api/terminal").text
    assert patient.get(path + "/appointment?revision=1").is_success
    assert nurse.get(path).is_success and pending(nurse, visit)
    assert send(doctor, path + "/cadence", fields).is_success
    move(0, 17)
    task = status(nurse, path)["tasks"][0]
    assert task["reason"] == "unopened"
    source["available"] = False
    opened = patient.get(path)
    assert opened.is_success and opened.json()["appointment_status"] == "unavailable"
    assert not pending(nurse, visit)
    assert status(nurse, path)["tasks"][0]["id"] == task["id"]
    source["available"] = True
    second_invitation = send(nurse, path + "/deliver", {"revision": "1", "request_id": uuid4().hex})
    assert second_invitation.is_success and pending(nurse, visit)
    assert patient.get(path).status_code == 401
    successor, incoming = provision("nurse", "合成接班护士")
    with incoming:
        assert reassign(terminal, visit, "nurse", successor).is_success
        assert not pending(nurse, visit) and pending(incoming, visit)
        assert status(incoming, path)["tasks"][0]["id"] == task["id"]
        with scheduler.store.tx() as db:
            patient_id = db.execute("SELECT patient_id FROM visits WHERE id=?", (visit,)).fetchone()["patient_id"]
        scheduler.store.revoke(patient_id)
        assert not pending(incoming, visit)
        assert status(incoming, path)["tasks"][0]["id"] == task["id"]


def signed_case(store, doctor, nurse_id, day, label):
    return store.publish(
        doctor, {"kind": "check-appointment", "label": label, "instruction": "合成出院安排。",
                 "provenance": "合成安排", "appointment": day, "contact": "010-55550123"},
        uuid4().hex, nurse=nurse_id,
    )["id"]


def test_nurse_invitation_filter_flags_new_work_for_another_patient(browser, cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成随访医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    day = (move(0, 8).date() + timedelta(days=4)).isoformat()
    unopened = signed_case(store, doctor, nurse_id, day, "等候打开邀请的患者")
    store.release_invitation(nurse, unopened, 1, uuid4().hex)
    opened = signed_case(store, doctor, nurse_id, day, "已打开邀请的患者")
    code = store.release_invitation(nurse, opened, 1, uuid4().hex)
    patient = store.login(code, role="patient")
    store.detail(patient, opened)

    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 320, "height": 780}, has_touch=True,
    ) as mobile:
        page = mobile.new_page()
        page.goto(address + "/preparation")
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区").click()
        filter_button = page.get_by_role("button", name="邀请待确认打开 · 1", exact=True)
        filter_button.click()
        expect(filter_button).to_be_focused()
        row = page.get_by_role("button", name="已打开邀请的患者", exact=False)
        next_work = page.get_by_role("button", name="查看筛选外待办", exact=True)
        expect(row).to_have_count(0)
        expect(next_work).to_be_hidden()
        page.bring_to_front()
        raw = "合成原始近况，与邀请操作无关。"
        report_id = store.record_checkin(patient, opened, 1, "worse", raw, uuid4().hex)
        expect(next_work).to_be_visible(timeout=11_000)
        expect(filter_button).to_be_focused()
        expect(row).to_have_count(0)
        next_work.click()
        expect(page.get_by_role("heading", name="患者队列", exact=True)).to_be_focused()
        expect(row).to_contain_text("1 条自报加重")
        row.click()
        original = page.locator("#checkin-" + report_id)
        expect(original).to_be_focused()
        expect(original).to_contain_text(raw)


def test_nurse_invite_filter_keeps_focus_and_can_find_oldest_across_more_than_120_cases(browser, cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成随访医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    day = (move(0, 8).date() + timedelta(days=4)).isoformat()
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    oldest = signed_case(store, doctor, nurse_id, day, "最早尚未打开的合成病例")
    old_link = store.release_invitation(nurse, oldest, 1, uuid4().hex)
    move(0, 9)
    later = signed_case(store, doctor, nurse_id, day, "稍晚尚未打开的合成病例")
    store.release_invitation(nurse, later, 1, uuid4().hex)
    for n in range(121):
        signed_case(store, doctor, nurse_id, day, f"尚未生成邀请的合成病例 {n + 1}")
    total = store.overview(nurse)["visits"]
    assert len(total) == 123
    assert {row["id"] for row in total if row.get("invitation_unopened_since")} == {oldest, later}

    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as mobile,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as phone,
    ):
        page = mobile.new_page()
        page.goto(address + "/preparation")
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区").click()
        control = page.get_by_role("button", name="邀请待确认打开 · 2")
        control.click()
        expect(control).to_have_attribute("aria-pressed", "true")
        queue = page.get_by_role("region", name="患者队列")
        rows = queue.locator(".pilot-visit-button")
        expect(rows).to_have_count(2)
        expect(rows.first).to_contain_text("最早尚未打开的合成病例")
        old_case = queue.get_by_role("button", name="最早尚未打开的合成病例", exact=False)
        old_case.click()
        focused = page.locator("#team-invitation-status")
        expect(focused).to_be_focused()
        expect(focused).to_contain_text("尚未收到患者端打开请求")
        page.get_by_role("button", name="返回计划列表").click()
        expect(rows).to_have_count(2)
        old_case.focus()
        patient = phone.new_page()
        patient.goto(address + "/preparation#invite=" + old_link)
        expect(patient.get_by_role("heading", name="最早尚未打开的合成病例")).to_be_visible()
        page.bring_to_front()
        expect(rows).to_have_count(1, timeout=8500)
        expect(queue.get_by_role("heading", name="尚未收到打开请求的邀请")).to_be_focused()
        expect(rows.first).to_contain_text("稍晚尚未打开的合成病例")
        capture(page, "invite-filter-retires-only-the-confirmed-opened-case", full_page=False)
        control = page.get_by_role("button", name="邀请待确认打开 · 1")
        control.click()
        expect(rows).to_have_count(20)
        expect(queue.get_by_role("navigation", name="随访分页")).to_contain_text("共 123 例")
        page.get_by_role("searchbox").fill("最早尚未打开的合成病例")
        page.get_by_role("button", name="查找", exact=True).click()
        expect(queue.get_by_role("button", name="最早尚未打开的合成病例", exact=False)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_nurse_open_invitation_detail_updates_when_the_patient_opens(browser, cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成随访医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    day = (move(0, 8).date() + timedelta(days=4)).isoformat()
    visit = signed_case(store, doctor, nurse_id, day, "正在等患者打开的随访")
    code = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(code, role="patient")
    assert "invitation" not in scheduler.status(doctor, visit)
    assert "invitation" not in scheduler.status(patient, visit)

    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 320, "height": 780}, has_touch=True,
    ) as mobile:
        page = mobile.new_page()
        page.goto(address + "/preparation")
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区").click()
        page.get_by_role("button", name="邀请待确认打开 · 1", exact=True).click()
        page.get_by_role("button", name="正在等患者打开的随访", exact=False).click()
        card = page.locator("#team-invitation-status")
        expect(card).to_contain_text("尚未收到患者端打开请求")
        action = card.get_by_role("button", name="换一个邀请链接", exact=True)
        action.focus()
        page.bring_to_front()
        store.detail(patient, visit)
        expect(card).to_contain_text("已收到患者端打开请求", timeout=11_000)
        expect(action).to_be_focused()
        assert scheduler.status(nurse, visit)["invitation"]["opened_at"]
        page.once("dialog", lambda prompt: prompt.accept())
        action.click()
        new_receipt = page.locator("#invite-receipt")
        copy = new_receipt.get_by_role("button", name="复制患者邀请链接", exact=True)
        expect(copy).to_be_visible()
        copy.focus()
        issued = scheduler.status(nurse, visit)["invitation"]
        replacement = uuid4().hex
        store.release_invitation(nurse, visit, 1, replacement)
        state = scheduler.status(nurse, visit)["invitation"]
        assert state["issued_at"] == issued["issued_at"] and state["version"] == replacement
        expect(new_receipt).to_have_count(0, timeout=11_000)
        expect(card).to_contain_text("本页的原链接已失效")
        expect(card).to_be_focused()
