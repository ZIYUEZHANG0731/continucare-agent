from contextlib import contextmanager

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_callback_case_entry import staff
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_entry import team_case
from test_staff_work_queue import publish

from continucare_v2.pilot_store import PilotStore


@contextmanager
def desk(browser, tmp_path, role):
    store = PilotStore(tmp_path / "workspace.sqlite")
    _, terminal = store.issue_staff("合成值班终端", "terminal")
    _, doctor = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse = store.issue_staff("合成护士", "nurse")
    token = store.login(doctor)
    for index in range(24):
        publish(store, token, nurse_id, f"合成复诊{index:02}")
    with voice_browser_server(store.path, None) as url, browser.new_context(
        viewport={"width": 390, "height": 844}, locale="zh-CN", has_touch=True, reduced_motion="reduce",
    ) as context:
        page = context.new_page()
        staff(page, url, {"terminal": terminal, "doctor": doctor, "nurse": nurse}[role])
        expect(page.get_by_role("button", name="立即更新", exact=True)).to_be_visible()
        yield page


def test_terminal_shift_and_review_are_reachable_without_passing_twenty_cases(browser, tmp_path):
    with desk(browser, tmp_path, "terminal") as page:
        expect(page.get_by_role("heading", name="随访交接", exact=True)).to_be_in_viewport()
        for role in ("医生", "护士"):
            picker = page.get_by_label("按负责" + role + "查看")
            bounds = picker.bounding_box()
            assert bounds and bounds["height"] >= 44
        nav = page.get_by_role("navigation", name="终端常用操作")
        for label, summary in [
            ("交班原件", "交班原件与助手"),
            ("分科审核", "专科诊前补问审核"),
            ("医护账号", "创建医护账号"),
        ]:
            link = nav.get_by_role("link", name=label)
            expect(link).to_be_in_viewport()
            link.focus()
            link.press("Enter")
            opened = page.locator("details[open] > summary").filter(has_text=summary)
            expect(opened).to_be_focused()
            expect(opened).to_be_in_viewport()
            page.keyboard.press("Enter")
            page.keyboard.press("Home")
        expect(page.get_by_role("heading", name="随访交接", exact=True)).to_be_visible()


def test_terminal_names_affected_followups_before_revoking_the_last_available_nurse(browser, tmp_path):
    with desk(browser, tmp_path, "terminal") as page:
        messages = []

        def cancel(dialog):
            messages.append(dialog.message)
            dialog.dismiss()

        page.on("dialog", cancel)
        stop = page.get_by_role("button", name="停用 合成护士", exact=True)
        stop.click()
        expect(stop).to_be_enabled()
        assert len(messages) == 1
        assert "24" in messages[0] and "暂无可接手" in messages[0]
        expect(stop).to_be_enabled()


@pytest.mark.parametrize("role", ["doctor", "nurse"])
def test_keyboard_returns_to_the_case_in_the_same_queue(browser, tmp_path, role):
    with desk(browser, tmp_path, role) as page:
        page.get_by_role("button", name="下一页", exact=True).click()
        item = page.get_by_role("region", name="患者队列").get_by_role("button", name="合成复诊").last
        label = item.inner_text().splitlines()[0]
        item.press("Enter")
        expect(page.get_by_role("heading", name=label, exact=True)).to_be_visible()
        page.get_by_role("button", name="返回计划列表", exact=True).press("Enter")
        expect(page.get_by_text("第 2/2 页", exact=False)).to_be_visible()
        returned = page.get_by_role("region", name="患者队列").get_by_role("button", name=label)
        expect(returned).to_be_focused()
        expect(returned).to_be_in_viewport()


def test_doctor_moves_between_a_new_plan_and_queue_without_losing_fields(browser, tmp_path):
    with desk(browser, tmp_path, "doctor") as page:
        jump = page.get_by_role("link", name="新建复诊安排", exact=True)
        expect(jump).to_be_in_viewport()
        jump.press("Enter")
        expect(page.get_by_role("heading", name="核对一份复诊安排")).to_be_in_viewport()
        field = page.get_by_label("患者称呼或院内代号")
        field.fill("合成新安排")
        page.get_by_role("link", name="回到患者队列", exact=True).click()
        expect(page.get_by_role("heading", name="患者队列")).to_be_focused()
        expect(field).to_have_value("合成新安排")


@contextmanager
def patient_page(browser, cadence):
    fields, move, scheduler = cadence
    _, _, invitation, *_ = team_case(scheduler.store, move(0, 8).date(), scheduler, fields)
    with voice_browser_server(scheduler.store.path, None) as url, browser.new_context(
        viewport={"width": 320, "height": 740}, has_touch=True,
    ) as context:
        page = context.new_page()
        page.goto(url + "/preparation#invite=" + invitation)
        expect(page.get_by_role("heading", name="验收用随访")).to_be_visible()
        yield page


