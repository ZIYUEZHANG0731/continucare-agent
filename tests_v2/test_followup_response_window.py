from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server

from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError


@pytest.fixture
def team(tmp_path):
    store = PilotStore(tmp_path / "response-window.sqlite")
    doctor_id, doctor_code = store.issue_staff("合成签发医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成值班护士", "nurse")
    next_nurse, _ = store.issue_staff("合成接班护士", "nurse")
    next_doctor, _ = store.issue_staff("合成接班医生", "doctor")
    _, terminal_code = store.issue_staff("合成医院终端", "terminal")
    doctor, nurse, terminal = map(store.login, (doctor_code, nurse_code, terminal_code))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成时段患者", "instruction": "已签的合成安排。",
        "provenance": "合成纸质计划", "contact": "010-55550123",
        "appointment": (local_day() + timedelta(days=5)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    return store, visit, doctor_id, doctor_code, doctor, nurse, next_nurse, next_doctor, terminal, invite, patient


def test_response_window_keeps_the_signed_slot_on_replay_and_rejects_stale_edits(team):
    store, visit, doctor_id, _, doctor, nurse, _, next_doctor, terminal, _, patient = team
    scope = store.detail(doctor, visit)["reply_draft_scope"]
    args = (visit, 1, 0, scope, "weekdays", "09:00", "16:30")
    first = store.set_response_window(doctor, *args)
    assert first == {"version": 1, "days": "weekdays", "opens": "09:00", "closes": "16:30"}
    assert store.set_response_window(doctor, *args) == first
    assert store.detail(patient, visit)["response_window"] == first
    with pytest.raises(WorkflowError, match="已更新"):
        store.set_response_window(doctor, visit, 1, 0, scope, "daily", "09:00", "16:30")
    with pytest.raises(WorkflowError):
        store.set_response_window(nurse, *args)
    with pytest.raises(WorkflowError, match="有效"):
        store.set_response_window(doctor, visit, 1, 1, scope, "daily", "17:30", "09:00")
    for owner in (next_doctor, doctor_id):
        basis = next(row["doctor_basis"] for row in store.terminal_status(terminal)["visits"] if row["id"] == visit)
        store.terminal_reassign(terminal, visit, "doctor", owner, basis, uuid4().hex)
    with pytest.raises(WorkflowError, match="接手安排已变化"):
        store.set_response_window(doctor, visit, 1, 1, scope, "unset", "", "")
    assert store.detail(patient, visit)["response_window"] == first


def test_doctor_sets_window_and_patient_sees_contact_on_the_original_pending_items(team, browser):
    store, visit, _, doctor_code, _, nurse, next_nurse, _, terminal, invite, patient = team
    original = store.record_checkin(patient, visit, 1, "unsure", "合成近况请护士核对。", uuid4().hex)
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True) as phone,
        browser.new_context() as clinic,
    ):
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        record = page.locator("#checkin-" + original)
        expect(record).to_contain_text("科室尚未约定处理时段")
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("核对时仍在编辑的合成草稿。")
        draft.evaluate("node => { window.originalWindowDraft = node; node.setSelectionRange(2, 7); }")
        doctor_page = clinic.new_page()
        doctor_page.goto(origin + "/preparation?visit=" + visit)
        doctor_page.get_by_label("访问码", exact=True).fill(doctor_code)
        doctor_page.get_by_role("button", name="进入工作区", exact=True).click()
        doctor_page.get_by_text("设置随访处理时段", exact=True).click()
        settings = doctor_page.locator("#followup-response-window")
        settings.get_by_label("哪些天处理随访").select_option("weekdays")
        settings.get_by_label("开始时间（北京时间）").fill("08:30")
        settings.get_by_label("结束时间（北京时间）").fill("16:00")
        settings.get_by_role("button", name="保存处理时段", exact=True).click()
        clock = "周一至周五 08:30–16:00（北京时间）"
        expect(settings.get_by_role("status")).to_contain_text(clock)

        page.bring_to_front()
        expect(record).to_contain_text(clock, timeout=11_000)
        expect(record.get_by_role("link", name="逾时联系随访科室")).to_have_attribute("href", "#followup-contact")
        expect(draft).to_be_focused()
        assert draft.evaluate("node => node === window.originalWindowDraft && node.selectionStart === 2 && node.selectionEnd === 7")
        store.review_checkin(nurse, visit, original, assignment=store.detail(nurse, visit)["reply_draft_scope"])
        expect(record).to_contain_text("护士已核对", timeout=11_000)
        expect(record).not_to_contain_text(clock)
        expect(draft).to_be_focused()
        expect(draft).to_have_value("核对时仍在编辑的合成草稿。")
        page.get_by_role("button", name="给随访护士留言", exact=True).click()
        page.get_by_label("想请护士确认什么？", exact=True).fill("这是一条合成待回复的留言。")
        page.get_by_role("button", name="确认发送", exact=True).click()
        pending = page.locator("#patient-question-actions")
        expect(pending).to_contain_text(clock)
        settings.get_by_label("结束时间（北京时间）").fill("17:00")
        settings.get_by_role("button", name="保存处理时段", exact=True).click()
        clock = "周一至周五 08:30–17:00（北京时间）"
        expect(settings.get_by_role("status")).to_contain_text(clock)
        page.bring_to_front()
        expect(pending).to_contain_text(clock, timeout=11_000)
        basis = next(row["nurse_basis"] for row in store.terminal_status(terminal)["visits"] if row["id"] == visit)
        store.terminal_reassign(terminal, visit, "nurse", next_nurse, basis, uuid4().hex)
        page.reload()
        expect(pending).to_contain_text("合成接班护士")
        expect(pending).to_contain_text(clock)
        expect(pending.get_by_role("link", name="逾时联系随访科室")).to_have_attribute("href", "#followup-contact")
