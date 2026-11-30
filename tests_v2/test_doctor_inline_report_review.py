from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414


@pytest.mark.parametrize("interruption", ["none", "other-draft", "first-read-503"])
def test_doctor_rechecks_an_amendment_without_first_submitting_the_outdated_report(browser, cadence, interruption):
    _, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    _, doctor_key = store.issue_staff("合成当班医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成责任护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成更新近况", "instruction": "合成出院计划。",
        "provenance": "合成签署", "contact": "010-55550123", "appointment": (day + timedelta(days=5)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    original = store.record_checkin(patient, visit, 1, "worse", "第一次合成病情说明。", uuid4().hex)
    store.refer_checkin(nurse, visit, original)
    another = None
    if interruption == "other-draft":
        another = store.record_checkin(patient, visit, 1, "same", "未更正的另一份合成报告。", uuid4().hex)
        store.refer_checkin(nurse, visit, another)
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 390, "height": 820}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(origin + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        record = page.locator("#checkin-" + original)
        editor = record.get_by_label("写下给患者的近况回复")
        draft = "合成手写草稿，正在核对前次近况。"
        editor.fill(draft)
        editor.evaluate("node => { window.draftNode = node; node.setSelectionRange(4, 8); }")
        previous_submit = record.get_by_role("button", name="回复这条近况", exact=True)
        if another:
            page.locator("#checkin-" + another).get_by_label("写下给患者的近况回复").fill("暂时在写另一条。")
        if interruption == "first-read-503":
            page.evaluate("""() => {
              const real = window.fetch;
              window.fetch = (url, options) => {
                if (url.endsWith('/checkins') && !options.method) {
                  window.fetch = real;
                  return Promise.resolve(new Response("{}", {status:503}));
                }
                return real(url, options);
              };
            }""")
        revised = "患者补充的合成说明，需要核对。"
        amendment = store.amend_checkin(patient, visit, original, "", "same", revised, uuid4().hex)
        if another:
            expect(page.locator("#checkin-read-status")).to_contain_text("近况有更新", timeout=8_500)
            editor.focus()
        if interruption == "first-read-503":
            expect(page.locator("#checkin-read-status")).to_contain_text("暂时无法读取", timeout=8_500)
        sent = []
        page.on("request", lambda req: sent.append(req.url) if req.method == "POST" and req.url.endswith(
            ("/checkins/reply", "/checkins/amend/action")) else None)
        review = record.get_by_role("button", name="查看最新近况", exact=True)
        expect(review).to_be_visible(timeout=8_500)
        expect(previous_submit).to_be_disabled()
        assert editor.evaluate("node => node === window.draftNode && node.selectionStart === 4 && node.selectionEnd === 8")
        expect(editor).to_be_focused()
        assert not sent
        review.click()
        expect(record.get_by_text(revised, exact=True)).to_be_visible()
        latest = record.get_by_label("写下给患者的更正回复")
        expect(latest).to_have_value(draft)
        assert latest.evaluate("node => node.selectionStart === 4 && node.selectionEnd === 8")
        confirm = record.get_by_role("button", name="已核对更正，继续编辑回复", exact=True)
        expect(confirm).to_be_focused()
        confirm.click()
        latest.fill("核对更正后的合成回复。")
        with page.expect_response("**/checkins/amend/action") as wrote:
            record.get_by_role("button", name="回复这次更正", exact=True).click()
        assert wrote.value.ok and wrote.value.request.post_data_json["amendment"] == amendment
        expect(page.locator("#report-reply-" + original + "-" + amendment)).to_contain_text("核对更正后的合成回复。")
        assert len(sent) == 1
