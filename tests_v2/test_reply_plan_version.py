from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared scenario clock


@pytest.mark.parametrize("work", ["report", "correction", "trend"])
def test_doctor_must_check_the_current_plan_before_signing_a_retained_reply(browser, cadence, work):
    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    day = move(0, 8).date()
    initial = {"kind": "check-appointment", "label": "合成待核对计划", "instruction": "初版合成安排。",
               "provenance": "合成签署", "appointment": (day + timedelta(days=4)).isoformat(),
               "contact": "010-55550123"}
    visit = store.publish(doctor, initial, uuid4().hex, nurse=nurse_id)["id"]
    if work == "trend":
        scheduler.sign(doctor, visit, fields)
    patient = store.login(store.release_invitation(nurse, visit, 1, uuid4().hex), role="patient")
    move(0, 10)
    report = store.record_checkin(patient, visit, 1, "worse", "第一笔合成近况。", uuid4().hex)
    if work == "trend":
        move(1, 10)
        store.record_checkin(patient, visit, 1, "worse", "第二笔合成近况。", uuid4().hex)
        task = scheduler.status(doctor, visit)["tasks"][0]
        focus = "#cadence-work-" + task["id"]
        editor_label = "如需回复患者，可写在这里"
        submit_label, route = "确认复核", "**/cadence/action"
    elif work == "correction":
        correction = store.amend_checkin(patient, visit, report, "", "same", "更正的合成近况。", uuid4().hex)
        store.act_on_amendment(nurse, visit, report, correction, "refer", "")
        focus = "#checkin-" + report
        editor_label = "写下给患者的更正回复"
        submit_label, route = "回复这次更正", "**/checkins/amend/action"
    else:
        store.refer_checkin(nurse, visit, report)
        focus = "#checkin-" + report
        editor_label = "写下给患者的近况回复"
        submit_label, route = "回复这条近况", "**/checkins/reply"

    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 1280 if work == "trend" else 320, "height": 800}, has_touch=work != "trend",
    ) as browser_context:
        page = browser_context.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(doctor_code)
        page.get_by_role("button", name="进入工作区").click()
        record = page.locator(focus)
        editor = record.get_by_label(editor_label)
        approve = record.get_by_role("button", name=submit_label, exact=True)
        draft = "请保留这段医生手写的合成草稿。"
        editor.fill(draft)
        if work == "trend":
            store.withdraw(doctor, visit, 1)
            expected = {"revision": "1", "stopped": "1"}
        else:
            store.replace(doctor, visit, 1, False, {**initial, "instruction": "新版合成安排。"})
            expected = {"revision": "2", "stopped": "0"}
        with page.expect_response(route) as rejected:
            approve.click()
        assert rejected.value.status == 409
        assert rejected.value.json()["code"] == "reply_plan_changed"
        assert rejected.value.request.post_data_json["revision"] == "1"
        assert rejected.value.request.post_data_json["stopped"] == "0"
        assert scheduler.status(patient, visit)["replies"] == []
        assert not any(row.get("reply") or any(item.get("reply") for item in row.get("amendments", []))
                       for row in store.checkins(patient, visit)["entries"])
        rereview = record.get_by_role("button", name="已核对当前安排，继续编辑回复", exact=True)
        expect(rereview).to_be_visible()
        expect(approve).to_be_disabled()
        expect(editor).to_have_value(draft)
        capture(page, "doctor-plan-version-blocks-" + work, full_page=False)
        rereview.click()
        updated = "医生已核对当前计划，并改写了合成回复。"
        editor.fill(updated)
        with page.expect_response(route) as signed:
            approve.click()
        assert signed.value.ok
        assert {key: signed.value.request.post_data_json[key] for key in expected} == expected
        payload = signed.value.request.post_data_json
        headers = {"Origin": address}
        assert browser_context.request.post(signed.value.url, data=payload, headers=headers).ok
        changed = {**payload, "revision": "3"}
        assert browser_context.request.post(signed.value.url, data=changed, headers=headers).status == 409
        if work == "trend":
            assert [reply["message"] for reply in scheduler.status(patient, visit)["replies"]] == [updated]
        elif work == "correction":
            assert store.checkins(patient, visit)["entries"][0]["amendments"][0]["reply"] == updated
        else:
            assert store.checkins(patient, visit)["entries"][0]["reply"] == updated


def test_original_reply_remains_editable_after_a_failed_send_and_a_new_plan(browser, cadence, monkeypatch):
    from continucare_v2.pilot_store import PilotStore
    from continucare_v2.store import WorkflowError

    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    day = move(0, 10).date()
    initial = {"kind": "check-appointment", "label": "合成回执恢复", "instruction": "初版合成安排。",
               "provenance": "合成签署", "appointment": (day + timedelta(days=4)).isoformat(),
               "contact": "010-55550123"}
    visit = store.publish(doctor, initial, uuid4().hex, nurse=nurse_id)["id"]
    patient = store.login(store.release_invitation(nurse, visit, 1, uuid4().hex), role="patient")
    report = store.record_checkin(patient, visit, 1, "same", "合成近况。", uuid4().hex)
    store.refer_checkin(nurse, visit, report)
    original = PilotStore.reply_checkin

    def reply(self, *args, **kwargs):
        if kwargs.get("expected_plan", (0,))[0] == 1:
            raise WorkflowError(503, "合成提交中断")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PilotStore, "reply_checkin", reply)
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 320, "height": 780}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(doctor_code)
        page.get_by_role("button", name="进入工作区").click()
        record = page.locator("#checkin-" + report)
        editor = record.get_by_label("写下给患者的近况回复")
        approve = record.get_by_role("button", name="回复这条近况", exact=True)
        draft = "提交前断线的合成原稿。"
        editor.fill(draft)
        with page.expect_response("**/checkins/reply") as rejected:
            approve.click()
        assert rejected.value.status == 503
        prior_request = rejected.value.request.post_data_json["request_id"]
        store.replace(doctor, visit, 1, False, {**initial, "instruction": "新版合成安排。"})
        record.get_by_role("button", name="核对本次回复", exact=True).click()
        record.get_by_role("button", name="结束旧提交", exact=True).click()
        rereview = record.get_by_role("button", name="已核对当前安排，继续编辑回复", exact=True)
        expect(rereview).to_be_visible()
        expect(editor).to_have_value(draft)
        expect(approve).to_be_disabled()
        assert store.checkin_reply_receipt(doctor, visit, prior_request) == {"saved": False, "closed": True}
        assert not store.checkins(patient, visit)["entries"][0]["reply"]
        rereview.click()
        with page.expect_response("**/checkins/reply") as committed:
            approve.click()
        assert committed.value.ok and committed.value.request.post_data_json["request_id"] != prior_request
        assert store.checkins(patient, visit)["entries"][0]["reply"] == draft
