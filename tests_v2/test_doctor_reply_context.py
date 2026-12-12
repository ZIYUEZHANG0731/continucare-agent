from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414


@pytest.fixture
def reply_work(cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    doctor_id, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))

    def add_case(label, source):
        plan = {"kind": "check-appointment", "label": label, "instruction": "初版合成安排。",
                "provenance": "合成签发", "appointment": (day + timedelta(days=5)).isoformat(),
                "contact": "科室电话见出院小结"}
        visit = store.publish(doctor, plan, uuid4().hex, nurse=nurse_id)["id"]
        patient = store.login(store.release_invitation(nurse, visit, 1, uuid4().hex), role="patient")
        report = store.record_checkin(patient, visit, 1, "same", source, uuid4().hex)
        store.refer_checkin(nurse, visit, report)
        return plan, visit, report, patient

    return store, day, doctor_id, doctor_code, doctor, add_case


def open_desk(browser_context, origin, doctor_code, visit):
    page = browser_context.new_page()
    page.goto(origin + "/preparation?visit=" + visit)
    page.get_by_label("访问码", exact=True).fill(doctor_code)
    page.get_by_role("button", name="进入工作区", exact=True).click()
    return page


@pytest.mark.parametrize("change", ["plan_text", "earlier_date", "stopped"])
def test_doctor_reviews_retained_preparation_date_before_sending(reply_work, browser, change):
    store, day, _, doctor_code, doctor, add_case = reply_work
    plan, visit, report, patient = add_case("合成患者甲", "合成近况原话。")
    original_due = (day + timedelta(days=3)).isoformat()
    changed_due = (day + timedelta(days=1)).isoformat()
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 780}, has_touch=True,
    ) as context:
        page = open_desk(context, origin, doctor_code, visit)
        record = page.locator("#checkin-" + report)
        editor = record.get_by_label("写下给患者的近况回复", exact=True)
        editor.fill("原来的合成草稿。")
        record.get_by_text("附上复诊准备", exact=True).click()
        due = record.get_by_label("核对本次复诊安排的期限", exact=True)
        due.fill(original_due)
        if change == "stopped":
            store.withdraw(doctor, visit, 1)
        else:
            appointment = (day + timedelta(days=2)).isoformat() if change == "earlier_date" else plan["appointment"]
            store.replace(doctor, visit, 1, False, {**plan, "instruction": "新版合成安排。", "appointment": appointment})
        submit = record.get_by_role("button", name="回复这条近况", exact=True)
        with page.expect_response("**/checkins/reply") as rejected:
            submit.click()
        assert rejected.value.status == 409
        assert rejected.value.json()["code"] == "reply_plan_changed"
        editor.fill("重新核对期间编辑过的合成草稿。")
        confirm = record.get_by_role("button", name="已核对当前安排，继续编辑回复", exact=True)
        expect(submit).to_be_disabled()
        confirm.click()
        expect(editor).to_have_value("重新核对期间编辑过的合成草稿。")
        writes = []
        page.on("request", lambda req: writes.append(req.post_data_json)
                if req.method == "POST" and req.url.endswith("/checkins/reply") else None)
        if change == "stopped":
            expect(record.get_by_text(f"原准备期限 {original_due}", exact=False)).to_be_visible()
            expect(submit).to_be_disabled()
            record.get_by_role("button", name="移除复诊准备期限", exact=True).click()
            expected_due = None
        else:
            expect(due).to_have_value(original_due)
            expect(due).to_be_visible()
            expected_due = original_due
            if change == "earlier_date":
                expect(record.get_by_text("原期限不在当前安排的可选范围内", exact=False)).to_be_visible()
                submit.click()
                assert not writes
                assert not store.checkins(patient, visit)["entries"][0]["reply"]
                due.fill(changed_due)
                expected_due = changed_due
        assert not writes
        with page.expect_response("**/checkins/reply") as signed:
            submit.click()
        assert signed.value.ok
        assert [write.get("task_due") for write in writes] == [expected_due]
        assert store.checkins(patient, visit)["entries"][0]["reply"] == "重新核对期间编辑过的合成草稿。"
        if expected_due:
            assert store.checkin_reply_task(patient, visit, report, None)["due_day"] == expected_due


@pytest.mark.parametrize("change", ["plan", "assignment"])
def test_doctor_report_draft_survives_plan_update_only_for_same_assignment(reply_work, browser, change):
    store, _, original_id, doctor_code, doctor, add_case = reply_work
    plan, visit, _, _ = add_case("合成原患者", "合成近况原话。")
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        page = open_desk(context, origin, doctor_code, visit)
        editor = page.get_by_label("写下给患者的近况回复", exact=True)
        draft = "原负责医生留下的合成草稿。"
        editor.fill(draft)
        back = page.get_by_role("button", name="返回计划列表", exact=True)
        row = page.get_by_role("button", name="合成原患者", exact=False)
        back.click()
        row.click()
        expect(editor).to_have_value(draft)
        back.click()

        if change == "assignment":
            incoming_id, _ = store.issue_staff("合成接手医生", "doctor")
            _, terminal_code = store.issue_staff("合成终端", "terminal")
            terminal = store.login(terminal_code)
            for owner in (incoming_id, original_id):
                basis = next(item["doctor_basis"] for item in store.terminal_status(terminal)["visits"]
                             if item["id"] == visit)
                store.terminal_reassign(terminal, visit, "doctor", owner, basis, uuid4().hex)
        store.replace(doctor, visit, 1, False, {**plan, "instruction": "只改正文的新版合成安排。"})
        row.click()
        review = page.get_by_role("button", name="已核对当前安排，继续编辑回复", exact=True)
        submit = page.get_by_role("button", name="回复这条近况", exact=True)
        if change == "plan":
            expect(editor).to_have_value(draft)
            expect(review).to_be_visible()
            expect(submit).to_be_disabled()
        else:
            expect(editor).to_have_value("")
            expect(review).to_have_count(0)
            expect(submit).to_be_enabled()


def test_next_doctor_reply_shows_patient_and_source_beside_focused_editor(reply_work, browser):
    store, _, _, doctor_code, _, add_case = reply_work
    _, first, first_report, _ = add_case("合成患者甲", "合成甲的原话。")
    source_start = "合成乙的独立近况。"
    source = source_start + "用于检查较长患者原话会如何出现在窄屏的合成段落。" * 10
    _, second, second_report, _ = add_case("合成患者乙", source)
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 780}, has_touch=True,
    ) as context:
        page = open_desk(context, origin, doctor_code, first)
        page.get_by_label("写下给患者的近况回复", exact=True).fill("合成甲的署名回复。")
        page.get_by_role("button", name="回复这条近况", exact=True).click()
        receipt = page.locator("#report-reply-" + first_report)
        receipt.get_by_role("button", name="打开下一位的待回复近况", exact=True).click()
        record = page.locator("#checkin-" + second_report)
        editor = record.get_by_label("写下给患者的近况回复", exact=True)
        expect(editor).to_be_focused()
        expect(editor).to_be_in_viewport()
        expect(record.get_by_text("发送前患者看不到草稿，退出账号会清除草稿。", exact=True)).to_be_in_viewport()
        expect(record.get_by_text("合成患者乙", exact=True)).to_be_in_viewport()
        expect(record.get_by_text(source_start, exact=False).last).to_be_in_viewport(ratio=1)
        expect(page).to_have_url(origin + "/preparation?visit=" + second)
        record.get_by_role("link", name="查看完整患者自述", exact=True).click()
        expect(record).to_be_focused()
        expect(record.get_by_text(source, exact=True)).to_be_in_viewport()
