from datetime import date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414 — shared browser selector
from test_browser import capture, voice_browser_server
from test_followup_team import reassign
from test_followup_team import team as team  # noqa: PLC0414 — shared four-role hospital setup
from test_patient_discharge import ORIGIN, send
from test_pilot import plan_data

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day

WINDOW = "合成偏好：周四上午或周五下午"
REASON = "合成说明：家人那两段时间方便陪同。"
QUESTION = "请另行核对我现有的出院材料。"


def _opening(client, path):
    response = client.get(path, headers={"X-Continu-View": "patient-opening"})
    assert response.is_success, response.text
    return response.json()


def _apply(client, path, **extra):
    payload = {"revision": "1", "availability": WINDOW, "reason": REASON, "request_id": uuid4().hex, **extra}
    return send(client, path + "/rebooking", payload), payload


def _act(client, path, entry, action, note="", **extra):
    payload = {"request": entry["id"], "basis": entry["basis"], "action": action,
               "attempt": uuid4().hex, "note": note, **extra}
    return send(client, path + "/rebooking/manage", payload)


def _verification(client, path, revision):
    read = send(client, path + "/preview-his", {"revision": str(revision)})
    assert read.is_success, read.text
    return {"revision": str(revision), "fingerprint": read.json()["fingerprint"],
            "kind": "check-appointment", "instruction": "合成复诊准备说明。", "contact": "合成科室"}


def _attach(fields, entry):
    return {**fields, "rebooking": entry["id"], "rebooking_basis": entry["basis"], "rebooking_attempt": uuid4().hex}


