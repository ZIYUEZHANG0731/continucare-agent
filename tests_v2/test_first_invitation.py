from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, hospital_bundle, send

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day


@pytest.fixture
def bedside_case(tmp_path):
    store = PilotStore(tmp_path / "first-invitation.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成签署医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成床边护士", "nurse")
    doctor, _ = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=3)).isoformat()
    state = {"status": 200, "time": "09:40", "malformed": False}

    def hospital(*_args):
        code = state["status"]
        if code != 200:
            return code, {}
        return (200, {"resourceType": "OperationOutcome"}) if state["malformed"] else (200, hospital_bundle(day, state["time"]))

    with stub_api(hospital) as upstream:
        namespace = hospital_namespace(upstream)
        for staff in (doctor_id, nurse_id):
            store.set_hospital_scope(staff, namespace, "TEST-A", "合成床边随访")
        reader = HospitalReader(upstream)
        bound = read_visit(reader, "TEST-A")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成床边随访", "appointment": day,
            "provenance": "院内预约 · " + bound["reference"], "contact": "010-55550123",
            "instruction": "这是原预约签发的合成准备说明。",
        }, uuid4().hex, bound, nurse=nurse_id)["id"]
        yield {"store": store, "reader": reader, "visit": visit, "nurse": nurse_key, "doctor_id": doctor_id,
               "doctor_session": doctor,
               "namespace": namespace, "hospital": state, "slot": bound["slot"]}


def test_first_invitation_during_hospital_interruption_never_replaces_an_existing_invitation(bedside_case):
    case = bedside_case
    store, visit, upstream = (case[key] for key in ("store", "visit", "hospital"))
    path = "/api/visits/" + visit
    app = create_pilot_app(store.path, origin=ORIGIN, hospital=case["reader"])
    with (
        TestClient(app, base_url=ORIGIN) as nurse,
        TestClient(app, base_url=ORIGIN) as patient,
    ):
        assert send(nurse, "/api/login", {"code": case["nurse"]}).is_success
        offline = {"revision": "1", "request_id": uuid4().hex, "first_only": "1"}
        upstream["time"] = "10:30"
        assert nurse.get(path).json()["appointment_status"] == "changed"
        assert send(nurse, path + "/deliver", offline).status_code == 409
        upstream.update(time="09:40", status=403)
        assert "appointment_read_interrupted" not in nurse.get(path).json()
        assert send(nurse, path + "/deliver", offline).status_code == 409
        upstream.update(status=200, malformed=True)
        assert send(nurse, path + "/deliver", offline).status_code == 409
        upstream.update(status=503, malformed=False)
        assert nurse.get(path).json()["appointment_read_interrupted"] is True
        store.set_hospital_scope(case["doctor_id"], case["namespace"], "TEST-A", "")
        assert "appointment_read_interrupted" not in nurse.get(path).json()
        assert send(nurse, path + "/deliver", offline).status_code == 409
        store.set_hospital_scope(case["doctor_id"], case["namespace"], "TEST-A", "合成床边随访")
        assert send(nurse, path + "/deliver", {"revision": "1", "request_id": uuid4().hex}).status_code == 409
        assert send(nurse, path + "/deliver", {**offline, "revision": "2"}).status_code == 409

        other = {**offline, "request_id": uuid4().hex}
        with ThreadPoolExecutor() as pool:
            receipts = list(pool.map(lambda fields: send(nurse, path + "/deliver", fields), [offline, other]))
        assert sorted(item.status_code for item in receipts) == [200, 409]
        fields, response = next((intent, outcome) for intent, outcome in zip((offline, other), receipts, strict=True)
                                if outcome.is_success)
        assert send(nurse, path + "/deliver", fields).json() == {"access_code": None}
        assert send(patient, "/api/invite", {"code": response.json()["access_code"]}).is_success
        seen = patient.get(path).json()
        assert seen["appointment_status"] == "unavailable"
        assert "appointment_read_interrupted" not in seen
        assert not any(key in seen for key in ("slot", "appointment", "instruction", "hospital_patient_ref"))
        report = send(patient, path + "/checkins", {"revision": "1", "trend": "same", "body": "合成近况，继续记录。",
                                                   "request_id": uuid4().hex})
        assert report.status_code == 201
        upstream["time"] = "09:40"
        upstream["status"] = 200
        # A stale first-only intent may no longer rotate an active invitation even once the HIS read works.
        assert send(nurse, path + "/deliver", {**offline, "request_id": uuid4().hex}).status_code == 409
        assert patient.get(path).json()["slot"] == case["slot"]
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM invitation_requests WHERE visit_id=?", (visit,)).fetchone()[0] == 1


