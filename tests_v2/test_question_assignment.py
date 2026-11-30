from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_team import question_assignment
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send

from continucare_v2.pilot_store import PilotStore, local_day


@pytest.mark.parametrize(("role", "lost_suggested"), [
    ("nurse", False), ("doctor", False), ("nurse", True),
], ids=["nurse", "doctor", "uncertain-suggested-reply"])
def test_question_answer_waits_for_a_new_note_after_assignment_returns(tmp_path, browser, role, lost_suggested):
    store = PilotStore(tmp_path / "synthetic-question-assignment.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    _, terminal_key = store.issue_staff("合成医院终端", "terminal")
    successor, _ = store.issue_staff("合成接班人员", role)
    doctor, nurse, terminal = map(store.login, (doctor_key, nurse_key, terminal_key))
    original_owner, original_key = (nurse_id, nurse_key) if role == "nurse" else (doctor_id, doctor_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成留言病例", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "科室电话见出院小结",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    question = "报告没出，我在哪查？" if lost_suggested else "合成病例请帮忙核对复诊安排。"
    store.advance(patient, visit, 1, 0, uuid4().hex, "ask", question)
    if role == "doctor":
        store.escalate(nurse, visit, 1, 1)

    def transfer(recipient):
        with store.tx() as db:
            basis = db.execute(f"SELECT {role}_basis FROM followup_staffing_current WHERE id=?", (visit,))
            current = basis.fetchone()[0]
        store.terminal_reassign(terminal, visit, role, recipient, current, uuid4().hex)

    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 720}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(address)
        page.get_by_label("访问码", exact=True).fill(original_key)
        page.get_by_role("button", name="进入工作区").click()
        page.get_by_role("button", name="合成留言病例", exact=False).click()
        field = page.get_by_label("发给患者的回复")
        old_note = "原来拟在第一次当班时提交的合成人工回复。"
        field.fill(old_note)
        if lost_suggested:
            page.get_by_role("button", name="起草回复", exact=True).click()
            page.get_by_role("button", name="加入回复草稿", exact=True).click()
            expect(field).not_to_have_value(old_note)
            assert "请把要查的检查名称" in field.input_value()
        page.evaluate("""drop => {
          const original = window.fetch;
          window.fetch = (url, options) => {
            if (!url.endsWith('/action') || options?.method !== 'POST') return original(url, options);
            window.fetch = original;
            return new Promise((resolve, reject) => {
              document.documentElement.dataset.answerHeld = 'true';
              window.releaseSyntheticAnswer = () => original(url, options).then(response => {
                if (drop) reject(new TypeError('Synthetic failure receiving response'));
                else resolve(response);
              }, reject);
            });
          };
        }""", lost_suggested)
        send = page.get_by_role("button", name="发送给患者", exact=True)
        send.click()
        expect(page.locator("html")).to_have_attribute("data-answer-held", "true")
        transfer(successor)
        transfer(original_owner)
        with page.expect_response("**/action") as pending:
            page.evaluate("window.releaseSyntheticAnswer()")
        assert pending.value.status == 409
        assert store.detail(patient, visit)["task"]["status"] == "waiting"
        notice = page.get_by_role("region", name="医护答复回执")
        if lost_suggested:
            expect(notice).to_contain_text("回复发送结果待核对")
            notice.get_by_role("button", name="核对本次回复").click()
            expect(notice).to_contain_text("原请求未保存")
        expect(notice).to_contain_text("接手授权有变化")
        notice.get_by_role("button", name="重新读取问单").click()
        expect(field).to_have_value(old_note)
        expect(field).to_be_focused()
        final_note = "重新核对问单后发出的合成回复。"
        field.fill(final_note)
        with page.expect_response("**/action") as confirmed:
            send.click()
        assert confirmed.value.status == 200
        signed = [event["detail"] for event in store.detail(patient, visit)["task"]["events"]
                  if event["action"] == "answer"]
        assert signed == [final_note]


def test_grant_reissued_for_same_nurse_invalidates_old_question_proof_but_keeps_saved_receipt(team):
    patient, nurse, _, terminal, path, _, _, _ = team
    action, draft = path + "/action", path + "/question-draft"
    assert send(patient, action, {
        "revision": "1", "version": "0", "action": "ask", "detail": "复诊几点到？", "request_id": uuid4().hex,
    }).is_success
    basis = {"revision": "1", "version": "1"}
    initial = question_assignment(nurse, path)
    prior = send(nurse, draft, {**basis, **initial}).json()
    assert "09:40" in prior["text"]
    request = {**basis, "action": "answer", "detail": prior["text"], "request_id": uuid4().hex}
    actor = nurse.get("/api/visits").json()["actor"]["id"]
    grant = {"account": actor, "subject": "TEST-A"}

    def renew():
        assert send(terminal, "/api/terminal/scope", {**grant, "label": ""}).is_success
        assert nurse.get(path + "/checkins").status_code == 404
        assert send(terminal, "/api/terminal/scope", {**grant, "label": "合成患者"}).is_success

    renew()
    fresh = question_assignment(nurse, path)
    assert fresh != initial
    for route, fields in ((action, request), (path + "/escalate", basis), (draft, basis)):
        for assignment in ({}, initial):
            failure = send(nurse, route, {**fields, **assignment})
            assert failure.status_code == 409 and failure.json()["code"] == "question_assignment_changed"
    assert send(nurse, action, {**request, **fresh, "draft_basis": prior["basis"]}).status_code == 409
    assert patient.get(path).json()["task"]["status"] == "waiting"
    receipt = {"request_id": request["request_id"], **initial}
    assert send(nurse, path + "/question-answer-receipt", receipt).json() == {"saved": False, "assignment_changed": True}
    prepared = send(nurse, draft, {**basis, **fresh}).json()
    assert prepared["text"] == prior["text"] and prepared["basis"] != prior["basis"]
    signed = {**request, **fresh, "draft_basis": prepared["basis"]}
    assert send(nurse, action, signed).json() == {"saved": True}
    renew()
    assert send(nurse, action, signed).json() == {"saved": True}
    assert send(nurse, action, {**signed, "detail": "不是刚保存的原文。"}).status_code == 409
    saved = send(nurse, path + "/question-answer-receipt", receipt).json()
    assert saved["saved"] and (saved["revision"], saved["sequence"]) == (1, 2)
    events = patient.get(path).json()["task"]["events"]
    assert [item["detail"] for item in events if item["action"] == "answer"] == [prior["text"]]