def test_offline_request_and_original_message_survive_until_exact_hospital_signature(team, tmp_path):
    patient, nurse, doctor, terminal, path, visit, _, hospital = team
    route = path + "/rebooking"
    assert send(patient, path + "/action", {
        "revision": "1", "version": "0", "action": "ask", "detail": QUESTION, "request_id": uuid4().hex,
    }).is_success
    reads = []
    hospital.update(available=False, before_response=lambda: reads.append(True))
    help_answer = send(patient, path + "/ask-plan", {"revision": "1", "question": "我赶不上预约，想改一下时间。"})
    assert help_answer.is_success and help_answer.json()["rebooking"] is True
    assert reads == [] and _opening(patient, path)["rebooking"]["request"] is None
    submitted, payload = _apply(patient, path)
    assert submitted.status_code == 201 and submitted.json()["request"] == payload["request_id"]
    assert send(patient, route, payload).json() == submitted.json()
    assert send(patient, route, {**payload, "availability": "另一个时段"}).status_code == 409
    assert _apply(patient, path)[0].status_code == 409
    assert _apply(nurse, path)[0].status_code == 403
    assert _apply(doctor, path)[0].status_code == 403
    assert reads == []
    scope = terminal.get("/api/terminal")
    assert scope.is_success and scope.json()["visits"][0]["rebooking_phase"] == "nurse"
    assert REASON not in scope.text and WINDOW not in scope.text
    assert terminal.get(path).status_code == 404
    own = nurse.get("/api/visits").json()["visits"][0]
    assert own["rebooking_phase"] == "nurse" and own["rebooking_task"] == payload["request_id"]
    nursing = nurse.get(path + "/cadence").json()["rebooking"]["request"]
    assert nursing["availability"] == WINDOW and nursing["reason"] == REASON
    assert "basis" not in doctor.get(path + "/cadence").json()["rebooking"]["request"]
    not_forwarded = _act(patient, path, nursing, "forward")
    assert not_forwarded.status_code == 403
    assert _act(nurse, path, nursing, "forward").json()["phase"] == "doctor"
    assert doctor.get("/api/visits").json()["visits"][0]["doctor_work"]["rebooking"] == nursing["id"]
    assert _opening(patient, path)["rebooking"]["request"]["phase"] == "doctor"
    assert reads == []

    hospital["available"] = True
    same = _verification(doctor, path, 1)
    physician = doctor.get(path + "/cadence").json()["rebooking"]["request"]
    assert send(doctor, path + "/refresh-his", _attach(same, physician)).status_code == 409
    assert _opening(patient, path)["revision"] == 1
    hospital["time"] = "10:55"
    candidate = _verification(doctor, path, 1)
    assert send(doctor, path + "/refresh-his", candidate).is_success
    after_ordinary = _opening(patient, path)
    assert after_ordinary["revision"] == 2 and after_ordinary["rebooking"]["request"]["phase"] == "doctor"
    assert QUESTION in str(after_ordinary["task"]["events"])
    update = _verification(doctor, path, 2)
    assert send(doctor, path + "/refresh-his", _attach(update, physician)).status_code == 409
    physician = doctor.get(path + "/cadence").json()["rebooking"]["request"]
    signature = _attach(update, physician)
    signed = send(doctor, path + "/refresh-his", signature)
    assert signed.is_success, signed.text
    assert signed.json()["rebooking"]["revision"] == 3 and signed.json()["rebooking"]["phase"] == "signed"

    hospital["available"] = False
    read_count = len(reads)
    assert send(doctor, path + "/refresh-his", signature).json() == signed.json()
    assert send(doctor, path + "/refresh-his", {**signature, "instruction": "改过正文"}).status_code == 409
    assert read_count == len(reads)
    received = patient.get(path).json()
    assert received["appointment_status"] == "unavailable" and "slot" not in received
    assert received["rebooking"]["request"]["signed_revision"] == 3 and received["revision"] == 3
    assert QUESTION in str(received["task"]["events"])
    hospital["available"] = True
    assert patient.get(path).json()["slot"]["time"] == "10:55"
    with PilotStore(tmp_path / "team.sqlite").tx() as db:
        assert db.execute("SELECT count(*) FROM followup_rebookings WHERE visit_id=?", (visit,)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM followup_rebooking_events WHERE visit_id=?", (visit,)).fetchone()[0] == 2


def test_rebooking_follows_current_assignment_and_allows_a_signed_close(team):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    submitted, _ = _apply(patient, path)
    assert submitted.is_success
    original = nurse.get(path + "/cadence").json()["rebooking"]["request"]
    successor_id, successor = provision("nurse", "合成接班护士")
    try:
        assert reassign(terminal, visit, "nurse", successor_id).is_success
        assert _act(nurse, path, original, "forward").status_code == 404
        current = successor.get(path + "/cadence").json()["rebooking"]["request"]
        assert current["id"] == original["id"] and current["basis"] != original["basis"]
        assert _act(successor, path, {**current, "basis": original["basis"]}, "forward").status_code == 409
        attempt = uuid4().hex
        first = _act(successor, path, current, "forward", attempt=attempt)
        assert first.is_success
        assert _act(successor, path, current, "forward", attempt=attempt).json() == first.json()
        assert _act(successor, path, current, "forward").status_code == 409
    finally:
        successor.close()
    physician = doctor.get(path + "/cadence").json()["rebooking"]["request"]
    pending = _opening(patient, path)["rebooking"]["request"]
    no_slot = "合成签署答复：这次未改约，请从原科室核对。"
    assert _act(doctor, path, physician, "close").status_code == 400
    assert _act(doctor, path, physician, "close", no_slot).json()["phase"] == "closed"
    assert _act(patient, path, pending, "withdraw").status_code == 409
    received = _opening(patient, path)
    assert received["rebooking"]["request"]["note"] == no_slot
    assert received["rebooking"]["can_submit"] is True and received["revision"] == 1


def test_ordinary_withdrawal_can_be_closed_by_current_doctor_and_stops_stale_confirmation(team):
    patient, nurse, doctor, terminal, path, _, _, _ = team
    assert _apply(patient, path)[0].is_success
    nurse_entry = nurse.get(path + "/cadence").json()["rebooking"]["request"]
    assert _act(nurse, path, nurse_entry, "forward").is_success
    old = doctor.get(path + "/cadence").json()["rebooking"]["request"]
    assert send(doctor, path + "/cancel", {"revision": "1"}).is_success
    assert _act(doctor, path, old, "close", "合成撤下说明").status_code == 409
    current = doctor.get(path + "/cadence").json()["rebooking"]["request"]
    assert current["basis"] != old["basis"] and current["managed"] is False
    assert terminal.get("/api/terminal").json()["visits"][0]["rebooking_phase"] == "doctor"
    assert _act(doctor, path, current, "close", "合成撤下说明").is_success
    assert _opening(patient, path)["rebooking"]["request"]["phase"] == "closed"
    assert terminal.get("/api/terminal").json()["visits"] == []


def test_paper_signature_does_not_treat_missing_slot_details_as_a_change(tmp_path):
    database = tmp_path / "paper-missing.sqlite"
    store = PilotStore(database)
    _, doctor_key = store.issue_staff("合成纸面医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成纸面护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    fields = {**plan_data(), "instruction": "报到时间：09:40\n到诊地点：合成门诊三楼"}
    visit = store.publish(doctor, fields, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    path = "/api/visits/" + visit
    app = create_pilot_app(database, origin=ORIGIN)
    with (TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as nurse_api,
          TestClient(app, base_url=ORIGIN) as doctor_api):
        for client, key in ((patient, invite), (nurse_api, nurse_key), (doctor_api, doctor_key)):
            assert send(client, "/api/login", {"code": key}).is_success
        assert _opening(patient, path)["slot"]["time"] == "09:40"
        assert _apply(patient, path)[0].is_success
        assert _act(nurse_api, path, nurse_api.get(path + "/cadence").json()["rebooking"]["request"], "forward").is_success
        working = doctor_api.get(path + "/cadence").json()["rebooking"]["request"]
        values = {key: value for key, value in fields.items() if key != "label"}
        values.update(revision="1", was_withdrawn="0", instruction="合成说明，没有明确约定新的时间地点。")
        changed = send(doctor_api, path + "/revise", _attach(values, working))
        assert changed.status_code == 409
        assert _opening(patient, path)["revision"] == 1
        assert _opening(patient, path)["rebooking"]["request"]["phase"] == "doctor"
        assert _opening(patient, path)["slot"]["time"] == "09:40"


def test_paper_rebooking_after_missed_date_requires_changed_signing_and_retains_recovery_task(tmp_path, monkeypatch):
    path_to_db = tmp_path / "paper-schedule.sqlite"
    store = PilotStore(path_to_db)
    _, doc_key = store.issue_staff("合成纸面医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成纸面护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    doctor, nurse = map(store.login, (doc_key, nurse_key))
    base = local_day()
    current = base
    monkeypatch.setattr("continucare_v2.pilot_store.local_day", lambda: current)
    old_day = (base + timedelta(days=1)).isoformat()
    fields = {**plan_data(), "appointment": old_day}
    visit = store.publish(doctor, fields, uuid4().hex, nurse=nurse_id)["id"]
    key = store.release_invitation(nurse, visit, 1, uuid4().hex)
    path = "/api/visits/" + visit
    current = date.fromisoformat(old_day) + timedelta(days=1)
    app = create_pilot_app(path_to_db, origin=ORIGIN)
    with (TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as assigned,
          TestClient(app, base_url=ORIGIN) as referrer, TestClient(app, base_url=ORIGIN) as terminal):
        for client, credential in ((patient, key), (assigned, doc_key), (referrer, nurse_key), (terminal, terminal_key)):
            assert send(client, "/api/login", {"code": credential}).is_success
        assert _opening(patient, path)["stopped"] is True
        first, _ = _apply(patient, path)
        assert first.status_code == 201
        active = _opening(patient, path)["rebooking"]["request"]
        assert _act(patient, path, active, "withdraw").json()["phase"] == "withdrawn"
        assert _opening(patient, path)["rebooking"]["can_submit"]
        second, _ = _apply(patient, path, availability="", reason="合成电话沟通记录。")
        assert second.is_success and second.json()["request"] != first.json()["request"]
        snapshot = tmp_path / "restored-paper.sqlite"
        with monkeypatch.context() as clock:
            future = datetime.combine(current, time(hour=10), ZoneInfo("Asia/Shanghai"))
            clock.setattr("continucare_v2.pilot_store.utc_now", lambda: future.isoformat())
            store.backup(snapshot)
        with PilotStore(snapshot).tx() as restored:
            assert restored.execute("SELECT withdrawn FROM visits WHERE id=?", (visit,)).fetchone()[0] == 1
            assert restored.execute("SELECT 1 FROM followup_backup_cases WHERE visit_id=?", (visit,)).fetchone()
            assert restored.execute("SELECT phase FROM followup_rebookings WHERE id=?",
                                    (second.json()["request"],)).fetchone()[0] == "nurse"
            assert restored.execute("SELECT count(*) FROM account_sessions").fetchone()[0] == 0
        queued = referrer.get(path + "/cadence").json()["rebooking"]["request"]
        assert _act(referrer, path, queued, "forward").is_success
        working = assigned.get(path + "/cadence").json()["rebooking"]["request"]
        assert working["original_day"] == old_day
        update = {key: value for key, value in fields.items() if key != "label"}
        update.update(appointment=(current + timedelta(days=2)).isoformat(), revision="1", was_withdrawn="0")
        sign = _attach(update, working)
        signature = send(assigned, path + "/revise", sign)
        assert signature.is_success, signature.text
        assert send(assigned, path + "/revise", sign).json() == signature.json()
        final = _opening(patient, path)
        assert final["rebooking"]["request"]["signed_revision"] == 2
        assert final["slot"]["day"] == update["appointment"] and final["appointment_status"] == "staff"

def test_patient_nurse_doctor_and_terminal_follow_the_same_rebooking_in_the_browser(tmp_path, browser):
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader

    database = tmp_path / "browser-rebooking.sqlite"
    store = PilotStore(database)
    doctor_id, doctor_key = store.issue_staff("合成改约医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成改约护士", "nurse")
    _, terminal_key = store.issue_staff("合成改约终端", "terminal")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=9)).isoformat()
    online, slot_time = True, "09:40"

    def hospital(*_args):
        return (200, hospital_bundle(day, slot_time)) if online else (503, {})

    with stub_api(hospital) as upstream:
        reader = HospitalReader(upstream)
        for actor in (doctor_id, nurse_id):
            store.set_hospital_scope(actor, hospital_namespace(upstream), "TEST-A", "合成改约患者")
        fields = {**plan_data(), "label": "合成改约患者", "appointment": day, "kind": "check-appointment"}
        source = read_visit(reader, "TEST-A")
        visit = store.publish(doctor, fields, uuid4().hex, source, nurse=nurse_id)["id"]
        invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invitation)
        store.advance(patient, visit, 1, 0, uuid4().hex, "ask", QUESTION)
        online = False
        with (
            voice_browser_server(database, None, hospital=reader) as address,
            browser.new_context(viewport={"width": 320, "height": 844}, has_touch=True, locale="zh-CN") as phone,
            browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, locale="zh-CN") as nurse_device,
            browser.new_context(viewport={"width": 1280, "height": 900}, locale="zh-CN") as clinic,
            browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN") as operations,
        ):
            mobile, nurse_page, physician, terminal = (device.new_page() for device in (phone, nurse_device, clinic, operations))
            mobile.goto(address + "/preparation#invite=" + invitation)
            expect(mobile.locator("#appointment-verification-notice")).to_contain_text("现在无法核对医院预约")
            assert mobile.get_by_text("09:40", exact=True).count() == 0

            def lose_response(page, endpoint):
                page.evaluate("""endpoint => {
                  const original = window.fetch;
                  window.fetch = async (url, options) => {
                    const response = await original(url, options);
                    if (options?.method === "POST" && String(url).endsWith(endpoint) && response.ok) {
                      window.fetch = original;
                      throw new TypeError("synthetic disconnected after saving");
                    }
                    return response;
                  };
                }""", endpoint)

            def lose_refresh_after_receipt(page, mutation, read):
                page.evaluate("""([mutation, read]) => {
                  const original = window.fetch;
                  let received = false;
                  window.fetch = async (url, options) => {
                    const target = String(url);
                    if (received && !options?.method && new URL(target, location.origin).pathname === read) {
                      window.fetch = original;
                      return new Response("{}", {status: 503});
                    }
                    const response = await original(url, options);
                    if (options?.method === "POST" && target.endsWith(mutation) && response.ok) received = true;
                    return response;
                  };
                }""", [mutation, read])

            def login(page, key):
                page.goto(address + "/preparation")
                page.get_by_label("访问码", exact=True).fill(key)
                page.get_by_role("button", name="进入工作区", exact=True).click()

            question = mobile.get_by_label("我想问", exact=True)
            question.fill("我赶不上预约，想改一下时间。")
            mobile.get_by_role("button", name="提问", exact=True).click()
            mobile.get_by_role("button", name="打开改约申请", exact=True).click()
            panel = mobile.locator("#rebooking-panel")
            expect(panel.locator("#rebooking-title")).to_be_focused()
            availability = panel.get_by_label("方便到院的时间（可选）", exact=True)
            reason = panel.get_by_label("想说明的情况（可选）", exact=True)
            availability.fill(WINDOW)
            reason.fill(REASON)
            lose_response(mobile, "/rebooking")
            with mobile.expect_response("**/rebooking") as stored:
                panel.get_by_role("button", name="发送改约申请", exact=True).click()
            assert stored.value.status == 201
            expect(panel.get_by_role("status")).to_contain_text("暂时无法确认是否送达")
            expect(availability).to_have_value(WINDOW)
            expect(reason).to_have_value(REASON)
            assert availability.get_attribute("readonly") is not None
            capture(mobile, "patient-keeps-rebooking-after-lost-ack", full_page=False)
            lose_refresh_after_receipt(mobile, "/rebooking", f"/api/visits/{visit}/cadence")
            with mobile.expect_response("**/rebooking") as recovered:
                panel.get_by_role("button", name="核对本次提交", exact=True).click()
            assert recovered.value.request.post_data_json == stored.value.request.post_data_json
            expect(panel.get_by_role("status")).to_contain_text("本次提交已保存，最新状态暂未读到")
            assert panel.get_by_role("button", name="核对本次提交", exact=True).count() == 0
            panel.get_by_role("button", name="重新读取申请状态", exact=True).click()
            expect(panel).to_contain_text("申请已收到，等待随访护士核对")
            expect(mobile.get_by_role("region", name="协助记录")).to_contain_text(QUESTION)
            assert mobile.evaluate("document.documentElement.scrollWidth === innerWidth")

            login(terminal, terminal_key)
            expect(terminal.get_by_text("改约待护士核对", exact=True)).to_be_visible()
            expect(terminal.get_by_text(REASON, exact=True)).to_have_count(0)
            login(nurse_page, nurse_key)
            nurse_page.get_by_role("button", name="合成改约患者", exact=False).click()
            nurse_panel = nurse_page.locator("#rebooking-panel")
            expect(nurse_panel.get_by_role("heading", name="复诊改约申请")).to_be_focused()
            expect(nurse_panel).to_contain_text(WINDOW)
            expect(nurse_panel).to_contain_text(REASON)
            capture(nurse_page, "nurse-checks-patient-availability", full_page=False)
            nurse_panel.get_by_role("button", name="转给负责医生核对", exact=True).click()
            expect(nurse_panel).to_contain_text("已转给负责医生核对")
            mobile.get_by_role("button", name="更新计划", exact=True).click()
            expect(panel).to_contain_text("已转给负责医生核对")

            login(physician, doctor_key)
            physician.get_by_role("button", name="合成改约患者", exact=False).click()
            clinician = physician.locator("#rebooking-panel")
            expect(clinician).to_contain_text(WINDOW)
            clinician.get_by_role("button", name="核对院内新安排", exact=True).click()
            plan = physician.locator("#followup-plan-management")
            load = plan.get_by_role("button", name="读取院内预约", exact=True)
            expect(load).to_be_focused()
            online, slot_time = True, "11:10"
            load.click()
            expect(plan.get_by_text("11:10", exact=True)).to_be_visible()
            attachment = plan.get_by_label("用这份安排完成患者的改约申请", exact=True)
            expect(attachment).not_to_be_checked()
            attachment.check()
            new_words = "合成医生确认，请携带核对后的出院资料。"
            instruction = plan.get_by_label("给患者的准备说明", exact=True)
            instruction.fill(new_words)
            capture(physician, "doctor-verifies-and-links-the-hospital-appointment", full_page=False)
            lose_response(physician, "/refresh-his")
            with physician.expect_response("**/refresh-his") as saved:
                plan.get_by_role("button", name="确认并更新患者安排", exact=True).click()
            assert saved.value.status == 200
            expect(clinician.get_by_role("status")).to_contain_text("暂时无法确认签署结果")
            expect(instruction).to_be_disabled()
            online = False
            lose_refresh_after_receipt(physician, "/refresh-his", f"/api/visits/{visit}")
            with physician.expect_response("**/refresh-his") as replay:
                clinician.get_by_role("button", name="核对本次改约签署", exact=True).click()
            assert replay.value.request.post_data_json == saved.value.request.post_data_json
            expect(clinician.get_by_role("status")).to_contain_text("本次改约已签发，最新安排暂未读到")
            clinician.get_by_role("button", name="重新读取签发后的安排", exact=True).click()
            expect(clinician).to_contain_text("改约安排已签发")
            mobile.get_by_role("button", name="更新计划", exact=True).click()
            expect(panel).to_contain_text("改约安排已签发")
            expect(mobile.get_by_text("11:10", exact=True)).to_have_count(0)
            online = True
            mobile.get_by_role("button", name="更新计划", exact=True).click()
            expect(panel).to_contain_text("医院已确认新的复诊安排")
            expect(mobile.get_by_text("11:10", exact=True)).to_be_visible()
            expect(mobile.get_by_role("region", name="协助记录")).to_contain_text(QUESTION)
            panel.scroll_into_view_if_needed()
            capture(mobile, "patient-sees-hospital-confirmed-rebooking", full_page=False)
            reopened = phone.new_page()
            reopened.goto(address + "/preparation")
            result = reopened.locator("#rebooking-panel")
            trigger = result.locator("#rebooking-details > summary")
            expect(trigger).to_have_text("查看改约结果")
            expect(trigger).to_be_visible()
            trigger.click()
            expect(result).to_contain_text("医院已确认新的复诊安排")
            with store.tx() as db:
                assert db.execute("SELECT count(*) FROM followup_rebookings").fetchone()[0] == 1
                assert db.execute("SELECT count(*) FROM followup_rebooking_events").fetchone()[0] == 2
