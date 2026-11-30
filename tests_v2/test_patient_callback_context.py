from datetime import datetime
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared synthetic clock
from test_patient_entry import team_case

from continucare_v2.patient_assist import callback_question


@pytest.mark.parametrize(("input_text", "intent"), [
    ("护士几点会给我打电话？", "status"),
    ("昨天错过护士电话，今天还有吗？", "status"),
    ("几点回访？", "status"),
    ("什么时候再给我打电话？", "status"),
    ("我下午没空接回拨，可以改到明天？", "change"),
    ("电话回访能延期吗？", "change"),
    ("复诊改到明天下午可以吗？", ""),
    ("护士的电话号码是多少？", ""),
    ("体温越来越高，护士几点给我打电话能等吗？", ""),
    ("医院入院处的电话是多少？", ""),
])
def test_callback_intent_separates_own_scheduling_from_contact_and_clinical_questions(input_text, intent):
    assert callback_question(input_text) == intent


def test_patient_sees_original_callback_time_then_a_new_booking_without_overwriting_draft(browser, cadence):
    fields, move, scheduler = cadence
    first = move(0, 8).date()
    visit, _, invite, nurse, nurse_key, _ = team_case(scheduler.store, first, scheduler, fields)
    case = "/api/visits/" + visit
    with (
        voice_browser_server(scheduler.store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as phone,
        browser.new_context(viewport={"width": 390, "height": 844}) as desk,
    ):
        patient = phone.new_page()
        patient.goto(origin + "/preparation#invite=" + invite)
        expect(patient.get_by_role("heading", name="验收用随访")).to_be_visible()
        guide = patient.get_by_label("我想问", exact=True)
        submit = patient.get_by_role("button", name="提问", exact=True)
        answer = patient.locator("#personal-answer")

        def ask(question):
            guide.fill(question)
            with patient.expect_response("**/ask-plan") as served:
                submit.click()
            assert served.value.ok
            return served.value.json()

        assert ask("护士几点会给我打电话？")["callback_status"] is None
        expect(answer).to_contain_text("暂未查到已安排的电话回访")
        move(0, 17)
        staff = desk.new_page()
        staff.goto(origin + "/preparation?visit=" + visit)
        staff.get_by_label("访问码", exact=True).fill(nurse_key)
        staff.get_by_role("button", name="进入工作区").click()
        task = staff.get_by_role("region", name="请电话核对近况")
        task.get_by_role("button", name="未联系上", exact=True).click()
        task.get_by_text("安排下次回拨", exact=True).click()
        time_field = task.get_by_label("回拨时间（上海时间）")
        time_field.fill(first.isoformat() + "T18:00")
        task.get_by_role("button", name="保存回拨时间", exact=True).click()
        expect(task.get_by_text("下次回拨 ·", exact=False)).to_contain_text("18:00")
        task.get_by_text("调整下次回拨", exact=True).click()
        time_field.fill(first.isoformat() + "T18:30")
        task.get_by_role("button", name="保存回拨时间", exact=True).click()
        expect(task.get_by_text("下次回拨 ·", exact=False)).to_contain_text("18:30")
        patient.bring_to_front()

        status = ask("下次回拨几点？")["callback_status"]
        assert status["state"] == "planned" and "18:30" in answer.inner_text()
        assert status["at"].endswith("+00:00")
        active = patient.get_by_role("region", name="护士回访进展")
        answer.get_by_role("link", name="查看回访进展").click()
        expect(active).to_be_focused()
        expect(active.get_by_role("status")).to_contain_text("北京时间")
        patient.evaluate("""() => {
          const live = window.fetch;
          window.fetch = (path, options) => path.endsWith('/cadence')
            ? Promise.reject(new TypeError('synthetic callback read interruption')) : live(path, options);
          window.resumeCallback = () => { window.fetch = live; };
        }""")
        expect(answer).to_contain_text("回访状态待更新", timeout=8500)
        expect(answer).not_to_contain_text("18:30")
        patient.evaluate("() => window.dispatchEvent(new Event('beforeinstallprompt', {cancelable: true}))")
        expect(answer).to_contain_text("回访状态待更新")
        expect(answer).not_to_contain_text("18:30")
        patient.evaluate("() => window.resumeCallback()")
        expect(answer).to_contain_text("18:30", timeout=8500)
        note = patient.get_by_label("想告诉护士的变化", exact=True)
        report = "等待回拨时写下的合成近况。"
        note.fill(report)
        note.evaluate("node => node.setSelectionRange(2, 6)")
        entered = note.element_handle()
        late = move(1, 8, 30)
        expect(active.get_by_role("status")).to_contain_text("原约回拨", timeout=8500)
        expect(active.get_by_role("status")).to_contain_text("后续时间待确认")
        expect(answer).to_contain_text("原约回拨")
        expect(note).to_be_focused()
        expect(note).to_have_value(report)
        assert entered.evaluate("node => node.isConnected && node.selectionStart === 2 && node.selectionEnd === 6")
        assert active.get_by_role("status").locator("time").get_attribute("datetime") == status["at"]
        capture(patient, "patient-overnight-callback-expectation", full_page=False)

        current = next(item for item in scheduler.status(nurse, visit)["tasks"] if not item["closed_at"])
        scheduler.act(nurse, visit, current["id"], "no_answer", uuid4().hex, "", current["basis"],
                      "due", staff_note="仅供护士查看的合成交班内容。")
        expect(active.get_by_role("status")).to_contain_text("下一次回拨时间待安排", timeout=8500)
        expect(answer).to_contain_text("下一次回拨时间待安排")
        expect(answer).not_to_contain_text("护士查看的合成交班")
        current = next(item for item in scheduler.status(nurse, visit)["tasks"] if not item["closed_at"])
        scheduler.plan_callback(nurse, visit, current["id"], late.date().isoformat() + "T10:30", uuid4().hex, current["basis"])
        expect(active.get_by_role("status")).to_contain_text("10:30", timeout=8500)
        expect(answer).to_contain_text("10:30")
        expect(answer).not_to_contain_text("18:30")
        assert note.input_value() == report

        first_answer = ask("什么时候再给我打电话，复诊几点报到？")
        replies = first_answer["replies"]
        assert len(replies) == 2 and replies[0]["callback_status"]["state"] == "planned"
        assert "合成安排" not in replies[0]["answer"]
        assert "callback_status" not in replies[1]
        with_symptom = ask("护士什么时候回访，我今天乏力怎么办？")["replies"]
        assert with_symptom[0]["callback_status"]["state"] == "planned"
        assert with_symptom[1]["report"] == "我今天乏力怎么办？"
        change = ask("回拨能改到另一天吗？")
        assert "方便接听的时段" in change["answer"] and "callback_status" not in change
        assert ask("我现在呼吸困难，护士几点给我打电话？")["notice"]

        clinic = patient.request.get(origin + case + "/cadence").json()
        assert datetime.fromisoformat(clinic["callback"]["at"]) == late.replace(hour=10, minute=30)
        assert scheduler.store.checkins(nurse, visit)["entries"] == []
