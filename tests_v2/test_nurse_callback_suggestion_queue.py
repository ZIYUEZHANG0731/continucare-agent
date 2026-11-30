from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414


@pytest.mark.parametrize("replacement", [False, True])
def test_nurse_finds_pending_patient_time_from_the_due_queue_without_changing_original_booking(browser, cadence, replacement):
    schedule, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    _, doctor_key = store.issue_staff("合成回拨医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成当班护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    plan = {"kind": "check-appointment", "instruction": "合成安排。", "contact": "010-55550123",
            "provenance": "合成纸面计划", "appointment": (day + timedelta(days=5)).isoformat()}
    visits = {}
    for name in ("合成到时患者", "合成建议改时患者"):
        visit = store.publish(doctor, {**plan, "label": name}, uuid4().hex, nurse=nurse_id)["id"]
        scheduler.sign(doctor, visit, schedule)
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        session = store.login(invite, role="patient")
        store.detail(session, visit)
        visits[name] = (visit, session)
    move(0, 17, 2)
    for (visit, _), planned in zip(visits.values(), ("17:15", "18:30"), strict=True):
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        now = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.plan_callback(nurse, visit, task["id"], f"{day}T{planned}", uuid4().hex, now["basis"])
    visit, patient = visits["合成建议改时患者"]
    booking = scheduler.status(patient, visit)["callback_availability"]["booking"]
    proposal = scheduler.suggest_callback(patient, visit, 1, booking, "", uuid4().hex, f"{day}T17:45")
    move(0, 17, 16)

    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 390, "height": 800}, has_touch=True) as device,
    ):
        desk = device.new_page()
        desk.goto(origin + "/preparation")
        desk.get_by_label("访问码", exact=True).fill(nurse_key)
        desk.get_by_role("button", name="进入工作区").click()
        desk.get_by_role("button", name="到时回拨 · 1", exact=True).click()
        expect(desk.get_by_role("heading", name="到时回拨 · 1", exact=True)).to_be_visible()
        desk.get_by_role("button", name="待核对改时 · 1", exact=True).click(timeout=2_500)
        expect(desk.get_by_role("heading", name="患者建议接听时间 · 1", exact=True)).to_be_visible()
        row = desk.get_by_role("button", name="合成建议改时患者", exact=False)
        expect(row).to_contain_text("17:45")
        if replacement:
            scheduler.suggest_callback(patient, visit, 1, booking, proposal["id"], uuid4().hex, f"{day}T17:55")
        row.click()
        region = desk.get_by_role("region", name="患者建议接听时间", exact=True)
        expect(region).to_be_focused()
        expect(region).to_contain_text("17:55" if replacement else "17:45")
        if replacement:
            expect(region).to_contain_text("患者已更新建议")
        assert scheduler.status(patient, visit)["callback_availability"]["booking"] == booking
        assert len(scheduler.status(nurse, visit)["tasks"][0]["bookings"]) == 1
