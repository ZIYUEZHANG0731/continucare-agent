import sys

import pytest
from playwright.sync_api import expect
from test_previsit_specialty_browser import browser as browser  # noqa: PLC0414
from test_previsit_specialty_browser import cadence as cadence  # noqa: PLC0414
from test_previsit_specialty_browser import clinic as clinic  # noqa: PLC0414


def started_intake(clinic):
    doctor, phone, invitation, _ = clinic
    doctor.get_by_role("combobox", name="预问诊科室").select_option(label="呼吸科")
    doctor.get_by_role("button", name="确认发起本次预问诊").click()
    expect(doctor).to_contain_text("已发起本次呼吸科预问诊")
    phone.set_viewport_size({"width": 320, "height": 720})
    phone.goto(invitation)
    intake = phone.locator("#orthopedic-previsit")
    intake.get_by_text("呼吸科预问诊", exact=True).click()
    expect(intake.get_by_label("最近有什么变化？")).to_be_visible()
    return doctor, phone, intake


def test_slow_previsit_read_leaves_editor_and_selection_in_place(clinic):
    _, phone, intake = started_intake(clinic)
    editor = intake.get_by_label("最近有什么变化？")
    phone.evaluate("""() => {
      const send = window.fetch;
      window.fetch = (url, options) => {
        if (!url.endsWith("/previsit")) return send(url, options);
        window.fetch = send;
        return new Promise(resolve => { window.completePrevisitRead = () => resolve(send(url, options)); });
      };
    }""")
    intake.get_by_role("button", name="重新读取本次记录").click()
    phone.wait_for_function("typeof window.completePrevisitRead === 'function'")
    editor.fill("等待回执时继续填写合成近况。")
    editor.evaluate("node => node.setSelectionRange(2, 6)")
    expect(editor).to_be_focused()
    phone.evaluate("window.completePrevisitRead()")
    expect(intake).to_contain_text("已读取本次呼吸科记录")
    expect(editor).to_have_value("等待回执时继续填写合成近况。")
    expect(editor).to_be_focused()
    assert editor.evaluate("node => [node.selectionStart, node.selectionEnd]") == [2, 6]


def test_missing_previsit_answer_has_a_keyboard_link_to_the_field(clinic):
    _, phone, intake = started_intake(clinic)
    missing = intake.get_by_label("这次复诊最想解决什么？")
    result = intake.locator(":scope > p[role=status]")
    intake.get_by_role("button", name="提交给医生", exact=True).click()
    expect(result).to_contain_text("这次复诊，你最想解决什么？")
    expect(result).to_be_focused()
    link = intake.get_by_role("link", name="去填写这一项")
    engine = phone.context.browser.browser_type.name
    phone.keyboard.press("Alt+Tab" if engine == "webkit" and sys.platform == "darwin" else "Tab")
    expect(link).to_be_focused()
    phone.keyboard.press("Enter")
    expect(missing).to_be_focused()
    expect(missing).to_be_in_viewport()
    expect(intake.get_by_text("这次复诊最想解决什么？", exact=True)).to_be_in_viewport()
    missing.fill("核对合成记录")
    expect(link).to_have_count(0)
    intake.get_by_label("最近有什么变化？").fill("如常")
    intake.get_by_label("日常活动有什么变化？").fill("如常")
    intake.get_by_label("报告标题", exact=True).fill("合成原件")
    intake.get_by_role("button", name="提交给医生", exact=True).click()
    link.click()
    expect(intake.get_by_label("检查日期", exact=True)).to_be_focused()


@pytest.mark.parametrize("next_specialty", ["呼吸科", "肾内科"])
def test_new_previsit_keeps_only_same_specialty_old_draft_available_to_patient(clinic, next_specialty):
    doctor, phone, intake = started_intake(clinic)
    _, _, invitation, reschedule = clinic
    changes = intake.get_by_label("最近有什么变化？")
    saved, edited = "合成已保存的旧预约原文", "合成尚未保存的旧预约原文"
    changes.fill(saved)
    intake.get_by_role("button", name="保存草稿").click()
    expect(intake).to_contain_text("草稿已保存")
    changes.fill(edited)

    reschedule()
    doctor.page.reload()
    doctor.locator("summary").first.click()
    doctor.get_by_text("这个预约是另一次接诊", exact=True).click()
    doctor.get_by_role("combobox", name="预问诊科室").select_option(label=next_specialty)
    doctor.get_by_role("checkbox", name="已核对这是独立的新接诊").check()
    doctor.get_by_role("button", name="保留原资料并发起新接诊").click()
    expect(doctor).to_contain_text("已为新预约发起单独的预问诊")
    expect(doctor).not_to_contain_text(edited)

    phone.get_by_role("button", name="更新计划").click()
    expect(intake.get_by_text(next_specialty + "预问诊", exact=True)).to_be_visible()
    expect(changes).to_have_value("")
    expect(intake).to_contain_text("原预约有在本页填写但尚未保存的内容")
    recover = intake.get_by_text("查看原预约未保存的填写", exact=True)
    if next_specialty == "呼吸科":
        recover.click()
        expect(intake.get_by_text(edited, exact=True)).to_be_visible()
        expect(changes).to_have_value("")
    else:
        expect(recover).to_have_count(0)
        expect(intake).not_to_contain_text(edited)
    phone.get_by_role("button", name="退出", exact=True).click()
    expect(phone.get_by_role("heading", name="查看我的复诊安排")).to_be_visible()
    expect(phone.get_by_text(edited, exact=True)).to_have_count(0)
    phone.goto(invitation)
    intake.get_by_text(next_specialty + "预问诊", exact=True).click()
    expect(changes).to_have_value("")
    expect(recover).to_have_count(0)
