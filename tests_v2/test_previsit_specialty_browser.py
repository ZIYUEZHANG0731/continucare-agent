from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_previsit_transfer_policy import record

from continucare_v2.previsit_transfer import TransferReview


@pytest.fixture
def clinic(browser, cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    _, key = store.issue_staff("合成医生", "doctor")
    nurse, nurse_key = store.issue_staff("合成护士", "nurse")
    physician = store.login(key)
    day = move(0, 8).date()
    plan = {"kind": "check-appointment", "label": "合成门诊", "appointment": day.isoformat(),
            "instruction": "合成安排", "contact": "合成科室", "provenance": "纸面"}
    visit = store.publish(physician, plan, uuid4().hex, nurse=nurse)["id"]
    invite = store.release_invitation(store.login(nurse_key), visit, 1, uuid4().hex)

    def reschedule():
        store.replace(physician, visit, 1, False, {**plan, "appointment": (day + timedelta(days=2)).isoformat()}, None)

    with voice_browser_server(store.path, None) as address, browser.new_context() as staff, \
            browser.new_context(viewport={"width": 360, "height": 740}, has_touch=True) as mobile:
        doctor = staff.new_page()
        doctor.goto(address + "/preparation")
        doctor.get_by_label("访问码", exact=True).fill(key)
        doctor.get_by_role("button", name="进入工作区", exact=True).click()
        doctor.get_by_role("button", name="合成门诊").click()
        panel = doctor.locator("#orthopedic-previsit")
        panel.locator("summary").first.click()
        yield panel, mobile.new_page(), address + "/preparation#invite=" + invite, reschedule


def test_doctor_selects_specialty_for_one_round(clinic):
    doctor, phone, invitation, reschedule = clinic
    choice = doctor.get_by_role("combobox", name="预问诊科室")
    expect(choice).to_have_value("orthopedics")
    expect(choice.locator("option")).to_have_text(["骨科", "心内科", "内分泌科", "呼吸科", "肾内科"])
    choice.select_option(label="心内科")
    doctor.get_by_role("button", name="确认发起本次预问诊").click()
    expect(doctor).to_contain_text("已发起本次心内科预问诊")
    expect(choice).to_have_count(0)
    phone.goto(invitation)
    patient = phone.locator("#orthopedic-previsit")
    patient.get_by_text("心内科预问诊", exact=True).click()
    expect(patient).to_contain_text("心内科复诊查看")
    expect(patient).not_to_contain_text("骨科")
    value = patient.get_by_label("一次家庭血压、心率或体重读数")
    value.fill("合成读数，见记录本")
    patient.get_by_role("button", name="重新读取本次记录").click()
    expect(patient).to_contain_text("已读取本次心内科记录")
    expect(value).to_have_value("合成读数，见记录本")
    patient.get_by_role("button", name="保存草稿").click()
    expect(patient).to_contain_text("草稿已保存")
    doctor.get_by_role("button", name="重新读取本次记录").click()
    expect(doctor).to_contain_text("已读取本次心内科记录")
    expect(doctor).not_to_contain_text("合成读数")
    phone.reload()
    patient.get_by_text("心内科预问诊", exact=True).click()
    expect(value).to_have_value("合成读数，见记录本")
    patient.get_by_label("这次复诊最想解决什么？").fill("核对合成记录")
    expect(patient).to_contain_text("最近的感受或家中记录有哪些变化")
    patient.get_by_label("最近有什么变化？").fill("如常")
    patient.get_by_label("日常活动有什么变化？").fill("没有变化")
    patient.get_by_role("checkbox", name="同意保留医生确认的事项").check()
    patient.get_by_role("button", name="提交给医生", exact=True).click()
    expect(patient).to_contain_text("本次资料已交给医生")
    value.fill("更新合成读数")
    expect(patient).to_contain_text("请核对填写和纸面资料")
    value.fill("合成读数，见记录本")
    expect(patient).to_contain_text("本次资料已提交，请等待接诊医生核对")

    doctor.page.get_by_role("button", name="返回计划列表").click()
    doctor.page.get_by_role("button", name="合成门诊").filter(has_text="心内科待接诊").click()
    expect(doctor).to_contain_text("合成读数，见记录本")
    expect(doctor).not_to_contain_text("骨科")
    rating = doctor.get_by_role("combobox", name="补充记录反馈")
    expect(rating).to_have_value("")
    expect(rating.locator("option")).to_have_text([
        "暂不评价", "现有记录已足够", "建议补问 · 这次测量的时间", "建议补问 · 测量时的活动或休息情况",
    ])
    rating.select_option(label="建议补问 · 这次测量的时间")
    doctor.get_by_label("本次报告核对来源").select_option("none")
    doctor.get_by_label("本次接诊记录", exact=True).fill("合成接诊记录")
    doctor.get_by_label("下次复诊可查看的确认事项（选填）").fill("下次带合成记录本")
    doctor.get_by_role("checkbox", name="我已完成本次接诊").check()
    with doctor.page.expect_request("**/previsit/sign") as request:
        doctor.get_by_role("button", name="签署本次接诊记录").click()
    assert request.value.post_data_json["feedback"] == "pressure_when"
    expect(doctor).to_contain_text("本次接诊已签署")
    phone.reload()
    patient.locator("summary").first.click()
    expect(patient.get_by_role("region", name="已签署的心内科接诊记录")).to_contain_text("合成接诊记录")
    expect(patient).not_to_contain_text("建议补问")

    reschedule()
    phone.reload()
    patient.locator("summary").first.click()
    patient.get_by_text("把纸面随访接到新档案", exact=True).click()
    issue = patient.get_by_role("button", name="生成接续码")
    issue.focus()
    doctor.page.reload()
    doctor.locator("summary").first.click()
    expect(choice).to_have_value("cardiology")
    choice.select_option(label="肾内科")
    doctor.get_by_role("button", name="确认发起下一次预问诊").click()
    expect(doctor).to_contain_text("已发起本次肾内科预问诊")
    with phone.expect_response("**/previsit/handoff-code") as rejected:
        issue.click()
    assert rejected.value.status == 409
    expect(patient).to_contain_text("接诊轮次已变更")
    expect(patient.get_by_label("完整接续码", exact=True)).to_have_count(0)
    phone.reload()
    patient.get_by_text("肾内科预问诊", exact=True).click()
    expect(patient.get_by_label("一次体重记录和原有单位")).to_have_value("")
    expect(value).to_have_count(0)
    expect(patient).not_to_contain_text("合成记录本")
    expect(patient.get_by_role("checkbox", name="同意保留医生确认的事项")).not_to_be_checked()


def test_optional_hint_while_editing_yields_to_required_paper_and_urgent_notices(clinic, cadence):
    doctor, phone, invitation, _ = clinic
    doctor.get_by_role("combobox", name="预问诊科室").select_option(label="内分泌科")
    doctor.get_by_role("button", name="确认发起本次预问诊").click()
    expect(doctor).to_contain_text("已发起本次内分泌科预问诊")

    store = cadence[2].store
    _, key = store.issue_staff("合成审核终端", "terminal")
    token = store.login(key)
    review = TransferReview(store)
    for source in ("cardiology", "nephrology"):
        record(review, source, ["value"], "when")
        record(review, source, ["value", "when"])
        record(review, source, ["context"])
    def change(operation):
        target = next(item for item in review.read(token)["profiles"] if item["specialty"] == "endocrinology")
        review.change(token, target["specialty"], operation, target["basis"], uuid4().hex)

    change("enable")

    phone.goto(invitation)
    patient = phone.locator("#orthopedic-previsit")
    patient.get_by_text("内分泌科预问诊", exact=True).click()
    group = patient.get_by_role("group", name="内分泌科补充记录（选填）")
    expect(group.get_by_role("textbox")).to_have_count(3)
    assert phone.evaluate("document.documentElement.scrollWidth <= innerWidth")
    hint = group.get_by_role("status")
    group.get_by_label("一次血糖读数和原有单位").fill("合成读数")
    patient.get_by_label("这次复诊最想解决什么？").fill("核对记录本")
    patient.get_by_label("最近有什么变化？").fill("如常")
    expect(hint).not_to_be_visible()
    patient.get_by_label("日常活动有什么变化？").fill("没有变化")
    expect(hint).to_contain_text("可以补充这次血糖测量的时间")
    expect(hint).to_contain_text("可以直接提交")
    daily = patient.get_by_label("日常活动有什么变化？")
    for operation, visible in (("pause", False), ("enable", True)):
        change(operation)
        with phone.expect_response("**/cadence", timeout=16000):
            phone.bring_to_front()
        expect(hint).to_be_visible(visible=visible)
        expect(daily).to_be_focused()
        expect(daily).to_have_value("没有变化")
    group.get_by_label("这次血糖测量的时间").fill("昨天")
    expect(hint).not_to_be_visible()
    group.get_by_label("这次血糖测量的时间").fill("")
    patient.get_by_label("报告标题", exact=True).fill("合成纸面资料")
    expect(patient).to_contain_text("请对照原件补上检查日期")
    expect(hint).not_to_be_visible()
    patient.get_by_role("button", name="提交给医生", exact=True).click()
    result = patient.locator(":scope > p[role='status']")
    expect(result).to_contain_text("请对照原件补上检查日期")
    expect(result).to_be_focused()
    expect(patient.get_by_text("请对照原件补上检查日期", exact=False)).to_have_count(1)
    patient.get_by_label("报告标题", exact=True).fill("")
    expect(patient).not_to_contain_text("请对照原件补上检查日期")
    expect(hint).to_be_visible()
    value = group.get_by_label("一次血糖读数和原有单位")
    value.fill("突然喘，不 上气")
    expect(hint).not_to_be_visible()
    value.fill("合成读数")
    expect(hint).to_be_visible()
    patient.get_by_label("想问医生的问题（选填）").fill("突然呼吸困难，能等到复诊再提吗？")
    expect(hint).not_to_be_visible()
    patient.get_by_role("button", name="保存草稿").click()
    expect(patient.get_by_role("alert")).to_be_visible()
    expect(hint).not_to_be_visible()
    patient.get_by_label("想问医生的问题（选填）").fill("")
    patient.get_by_role("button", name="保存草稿").click()
    expect(patient.get_by_role("alert")).to_have_count(0)
    expect(hint).to_be_visible()
    patient.get_by_role("button", name="提交给医生", exact=True).click()
    expect(patient).to_contain_text("本次资料已交给医生")
    expect(hint).not_to_be_visible()


def test_new_appointment_preserves_respiratory_draft_only_for_patient(clinic):
    doctor, phone, invitation, reschedule = clinic
    choice = doctor.get_by_role("combobox", name="预问诊科室")
    choice.select_option(label="呼吸科")
    doctor.get_by_role("button", name="确认发起本次预问诊").click()
    expect(doctor).to_contain_text("已发起本次呼吸科预问诊")
    phone.goto(invitation)
    patient = phone.locator("#orthopedic-previsit")
    patient.get_by_text("呼吸科预问诊", exact=True).click()
    breathing = patient.get_by_label("一次呼吸情况、血氧或峰流速记录")
    breathing.fill("只保存在原预约的合成记录")
    patient.get_by_role("button", name="保存草稿").click()
    expect(patient).to_contain_text("草稿已保存")

    reschedule()
    doctor.page.reload()
    doctor.locator("summary").first.click()
    doctor.get_by_text("这个预约是另一次接诊", exact=True).click()
    expect(choice).to_have_value("respiratory")
    doctor.get_by_role("checkbox", name="已核对这是独立的新接诊").check()
    doctor.get_by_role("button", name="保留原资料并发起新接诊").click()
    expect(doctor).to_contain_text("已为新预约发起单独的预问诊")
    expect(doctor).not_to_contain_text("只保存在原预约的合成记录")
    phone.reload()
    patient.get_by_text("呼吸科预问诊", exact=True).click()
    expect(breathing).to_have_value("")
    history = patient.locator("details").filter(has_text="保留在原预约的资料")
    history.get_by_text("保留在原预约的资料", exact=True).click()
    history.locator("details summary").click()
    expect(patient.get_by_text("未提交的草稿", exact=True)).to_be_visible()
    expect(patient.get_by_text("只保存在原预约的合成记录", exact=True)).to_be_visible()
