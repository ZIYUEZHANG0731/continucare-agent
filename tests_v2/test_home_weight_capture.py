from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import interrupt_report, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_entry import team_case


@pytest.mark.parametrize(("unit", "change_plan"), [("kg", False), ("jin", True)])
def test_weight_is_editable_and_independent_of_the_patients_scheduled_checkin(browser, cadence, unit, change_plan):
    sign, move, scheduler = cadence
    today = move(0, 8).date()
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成体重随访医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成体重随访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    fields = {"kind": "check-appointment", "instruction": "这是一份合成安排。", "contact": "010-55550123",
              "provenance": "合成安排", "appointment": (today + timedelta(days=7)).isoformat()}
    visit = store.publish(doctor, {**fields, "label": "验收用居家体重随访"}, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, sign)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    session = store.login(invite, role="patient")
    store.detail(session, visit)
    move(0, 10)
    measurement_day = (today - timedelta(days=1)).isoformat()
    measured = measurement_day + "T07:45"

    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True, locale="zh-CN") as device,
    ):
        page = device.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        due = page.get_by_role("link", name="填写今天的签到", exact=True)
        expect(due).to_be_visible()
        page.get_by_text("记录一次居家体重", exact=True).click(timeout=2_500)
        panel = page.locator("#home-weight-panel")
        reading = panel.get_by_label("体重秤读数", exact=True)
        measure_unit = panel.get_by_label("体重秤显示的单位", exact=True)
        time = panel.get_by_label("称重时间（北京时间）", exact=True)
        action = panel.get_by_role("button", name="加到独立近况", exact=True)
        report = page.get_by_label("想告诉护士的变化", exact=True)
        initial = "这是我刚写好的合成近况。"
        report.fill(initial)
        reading.fill("６３．１０" if unit == "kg" else "126.20")
        expect(measure_unit).to_have_value("")
        measure_unit.select_option(unit)
        time.fill(measured)
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        assert not store.checkins(nurse, visit)["entries"]
        if change_plan:
            reading.focus()
            store.replace(doctor, visit, 1, False, {**fields, "instruction": "合成新版随访。"})
            expect(panel.get_by_role("status")).to_contain_text("已保留你填的读数", timeout=9_000)
            expect(action).to_be_disabled()
            page.get_by_role("region", name="近况记录").get_by_role("button", name="打开最新随访安排", exact=True).click()
            expect(reading).to_have_value("126.20")
            expect(measure_unit).to_have_value("jin")
            expect(time).to_have_value(measured)
            expect(report).to_have_value(initial)

        action.click()
        expect(report).to_be_focused()
        expected = "居家体重 " + measured.replace("T", " ") + "（北京时间）\n读数 " + ("63.10 kg" if unit == "kg" else "126.20 斤")
        expect(report).to_have_value(initial + "\n\n" + expected)
        assert not store.checkins(nurse, visit)["entries"]

        if not change_plan:
            interrupt_report(page, "/checkins", lose_receipt=True)
        with page.expect_request(lambda req: req.method == "POST" and req.url.endswith("/checkins")) as submitted:
            page.get_by_role("button", name="提交近况", exact=True).click()
        payload = submitted.value.post_data_json
        assert payload["separate"] == "1" and payload["body"].endswith(expected)
        if not change_plan:
            receipt = page.get_by_role("region", name="本次近况提交")
            expect(receipt).to_contain_text("提交结果待确认")
            receipt.get_by_role("button", name="重试这次提交").click()
            expect(due).to_be_visible()
        expect(page.get_by_role("region", name="近况记录")).to_contain_text("读数 " + ("63.10 kg" if unit == "kg" else "126.20 斤"))
        entries = store.checkins(nurse, visit)["entries"]
        assert len(entries) == 1 and entries[0]["body"].endswith(expected)
        if not change_plan:
            state = scheduler.status(session, visit)
            assert state["today"]["stage"] == "due"
        store.refer_checkin(nurse, visit, entries[0]["id"])
        doctor_entry = store.checkins(doctor, visit)["entries"][0]
        assert doctor_entry["body"].endswith(expected)


def test_weight_added_from_todays_checkin_stays_with_that_checkin(browser, cadence):
    sign, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, nurse, *_ = team_case(store, day, scheduler, sign)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    move(0, 10)
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 390, "height": 800}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        page.get_by_role("link", name="填写今天的近况", exact=True).click()
        page.get_by_text("记录一次居家体重", exact=True).click()
        panel = page.locator("#home-weight-panel")
        expect(panel.get_by_role("button", name="加到独立近况", exact=True)).to_have_count(0, timeout=1_500)
        panel.get_by_label("体重秤读数").fill("63.20")
        panel.get_by_label("体重秤显示的单位").select_option("kg")
        panel.get_by_label("称重时间（北京时间）").fill((day - timedelta(days=1)).isoformat() + "T07:45")
        panel.get_by_role("button", name="加到近况草稿", exact=True).click()
        page.get_by_label("和上次比怎么样？").select_option("same")
        with page.expect_request("**/cadence/report") as sent:
            page.get_by_role("button", name="提交近况", exact=True).click()
        assert sent.value.post_data_json["day"] == day.isoformat()
        assert "separate" not in sent.value.post_data_json
        expect(page.get_by_role("heading", name="今天已记录")).to_be_visible()
        [entry] = store.checkins(nurse, visit)["entries"]
        assert "63.20 kg" in entry["body"]