def test_patient_sees_which_part_of_a_date_only_plan_is_confirmed(browser, cadence):
    with patient_page(browser, cadence) as page:
        appointment = page.get_by_role("region", name="本次复诊安排")
        expect(appointment.get_by_text("待核对", exact=True)).to_have_count(2)
        expect(appointment.get_by_text("复诊日期已确认", exact=True)).to_be_in_viewport()


def test_home_link_returns_to_patient_heading_without_destroying_unsent_text(browser, cadence):
    with patient_page(browser, cadence) as page:
        ask = page.get_by_label("我想问", exact=True)
        note = page.get_by_label("想告诉护士的变化", exact=True)
        ask.fill("合成未发问题")
        note.fill("合成未发近况")
        page.get_by_role("link", name="ContinuCare 院外随访首页").click()
        expect(page.get_by_role("heading", name="验收用随访")).to_be_focused()
        expect(ask).to_have_value("合成未发问题")
        expect(note).to_have_value("合成未发近况")
        assert page.evaluate("Object.values({...localStorage, ...sessionStorage}).every(v => !v.includes('合成未发'))")


def test_patient_leave_warning_follows_only_unsent_text(browser, cadence):
    with patient_page(browser, cadence) as page:
        def would_prompt():
            return page.evaluate("!dispatchEvent(new Event('beforeunload', {cancelable: true}))")

        assert not would_prompt()
        page.get_by_role("button", name="给随访护士留言", exact=True).click()
        for label in ("我想问", "想请护士确认什么？", "想告诉护士的变化"):
            entry = page.get_by_label(label, exact=True)
            entry.fill("合成待补充")
            assert would_prompt()
            entry.fill("")
            assert not would_prompt()


def test_interrupted_open_keeps_the_case_label_and_queue_context_for_retry(browser, tmp_path):
    with desk(browser, tmp_path, "nurse") as page:
        row = page.get_by_role("region", name="患者队列").get_by_role("button", name="合成复诊").first
        label = row.inner_text().splitlines()[0]
        initial = row.inner_text()
        page.context.set_offline(True)
        try:
            row.click()
            expect(page.get_by_role("alert")).to_be_visible()
        finally:
            page.context.set_offline(False)
        expect(row).to_be_enabled()
        assert row.inner_text() == initial
        expect(row.get_by_text("待生成邀请", exact=True)).to_be_visible()
        row.click()
        expect(page.get_by_role("heading", name=label, exact=True)).to_be_visible()


def test_access_code_can_be_checked_then_remasked_and_corrected_in_place(browser, tmp_path):
    store = PilotStore(tmp_path / "entry.sqlite")
    _, key = store.issue_staff("合成操作员", "terminal")
    with voice_browser_server(store.path, None) as url, browser.new_context(viewport={"width": 320, "height": 568}) as phone:
        page = phone.new_page()
        page.goto(url)
        code = page.get_by_label("访问码", exact=True)
        expect(code).to_have_attribute("type", "password")
        code.fill("合成错误访问码")
        page.get_by_role("button", name="显示", exact=True).click(timeout=2000)
        expect(code).to_have_attribute("type", "text")
        code.press("Enter")
        expect(code).to_have_attribute("type", "password")
        error = page.get_by_role("alert")
        expect(error).to_be_in_viewport()
        expect(code).to_have_attribute("aria-invalid", "true")
        code.fill(key)
        expect(error).to_be_hidden()
        expect(page.locator("#access-error")).to_be_empty()
        code.press("Enter")
        expect(page.get_by_role("heading", name="医院随访终端", exact=True)).to_be_visible()
        expect(page.get_by_label("访问码", exact=True)).to_have_count(0)


def test_reading_size_persists_without_reloading_a_patient_draft(browser, cadence):
    with patient_page(browser, cadence) as page:
        question = page.get_by_label("我想问", exact=True)
        question.fill("合成患者暂存的问题")
        toggle = page.get_by_role("button", name="大字模式", exact=True)
        original = question.evaluate("el => parseFloat(getComputedStyle(el).fontSize)")
        toggle.tap()
        expect(toggle).to_have_attribute("aria-pressed", "true")
        expect(question).to_have_value("合成患者暂存的问题")
        assert question.evaluate("el => parseFloat(getComputedStyle(el).fontSize)") > original
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        question.fill("")
        page.reload()
        expect(toggle).to_have_attribute("aria-pressed", "true")
        toggle.press("Enter")
        expect(toggle).to_have_attribute("aria-pressed", "false")
        assert question.evaluate("el => parseFloat(getComputedStyle(el).fontSize)") == original