def test_nurse_hands_off_followup_at_the_bedside_while_appointment_system_is_down(browser, bedside_case):
    case = bedside_case
    case["hospital"]["status"] = 503
    with (
        voice_browser_server(case["store"].path, None, hospital=case["reader"]) as origin,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as station,
        browser.new_context(viewport={"width": 320, "height": 844}, has_touch=True) as phone,
    ):
        nurse = station.new_page()
        nurse.goto(origin + "/preparation")
        nurse.get_by_label("访问码", exact=True).fill(case["nurse"])
        nurse.get_by_role("button", name="进入工作区").click()
        nurse.get_by_label("患者姓名或随访编号").fill(case["visit"][:12])
        nurse.get_by_role("button", name="查找").click()
        nurse.get_by_role("button", name="合成床边随访", exact=False).click()
        action = nurse.get_by_role("button", name="生成随访入口", exact=True)
        expect(action).to_be_enabled()
        expect(nurse.get_by_text("院内预约暂时读不到。可以先给患者发随访入口，复诊安排另行核对。")).to_be_visible()
        action.scroll_into_view_if_needed()
        capture(nurse, "nurse-can-still-give-patient-first-followup-entry", full_page=False)
        with nurse.expect_response("**/deliver") as issued:
            action.click()
        assert issued.value.ok and issued.value.request.post_data_json["first_only"] == "1"
        receipt = nurse.locator("#invite-receipt")
        expect(receipt).to_contain_text("复诊时间、地点需要另行核对")
        expect(nurse.get_by_role("button", name="换一个邀请链接")).to_have_count(0)
        invite = receipt.get_by_label("患者邀请链接").input_value()

        patient = phone.new_page()
        patient.goto(invite)
        notice = patient.locator("#appointment-verification-notice")
        expect(notice).to_contain_text("现在无法核对医院预约")
        expect(patient.locator('[data-appointment="time"]')).to_have_count(0)
        expect(patient.get_by_text(case["slot"]["place"], exact=True)).to_have_count(0)
        expect(patient.locator("#followup-contact")).to_contain_text("010-55550123")
        capture(patient, "patient-can-report-before-appointment-is-verified", full_page=False)

        form = patient.locator("#patient-checkin-form")
        reading = "今晚已经到家，先留一条合成近况。"
        form.get_by_label("想告诉护士的变化").fill(reading)
        with patient.expect_response("**/checkins") as reported:
            form.get_by_role("button", name="提交近况").click()
        assert reported.value.status == 201
        expect(patient.get_by_text(reading, exact=True)).to_be_visible()
        case["hospital"]["status"] = 200
        patient.get_by_role("button", name="更新计划", exact=True).click()
        expect(patient.locator('[data-appointment="time"]')).to_have_text("09:40")
        expect(patient.get_by_text(reading, exact=True)).to_be_visible()
        assert patient.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_nurse_can_give_a_paper_followup_guide_without_an_invitation_or_patient_phone(browser, bedside_case):
    case = bedside_case
    case["hospital"]["status"] = 503
    with (
        voice_browser_server(case["store"].path, None, hospital=case["reader"]) as origin,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as station,
    ):
        nurse = station.new_page()
        nurse.set_default_timeout(7_000)
        writes = []
        nurse.on("request", lambda request: writes.append(request.url)
                 if request.method == "POST" and request.url.endswith("/deliver") else None)
        nurse.goto(origin + "/preparation")
        nurse.get_by_label("访问码", exact=True).fill(case["nurse"])
        nurse.get_by_role("button", name="进入工作区").click()
        nurse.get_by_label("患者姓名或随访编号").fill(case["visit"][:12])
        nurse.get_by_role("button", name="查找", exact=True).click()
        nurse.get_by_role("button", name="合成床边随访", exact=False).click()
        nurse.get_by_role("button", name="查看纸面随访指引", exact=True).click()
        guide = nurse.get_by_role("region", name="纸面随访指引", exact=True)
        text = guide.get_by_label("可抄到出院单的指引", exact=True)
        expect(guide.get_by_role("button", name="复制纸面指引", exact=True)).to_be_enabled()
        offline = text.input_value()
        assert "010-55550123" in offline and "复诊时间和地点待核对" in offline
        assert "09:40" not in offline and case["slot"]["place"] not in offline
        assert "访问码" not in offline and "https://" not in offline and "合成床边随访" not in offline

        case["hospital"]["status"] = 200
        guide.get_by_role("button", name="核对最新安排", exact=True).click()
        expect(text).to_have_value(offline.replace(
            "复诊时间和地点待核对。出发前请联系随访科室。",
            f"已核对的复诊安排：{case['slot']['day']} {case['slot']['time']}（北京时间），{case['slot']['place']}。",
        ))
        nurse.evaluate("""() => {
          Object.defineProperty(navigator, "clipboard", { configurable: true, value: {
            writeText: async text => { window.syntheticPaperText = text; }
          } });
        }""")
        guide.get_by_role("button", name="复制纸面指引", exact=True).click()
        expect(guide.get_by_role("status")).to_contain_text("已复制")
        assert nurse.evaluate("window.syntheticPaperText") == text.input_value()
        with case["store"].tx() as db:
            assert not writes and db.execute("SELECT count(*) FROM invitation_requests WHERE visit_id=?",
                                             (case["visit"],)).fetchone()[0] == 0
        expect(nurse.get_by_text("已签署 · 待护士生成邀请", exact=True)).to_be_visible()
        assert nurse.evaluate("document.documentElement.scrollWidth <= innerWidth")
