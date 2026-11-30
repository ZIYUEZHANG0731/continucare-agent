from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — supported browser engines
from test_browser import capture, voice_browser_server

from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError


@pytest.mark.parametrize("revised", [False, True], ids=["millimoles", "milligrams-after-revision"])
def test_patient_shares_an_exact_glucose_reading_only_after_confirmed_checkin(browser, tmp_path, revised):
    store = PilotStore(tmp_path / "glucose-draft.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    other_id, other_key = store.issue_staff("另一个病例的护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    doctor, nurse, other, terminal = map(store.login, (doctor_key, nurse_key, other_key, terminal_key))
    fields = {"kind": "check-appointment", "instruction": "合成院外随访安排。", "provenance": "合成签发",
              "appointment": (local_day() + timedelta(days=4)).isoformat(), "contact": "010-55550123"}
    visit = store.publish(doctor, {**fields, "label": "合成指尖血糖随访"}, uuid4().hex, nurse=nurse_id)["id"]
    other_visit = store.publish(doctor, {**fields, "label": "另一个合成随访"}, uuid4().hex, nurse=other_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    value, unit = ("105", "mg/dL") if revised else ("7.10", "mmol/L")
    measured = (local_day() - timedelta(days=1)).isoformat() + "T19:42"

    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as phone,
        browser.new_context(viewport={"width": 1280, "height": 900}) as clinic,
    ):
        patient = phone.new_page()
        requests = []
        patient.on("request", lambda request: requests.append(request.post_data_json)
                   if request.method == "POST" and request.url.endswith("/checkins") else None)
        patient.goto(address + "/preparation#invite=" + invite)
        report = patient.get_by_label("想告诉护士的变化", exact=True)
        report.fill("这是我已经写好的合成文字。")
        question = patient.get_by_label("我想问", exact=True)
        question.fill("家里测的指尖血糖怎么记给护士？")
        patient.get_by_role("button", name="提问", exact=True).click()
        expect(patient.get_by_role("link", name="家庭指尖血糖怎样记录", exact=False)).to_be_visible()
        trigger = patient.get_by_role("button", name="把自测血糖加到近况", exact=True)
        trigger.click(timeout=2500)
        panel = patient.locator("#home-glucose-panel")
        reading = panel.get_by_label("血糖仪读数", exact=True)
        units = panel.get_by_label("仪器显示的单位", exact=True)
        when = panel.get_by_label("测量时间（北京时间）", exact=True)
        insert = panel.get_by_role("button", name="加到近况草稿", exact=True)
        expect(reading).to_be_focused()
        expect(units).to_have_value("")
        expect(when).to_have_value("")
        reading.fill(value if revised else "７．１０")
        units.select_option(unit)
        when.fill(measured)
        assert not requests and not store.checkins(nurse, visit)["entries"]
        assert patient.evaluate("document.documentElement.scrollWidth === innerWidth")
        patient.evaluate("document.documentElement.style.fontSize = '200%'")
        assert patient.evaluate("document.documentElement.scrollWidth === innerWidth")
        patient.evaluate("document.documentElement.style.fontSize = ''")
        if revised:
            reading.focus()
            store.replace(doctor, visit, 1, False, {**fields, "instruction": "护士核对新版合成计划。"})
            expect(panel.get_by_role("status")).to_contain_text("已保留你填的读数", timeout=8500)
            expect(insert).to_be_disabled()
            patient.get_by_role("region", name="近况记录").get_by_role("button", name="打开最新随访安排", exact=True).click()
            expect(reading).to_have_value(value)
            expect(units).to_have_value(unit)
            expect(when).to_have_value(measured)
            expect(insert).to_be_enabled()
        capture(patient, f"patient-verifies-a-meter-reading-before-sharing-{revised}", full_page=False)
        insert.click()
        expect(report).to_be_focused()
        measurement = f"家庭指尖血糖 {measured.replace('T', ' ')}（北京时间）\n读数 {value} {unit}"
        expect(report).to_have_value("这是我已经写好的合成文字。\n\n" + measurement)
        assert not requests and not store.checkins(nurse, visit)["entries"]
        expect(patient.get_by_label("和上次比怎么样？")).to_have_value("unsure")
        with patient.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("/checkins")) as saved:
            patient.get_by_role("button", name="提交近况", exact=True).click()
        assert saved.value.ok and len(requests) == 1 and requests[0]["body"].endswith(measurement)

        desk = clinic.new_page()
        desk.goto(address + "/preparation?visit=" + visit)
        desk.get_by_label("访问码", exact=True).fill(nurse_key)
        desk.get_by_role("button", name="进入工作区", exact=True).click()
        timeline = desk.get_by_role("region", name="近况记录")
        expect(timeline).to_contain_text(f"读数 {value} {unit}")
        expect(timeline).to_contain_text(measured.replace("T", " "))
        capture(desk, f"nurse-reads-the-exact-sent-glucose-and-time-{revised}", full_page=False)
        assert len(store.checkins(nurse, visit)["entries"]) == 1
        assert not store.checkins(other, other_visit)["entries"]
        with pytest.raises(WorkflowError) as denied:
            store.checkins(other, visit)
        assert denied.value.status == 404
        assert measurement not in str(store.terminal_status(terminal))
