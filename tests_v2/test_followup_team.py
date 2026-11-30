from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, hospital_bundle, send

from continucare_v2.handoff import APPOINTMENT_OBSERVATION_SECONDS, HospitalReader
from continucare_v2.knowledge import RELEASE
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day


@pytest.fixture
def team(tmp_path):
    database = tmp_path / "team.sqlite"
    store = PilotStore(database)
    _, terminal_key = store.issue_staff("合成院内管理员", "terminal")
    day = (local_day() + timedelta(days=4)).isoformat()
    source = {"available": True, "day": day, "appointment_reads": 0}

    def hospital(method, path, payload, headers):
        if path.split("?", 1)[0].endswith("/Appointment"):
            source["appointment_reads"] += 1
            status = source.get("appointment_status", 200 if source["available"] else 503)
            if verify := source.get("before_response"):
                verify()
            bundle = source.get("appointment_bundle")
            return status, (bundle if bundle is not None else hospital_bundle(day, source.get("time", "09:40"))) if status == 200 else {}
        clinical = source.get("clinical")
        return clinical(method, path, payload, headers) if clinical else (404, {})

    with stub_api(hospital) as address:
        app = create_pilot_app(database, origin=ORIGIN, hospital=HospitalReader(address), enable_his_evidence=True)
        with TestClient(app, base_url=ORIGIN) as terminal:
            assert send(terminal, "/api/login", {"code": terminal_key}).is_success

            def provision(role, name, grant=True):
                created = send(terminal, "/api/terminal/staff", {"role": role, "name": name})
                assert created.status_code == 201
                account = created.json()
                if grant:
                    assert send(terminal, "/api/terminal/scope", {
                        "account": account["id"], "subject": "TEST-A", "label": "演练病人",
                    }).is_success
                api = TestClient(app, base_url=ORIGIN)
                assert send(api, "/api/login", {"code": account["access_code"]}).is_success
                return account["id"], api

            _, physician = provision("doctor", "演练医生")
            nurse_id, nurse = provision("nurse", "演练护士")
            preview = send(physician, "/api/hospital/preview", {"subject": "TEST-A"}).json()
            case = {
                "subject": "TEST-A", "fingerprint": preview["fingerprint"], "kind": "check-appointment",
                "contact": "010-55550123，工作日 9–17 点", "instruction": "请带上出院小结。",
                "request_id": uuid4().hex, "nurse": nurse_id,
            }
            assert send(nurse, "/api/hospital/publish", case).status_code == 403
            published = send(physician, "/api/hospital/publish", case)
            assert published.status_code == 201 and published.json()["access_code"] is None
            visit = published.json()["id"]
            path = "/api/visits/" + visit
            assert terminal.get(path).status_code == 404
            intent = {"revision": "1", "request_id": uuid4().hex}
            assert send(physician, path + "/deliver", intent).status_code == 403
            invite = send(nurse, path + "/deliver", intent)
            assert invite.is_success
            assert send(nurse, path + "/deliver", intent).json() == {"access_code": None}
            with TestClient(app, base_url=ORIGIN) as patient:
                assert send(patient, "/api/invite", {"code": invite.json()["access_code"]}).is_success
                yield patient, nurse, physician, terminal, path, visit, provision, source
            physician.close()
            nurse.close()


def test_patient_nonappointment_questions_and_saved_guides_use_the_authorized_local_path(team):
    patient, nurse, doctor, terminal, path, _, _, source = team
    checks = []
    source["before_response"] = lambda: checks.append("appointment")
    source["available"] = False
    symptom = send(patient, path + "/ask-plan", {"revision": "1", "question": "我今天有点不舒服，怎么办？"})
    assert symptom.is_success and symptom.json()["report"] and not checks
    contact = send(patient, path + "/ask-plan", {"revision": "1", "question": "应该怎么联系护士？"})
    assert contact.is_success and contact.json()["contact"] and not checks
    query = "慢阻肺随访记录怎么写？"
    local = send(patient, path + "/ask-plan", {"revision": "1", "question": query})
    assert local.is_success and local.json()["answer"] is None and not checks
    result = send(patient, path + "/guide", {"revision": "1", "mode": "local",
                                            "question": query, "request_id": uuid4().hex})
    assert result.is_success
    receipt = patient.get(path + "/guide?revision=1")
    assert receipt.is_success and not checks
    assert receipt.json()["entries"][0]["question"] == query
    assert receipt.json()["entries"][0]["result"] == result.json()
    for other in (nurse, doctor, terminal):
        assert other.get(path + "/guide?revision=1").status_code == 403
    assert patient.get(path + "/guide?revision=0").status_code == 400

    slot = send(patient, path + "/ask-plan", {"revision": "1", "question": "复诊几点到？"})
    assert slot.is_success and slot.json()["appointment_status"] == "unavailable"
    assert checks == ["appointment"] and "09:40" not in slot.text
    source["available"] = True
    new = send(doctor, path + "/preview-his", {"revision": "1"}).json()
    signed = send(doctor, path + "/refresh-his", {
        "revision": "1", "instruction": "合成新版说明。", "contact": "010-55550123",
        "kind": "check-appointment", "fingerprint": new["fingerprint"],
    })
    assert signed.is_success
    old = patient.get(path + "/guide?revision=1")
    assert old.is_success and old.json()["reception"]["revision"] == 2
    assert old.json()["entries"] == [] and query not in old.text


def test_first_patient_view_and_appointment_read_have_independent_authority(team, tmp_path):
    patient, nurse, doctor, terminal, path, visit, _, source = team
    reads = []
    source["before_response"] = lambda: reads.append("appointment")
    pending = patient.get(path, headers={"X-Continu-View": "patient-opening"})
    assert pending.is_success and pending.json()["appointment_status"] == "checking" and not reads
    assert not {"slot", "appointment", "instruction", "provenance"} & pending.json().keys()
    appointment = path + "/appointment?revision=1"
    for other in (nurse, doctor, terminal):
        assert other.get(appointment).status_code == 403
    store = PilotStore(tmp_path / "team.sqlite")

    def opened():
        with store.tx() as db:
            return db.execute("SELECT count(*) FROM access_events WHERE visit_id=? AND action='opened_plan'",
                              (visit,)).fetchone()[0]

    before = opened()
    verified = patient.get(appointment)
    assert reads == ["appointment"] and opened() == before and verified.headers["cache-control"] == "no-store"
    assert verified.json()["verified_plan"]["slot"]["time"] == "09:40"
    assert "contact" not in verified.json() and "guide" not in verified.json()
    source["time"] = "10:50"
    changed = patient.get(appointment).json()
    assert changed["appointment_status"] == "changed" and "verified_plan" not in changed
    assert "09:40" not in str(changed) and "10:50" not in str(changed)
    assert patient.get(path + "/appointment?revision=2").status_code == 409


def test_patient_compares_confirmed_paper_fields_with_current_hospital_appointment(team, tmp_path):
    patient, nurse, doctor, terminal, path, visit, _, source = team
    store = PilotStore(tmp_path / "team.sqlite")
    day = source["day"]

    def visit_effects():
        with store.tx() as db:
            return (
                db.execute("SELECT patient_opened_at FROM visit_staffing WHERE visit_id=?", (visit,)).fetchone()[0],
                db.execute("SELECT count(*) FROM access_events WHERE visit_id=?", (visit,)).fetchone()[0],
                db.execute("SELECT count(*) FROM followup_cadence_tasks WHERE visit_id=?", (visit,)).fetchone()[0],
            )

    route = path + "/compare-paper"
    printed = {"revision": "1", "day": day, "time": "10:05", "place": "西区门诊三楼"}
    before = visit_effects()
    assert before[0] is None
    difference = send(patient, route, printed)
    assert difference.is_success and visit_effects() == before
    result = difference.json()
    assert (result["state"], result["source"]) == ("different", "hospital")
    assert result["fields"] == [
        {"name": "day", "paper": day, "authority": day, "state": "matching"},
        {"name": "time", "paper": "10:05", "authority": "09:40", "state": "different"},
        {"name": "place", "paper": "西区门诊三楼", "authority": "西区门诊三楼", "state": "matching"},
    ]
    same = send(patient, route, {**printed, "day": "", "time": "09:40", "place": ""}).json()
    assert same["state"] == "matching" and len(same["fields"]) == 1
    for raw in ({"day": "2026-02-30"}, {"time": "28:05"}, {"day": "", "time": "", "place": ""}):
        assert send(patient, route, {**printed, **raw}).status_code == 400
    assert send(patient, route, {**printed, "revision": "2"}).status_code == 409
    for staff in (nurse, doctor, terminal):
        assert send(staff, route, printed).status_code == 403

    source["available"] = False
    fallback = send(patient, route, printed).json()
    assert (fallback["state"], fallback["source"]) == ("unavailable", None)
    assert fallback["fields"][1] == {"name": "time", "paper": "10:05", "authority": None, "state": "unavailable"}
    assert "09:40" not in str(fallback)
    source.update(available=True, time="11:20")
    changed = send(patient, route, printed).json()
    assert changed["appointment_status"] == "changed" and changed["source"] is None
    assert "09:40" not in str(changed) and "11:20" not in str(changed)
    owner = doctor.get("/api/visits").json()["actor"]["id"]
    source["time"] = "09:40"

    def withdraw_grant():
        with store.tx() as db:
            namespace = store._bound_source(db, visit, 1)["namespace"]
        store.set_hospital_scope(owner, namespace, "TEST-A", "")

    source["before_response"] = withdraw_grant
    revoked = send(patient, route, printed).json()
    assert revoked["appointment_status"] == "unavailable" and "verified_plan" not in revoked
    assert visit_effects() == before
    source.pop("before_response")
    assert patient.get(path).json()["task"]["events"] == []
    assert patient.get(path + "/checkins").json()["entries"] == []


def test_paper_comparison_distinguishes_a_signed_manual_plan_from_patient_input(tmp_path):
    store = PilotStore(tmp_path / "signed-paper.sqlite")
    _, key = store.coordinator("合成协调员")
    issuer = store.login(key)
    day = (local_day() + timedelta(days=4)).isoformat()
    publication = store.publish(issuer, {
        "kind": "check-appointment", "label": "合成患者", "instruction": "报到时间：11:20\n到诊地点：西区三楼",
        "provenance": "医护核对出院小结", "contact": "科室联系电话见出院小结", "appointment": day,
    }, uuid4().hex)
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as patient:
        assert send(patient, "/api/invite", {"code": publication["access_code"]}).is_success
        result = send(patient, "/api/visits/" + publication["id"] + "/compare-paper", {
            "revision": "1", "day": "", "time": "11:20", "place": "西区 三楼",
        }).json()
        assert (result["state"], result["source"]) == ("matching", "signed")
        assert [field["authority"] for field in result["fields"]] == ["11:20", "西区三楼"]


def change(action, detail="", version=0):
    return {"revision": "1", "version": str(version), "request_id": uuid4().hex,
            "action": action, "detail": detail}


def staffing(terminal, visit):
    return next(row for row in terminal.get("/api/terminal").json()["visits"] if row["id"] == visit)


def test_reply_draft_scope_changes_when_hospital_access_is_granted_again(team):
    patient, nurse, physician, terminal, path, visit, *_ = team
    doctor = staffing(terminal, visit)["doctor_id"]
    current = physician.get(path).json()["reply_draft_scope"]
    nurse_scope = nurse.get(path).json()["reply_draft_scope"]
    fields = {"account": doctor, "subject": "TEST-A"}
    assert "reply_draft_scope" not in patient.get(path).json()
    assert "reply_draft_scope" not in patient.get(path + "/checkins").json()
    assert physician.get(path + "/checkins").json()["reply_draft_scope"] == current
    assert send(terminal, "/api/terminal/scope", {**fields, "label": "更新患者称呼"}).is_success
    assert physician.get(path).json()["reply_draft_scope"] == current
    assert send(terminal, "/api/terminal/scope", {**fields, "label": ""}).is_success
    assert physician.get(path).status_code == 404
    assert send(terminal, "/api/terminal/scope", {**fields, "label": "重新授权患者"}).is_success
    returned = physician.get(path).json()
    assert returned["reply_draft_scope"] != current
    reread = physician.get(path + "/checkins").json()
    assert (reread["reply_draft_scope"], reread["revision"]) == (returned["reply_draft_scope"], returned["revision"])
    assert nurse.get(path).json()["reply_draft_scope"] == nurse_scope


def reassign(terminal, visit, role, target):
    current = staffing(terminal, visit)
    path = "/api/terminal/reassign-doctor" if role == "doctor" else "/api/terminal/reassign"
    return send(terminal, path, {"visit": visit, role: target, "basis": current[role + "_basis"],
                                 "request_id": uuid4().hex})


def staff_assignment(client, path):
    snapshot = client.get(path + "/checkins")
    assert snapshot.is_success
    return {"assignment": snapshot.json()["reply_draft_scope"]}


def nurse_checkin_action(client, path, action, fields):
    return send(client, path + "/checkins/" + action, {**fields, **staff_assignment(client, path)})


@pytest.mark.parametrize("available", [True, False], ids=["hospital-current", "hospital-offline"])
def test_patient_mixed_symptom_and_preparation_use_their_own_sources(team, available):
    patient, _, _, _, path, _, _, hospital = team
    hospital["available"] = available
    symptoms = "合成症状：伤口昨晚开始发红，今天更明显"
    preparation = "这次复诊要准备什么"
    source = RELEASE.get("wound-observation-recording")
    assert source
    cases = [(symptoms, preparation, 0), (preparation, symptoms, 1), (symptoms, "出院须知里写了什么", 0)]
    for first, second, index in cases:
        result = send(patient, path + "/ask-plan", {"question": first + "，" + second + "？", "revision": "1"})
        assert result.is_success
        answer = result.json()
        original, plan = answer["replies"][index], answer["replies"][1 - index]
        assert original["report"].rstrip("？") == symptoms and original["draft"] == original["report"]
        assert original["source_url"] == source.url
        assert plan["question"].rstrip("？") == (first if index else second)
        assert "report" not in plan and "draft" not in plan
        if available:
            assert plan["answer"] == "请带上出院小结。" and plan["source"].startswith("院内预约")
        else:
            assert answer["appointment_status"] == "unavailable"
            assert "暂时无法核实" in plan["answer"] and "source" not in plan
            assert "请带上出院小结。" not in result.text
    focused = send(patient, path + "/ask-plan", {"question": symptoms + "，什么时候开始好转？", "revision": "1"}).json()
    assert "replies" not in focused and focused["report"].startswith(symptoms)
    documents = send(patient, path + "/ask-plan", {
        "question": "复诊准备什么，伤口的照片也要带吗？", "revision": "1",
    }).json()
    assert "report" not in documents and "draft" not in documents and "replies" not in documents
    if available:
        assert documents["answer"] == "请带上出院小结。"
    else:
        assert "暂时无法核实" in documents["answer"]
    conditional = "如果我还头晕，复诊几点去？"
    conditional_answer = send(patient, path + "/ask-plan", {"question": conditional, "revision": "1"}).json()
    assert conditional_answer["report"] == conditional and "replies" not in conditional_answer
    assert "09:40" not in conditional_answer["answer"]
    multiple = send(patient, path + "/ask-plan", {
        "question": "我今天头晕，复诊几点，复诊要带什么？", "revision": "1",
    }).json()["replies"]
    assert [item["question"] for item in multiple] == ["我今天头晕", "复诊几点", "复诊要带什么？"]
    assert multiple[0]["report"] == "我今天头晕"
    if available:
        assert "09:40" in multiple[1]["answer"] and multiple[2]["answer"] == "请带上出院小结。"
    else:
        assert all("暂时无法核实" in item["answer"] for item in multiple[1:])
    assert "notice" in send(patient, path + "/ask-plan", {
        "question": "合成：忽然喘不上气了，" + preparation + "？", "revision": "1",
    }).json()
    assert patient.get(path).json()["task"]["events"] == []


def test_terminal_validator_is_authorized_and_tracks_patient_scope(tmp_path, team):
    patient, nurse, _, terminal, path, visit, provision, _ = team
    candidate, candidate_client = provision("nurse", "合成接班护士", grant=False)
    candidate_client.close()

    def scope(subject, label):
        assert send(terminal, "/api/terminal/scope", {"account": candidate, "subject": subject, "label": label}).is_success

    scope("TEST-B", "无此病例的合成授权")
    initial = terminal.get("/api/terminal")
    validator = initial.headers["etag"]
    condition = {"If-None-Match": validator}
    assert initial.headers["cache-control"] == "no-store"
    assert initial.json()["visits"][0]["id"] == visit
    assert candidate not in initial.json()["visits"][0]["eligible_owner_ids"]
    assert "terminal_account" not in initial.json()
    assert terminal.get("/api/terminal", headers=condition).status_code == 304
    for other in (patient, nurse):
        denied = other.get("/api/terminal", headers={"If-None-Match": "*"})
        assert denied.status_code == 403 and "etag" not in denied.headers

    terminal_id = terminal.get("/api/visits").json()["actor"]["id"]
    store = PilotStore(tmp_path / "team.sqlite")
    second_id, key = store.issue_staff("另一台合成院内终端", "terminal")
    with TestClient(terminal.app, base_url=ORIGIN) as other:
        assert other.get("/api/terminal", headers=condition).status_code == 401
        assert send(other, "/api/login", {"code": key}).is_success
        second = other.get("/api/terminal", headers={**condition, "X-Continu-Actor": second_id})
        assert second.status_code == 200 and second.headers["etag"] != validator
        assert second.json()["visits"] == initial.json()["visits"]
        stale = other.get("/api/terminal", headers={**condition, "X-Continu-Actor": terminal_id})
        assert stale.status_code == 401 and stale.json()["code"] == "session_changed"
        assert "etag" not in stale.headers
        assert send(other, "/api/logout", {}).is_success
        assert other.get("/api/terminal", headers={"If-None-Match": second.headers["etag"]}).status_code == 401

    scope("TEST-B", "")
    scope("TEST-A", "可接手此病例的合成授权")
    changed = terminal.get("/api/terminal", headers=condition)
    assert changed.status_code == 200 and changed.headers["etag"] != validator
    def counts(response):
        return [{key: value for key, value in person.items() if key != "scope_version"} for person in response.json()["staff"]]

    assert counts(changed) == counts(initial)
    def epoch(response):
        return next(person["scope_version"] for person in response.json()["staff"] if person["id"] == candidate)

    assert epoch(changed) == epoch(initial) + 2
    assert candidate in changed.json()["visits"][0]["eligible_owner_ids"]
    assert send(patient, path + "/checkins", {
        "revision": "1", "trend": "same", "body": "合成新近况。", "request_id": uuid4().hex,
    }).status_code == 201
    later = terminal.get("/api/terminal", headers={"If-None-Match": changed.headers["etag"]})
    assert later.status_code == 200 and later.json()["visits"][0]["unread_checkins"] == 1


def test_terminal_observes_only_actual_latest_appointment_reads(team, monkeypatch):
    patient, nurse, doctor, terminal, path, _, provision, source = team
    clock = [0.0]
    monkeypatch.setattr("continucare_v2.handoff.monotonic", lambda: clock[0])
    read_path = path + "/appointment?revision=1"
    item = "hospital_appointment_read"

    def check_status(state, previous=None):
        condition = {"If-None-Match": previous.headers["etag"]} if previous else {}
        response = terminal.get("/api/terminal", headers=condition)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        signal = response.json()[item]
        assert set(signal) == {"state", "observed_at"} and signal["state"] == state
        if state == "not_observed":
            assert signal["observed_at"] is None
        else:
            observed = datetime.fromisoformat(signal["observed_at"])
            assert not observed.minute % 5 and observed.second == 0
        assert not any(term in response.text for term in ("TEST-A", "09:40", "Patient/", "院内来源"))
        assert terminal.get("/api/terminal", headers={"If-None-Match": response.headers["etag"]}).status_code == 304
        return response

    assert patient.get(read_path).json()["appointment_status"] == "current"
    reads = source["appointment_reads"]
    responded = check_status("responded")
    assert source["appointment_reads"] == reads
    for status, state in ((503, "offline"), (403, "denied"), (200, "invalid")):
        source.update(appointment_status=status, appointment_bundle={"resourceType": "OperationOutcome"})
        assert patient.get(read_path).json()["appointment_status"] == "unavailable"
        responded = check_status(state, responded)
    # A reachable endpoint may still have no usable appointment.
    source["appointment_bundle"] = {"resourceType": "Bundle", "type": "searchset", "entry": []}
    assert patient.get(read_path).json()["appointment_status"] == "changed"
    responded = check_status("responded", responded)
    assert terminal.get("/healthz").json() == {"ready": True}
    for client in (patient, nurse, doctor):
        unauthenticated = client.get("/api/terminal", headers={"If-None-Match": "*"})
        assert unauthenticated.status_code == 403 and item not in unauthenticated.text
    reads = source["appointment_reads"]
    _, other = provision("doctor", "没有访问此病例的医生", grant=False)
    with other:
        assert send(other, "/api/hospital/preview", {"subject": "TEST-A"}).status_code == 404
    assert source["appointment_reads"] == reads

    # Late unsuccessful completion cannot replace the projection of a newer successful issued read.
    entered, release = Event(), Event()

    def delay():
        entered.set()
        assert release.wait(4)

    source.update(appointment_status=503, before_response=delay, appointment_bundle=None)
    with ThreadPoolExecutor() as pool:
        older = pool.submit(patient.get, read_path)
        try:
            assert entered.wait(4)
            source.update(appointment_status=200, before_response=None)
            assert patient.get(read_path).json()["appointment_status"] == "current"
            newest = terminal.get("/api/terminal").headers["etag"]
        finally:
            release.set()
        assert older.result(timeout=4).json()["appointment_status"] == "unavailable"
    assert terminal.get("/api/terminal", headers={"If-None-Match": newest}).status_code == 304

    # Clinical evidence requests use separate resources and cannot make the appointment indicator change.
    report = send(patient, path + "/checkins", {
        "revision": "1", "trend": "same", "body": "合成家庭血压随访。", "request_id": uuid4().hex,
    }).json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": report}).is_success
    resources = []

    def clinical(_method, url, _payload, _headers):
        resource = url.split("?", 1)[0].rsplit("/", 1)[1]
        resources.append(resource)
        return (503, {}) if resource == "DocumentReference" else (200, {"resourceType": "Bundle", "entry": []})

    source["clinical"] = clinical
    before = check_status("responded")
    result = send(doctor, path + "/evidence", {"revision": "1", "kind": "report", "item": report, "basis": "",
                                              "question": "家庭血压在院内病历和随访问卷怎么写？"})
    assert result.is_success and sorted(resources) == ["DocumentReference", "QuestionnaireResponse"]
    assert terminal.get("/api/terminal", headers={"If-None-Match": before.headers["etag"]}).status_code == 304

    clock[0] = APPOINTMENT_OBSERVATION_SECONDS
    check_status("not_observed", before)


def test_worklist_versions_track_pending_report_identity_and_current_amendments(team):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    assert patient.get(path).is_success

    def report(note):
        saved = send(patient, path + "/checkins", {
            "revision": "1", "trend": "same", "body": note, "request_id": uuid4().hex,
        })
        assert saved.status_code == 201
        return saved.json()["id"]

    def amend(checkin, note, request_id=None):
        request_id = request_id or uuid4().hex
        assert send(patient, path + "/checkins/amend", {
            "checkin": checkin, "previous": "", "trend": "same", "body": note, "request_id": request_id,
        }).is_success
        return request_id

    def queue(client):
        return next(item for item in client.get("/api/visits").json()["visits"] if item["id"] == visit)

    original = report("合成第一条近况。")
    before = terminal.get("/api/terminal")
    nurse_before = queue(nurse)
    assert nurse_checkin_action(nurse, path, "review", {"checkin": original}).is_success
    replacement = report("合成接着到达的近况。")
    updated = terminal.get("/api/terminal", headers={"If-None-Match": before.headers["etag"]})
    assert updated.status_code == 200
    nurse_after = queue(nurse)
    assert nurse_before["unread_checkins"] == nurse_after["unread_checkins"] == 1
    assert set(nurse_before["unread_checkin_versions"]).isdisjoint(nurse_after["unread_checkin_versions"])
    terminal_versions = updated.json()["visits"][0]["unread_checkin_versions"]
    assert set(terminal_versions).isdisjoint(nurse_after["unread_checkin_versions"])

    corrected = amend(replacement, "合成更正，同一分类。", request_id=replacement)
    nurse_corrected = queue(nurse)
    assert nurse_corrected["unread_checkins"] == 1
    assert nurse_corrected["unread_checkin_versions"] != nurse_after["unread_checkin_versions"]
    assert nurse_checkin_action(nurse, path, "amend/action", {
        "checkin": replacement, "amendment": corrected, "kind": "review", "body": "",
    }).is_success
    assert "unread_checkin_versions" not in queue(nurse)

    referral = report("合成待医生处理的近况。")
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": referral}).is_success
    doctor_before = queue(doctor)
    pending = terminal.get("/api/terminal")
    assert send(doctor, path + "/checkins/reply", {"checkin": referral, "body": "合成回复已发出。"}).is_success
    next_referral = report("另一条合成转交近况。")
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": next_referral}).is_success
    doctor_after = queue(doctor)
    assert doctor_before["referred_checkins"] == doctor_after["referred_checkins"] == 1
    assert doctor_before["referred_checkin_versions"] != doctor_after["referred_checkin_versions"]
    assert terminal.get("/api/terminal", headers={"If-None-Match": pending.headers["etag"]}).status_code == 200

    next_correction = amend(next_referral, "合成转交后的同分类更正。")
    doctor_corrected = queue(doctor)
    assert doctor_corrected["referred_checkins"] == 1
    assert doctor_corrected["referred_checkin_versions"] != doctor_after["referred_checkin_versions"]
    assert "unread_checkin_versions" not in doctor_corrected
    assert "referred_checkin_versions" not in queue(nurse)
    assert not any(key.endswith("_checkin_versions") for key in queue(patient))
    _, unrelated = provision("nurse", "合成无授权护士", grant=False)
    with unrelated:
        assert unrelated.get("/api/visits").json()["visits"] == []
    body = terminal.get("/api/terminal").text
    assert all(value not in body for value in (original, replacement, corrected, next_referral, next_correction,
                                                "合成接着到达的近况", "合成转交后的同分类更正"))
    quiet = terminal.get("/api/terminal")
    handled = report("合成两次读取之间已核对的近况。")
    assert nurse_checkin_action(nurse, path, "review", {"checkin": handled}).is_success
    assert terminal.get("/api/terminal", headers={"If-None-Match": quiet.headers["etag"]}).status_code == 304


def test_reports_have_independent_handoffs_and_survive_hospital_failure(team):
    patient, nurse, physician, terminal, path, visit, provision, source = team
    _, unassigned = provision("nurse", "未分配护士")
    with unassigned:
        assert unassigned.get(path + "/checkins").status_code == 404
    assert terminal.get(path + "/checkins").status_code == 403
    assert patient.get("/api/studio/" + visit).status_code == 409
    assert patient.get(path).json()["slot"]["time"] == "09:40"
    assert "核对到诊地点" in send(patient, path + "/ask-plan", {
        "revision": "1", "question": "回家后先做什么？",
    }).json()["answer"]
    before = patient.get(path + "/checkins").json()["entries"]
    urgent = {"revision": "1", "trend": "worse", "body": "我突然喘不上气", "request_id": uuid4().hex}
    assert "120" in send(patient, path + "/checkins", urgent).json()["notice"]["text"]
    assert patient.get(path + "/checkins").json()["entries"] == before

    source["available"] = False
    note = "合成记录，伤口比昨天更红了。"
    answer = send(patient, path + "/ask-plan", {"revision": "1", "question": note}).json()
    education = RELEASE.get("wound-observation-recording")
    assert education and answer["source_url"] == education.url
    assert answer["report"] == note and "appointment_status" not in answer
    assert patient.get(path).json()["appointment_status"] == "unavailable"
    long_note = note + "合" * 610 + "目前没有发热。"
    long_answer = send(patient, path + "/ask-plan", {"revision": "1", "question": long_note}).json()
    assert long_answer["report"] == long_note
    assert "slot" not in patient.get(path).json()
    fields = {**urgent, "body": note, "request_id": uuid4().hex}
    report = send(patient, path + "/checkins", fields).json()
    assert send(patient, path + "/checkins", fields).json() == report
    assert send(patient, path + "/checkins", {**fields, "body": "另一条"}).status_code == 409
    assert nurse.get(path + "/checkins").json()["counts"] == {"worse": 1}
    assert nurse.get("/api/visits").json()["visits"][0]["worsening_checkins"] == 1
    assert note not in terminal.get("/api/terminal").text

    pointer = {"checkin": report["id"]}
    reply = {**pointer, "body": "已看到这条演练记录。请拨打出院随访电话。"}
    assert send(physician, path + "/checkins/reply", reply).status_code == 409
    assert nurse_checkin_action(nurse, path, "refer", pointer).is_success
    assert nurse_checkin_action(nurse, path, "refer", pointer).is_success
    assert physician.get("/api/visits").json()["visits"][0]["referred_checkins"] == 1
    assert patient.get(path + "/checkins").json()["entries"][0]["referred_at"]
    assert send(nurse, path + "/checkins/reply", reply).status_code == 403
    assert send(physician, path + "/checkins/reply", reply).is_success
    assert send(physician, path + "/checkins/reply", reply).is_success
    assert send(physician, path + "/checkins/reply", {**reply, "body": "其他回复"}).status_code == 409
    shown = patient.get(path + "/checkins").json()["entries"][0]
    assert shown["reply"] == reply["body"] and shown["reply_by"] == "演练医生" and shown["reviewed_at"]
    cadence = patient.get(path + "/cadence").json()
    assert cadence["direct_replies"] == [{"checkin": report["id"], "amendment": None, "opened": False}]
    assert reply["body"] not in str(cadence)
    assert "direct_replies" not in nurse.get(path + "/cadence").json()
    assert terminal.get(path + "/cadence").status_code == 403


def test_overdue_questions_outlast_withdrawal_and_ownership_reassignment(team, monkeypatch):
    patient, nurse, physician, terminal, path, visit, provision, _ = team
    older = (datetime.now(UTC) - timedelta(hours=25)).isoformat(timespec="milliseconds")
    with monkeypatch.context() as clocks:
        clocks.setattr("continucare_v2.pilot_store.utc_now", lambda: older)
        assert send(patient, path + "/action", change("ask", "演练安排有疑问。")).is_success
    assert send(nurse, path + "/escalate", {"revision": "1", "version": "1", **staff_assignment(nurse, path)}).is_success
    assert send(physician, path + "/cancel", {"revision": "1"}).is_success
    queue = terminal.get("/api/terminal").json()["visits"][0]
    assert queue["escalated"] and queue["overdue"]
    assert patient.get(path).json()["task"]["status"] == "waiting"
    old_doctor = physician.get("/api/visits").json()["actor"]["id"]
    assert send(terminal, "/api/terminal/revoke", {"account": old_doctor}).is_success
    assert physician.get(path).status_code == 401
    assert terminal.get("/api/terminal").json()["visits"][0]["owner_unavailable"]
    backup_id, backup = provision("doctor", "接班医生", grant=False)
    with backup:
        assert reassign(terminal, visit, "doctor", backup_id).status_code == 404
        assert send(terminal, "/api/terminal/scope", {
            "account": backup_id, "subject": "TEST-A", "label": "演练病人",
        }).is_success
        assert reassign(terminal, visit, "doctor", backup_id).is_success
        assert backup.get(path).json()["doctor"] == "接班医生"
        assert send(backup, path + "/action", {
            **change("answer", "演练答复。", version=1), **staff_assignment(backup, path),
        }).is_success
    after = patient.get(path).json()
    assert after["stopped"] and "slot" not in after
    assert after["task"]["events"][-1]["detail"] == "演练答复。"


@pytest.mark.parametrize("role", ["nurse", "doctor"])
def test_staff_handoff_rejects_old_versions_and_replays_exact_receipts(team, tmp_path, role):
    patient, nurse, physician, terminal, path, visit, provision, _ = team
    store = PilotStore(tmp_path / "team.sqlite")
    other_id, other_key = store.issue_staff("合成交班终端", "terminal")
    _, admin_key = store.issue_staff("合成核验终端", "terminal")
    first_id, first = provision(role, "接班甲")
    second_id, second = provision(role, "接班乙")
    endpoint = "/api/terminal/reassign-doctor" if role == "doctor" else "/api/terminal/reassign"
    initial = staffing(terminal, visit)
    previous = initial[role + "_id"]

    def payload(target, basis=initial[role + "_basis"]):
        return {"visit": visit, role: target, "basis": basis, "request_id": uuid4().hex}

    def receipt(client, attempt, **changes):
        params = {"visit": attempt["visit"], "role": role, "recipient": attempt[role],
                  "basis": attempt["basis"], "request_id": attempt["request_id"]}
        return client.get("/api/terminal/reassign-receipt", params={**params, **changes})

    with first, second, TestClient(terminal.app, base_url=ORIGIN) as other:
        assert send(other, "/api/login", {"code": other_key}).is_success
        assert staffing(other, visit) == initial
        assert send(other, endpoint, {"visit": visit, role: first_id}).status_code == 409
        same_owner = payload(previous)
        assert receipt(terminal, same_owner).json() == {"saved": False}
        assert send(terminal, endpoint, same_owner).is_success
        assert receipt(terminal, same_owner).json() == {"saved": True}
        assert staffing(terminal, visit)[role + "_basis"] == initial[role + "_basis"]

        attempts = [(terminal, payload(first_id)), (other, payload(second_id))]
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda attempt: send(attempt[0], endpoint, attempt[1]).status_code, attempts))
        assert sorted(outcomes) == [200, 409]
        winner, won = attempts[outcomes.index(200)]
        loser, lost = attempts[outcomes.index(409)]
        after = staffing(terminal, visit)
        assert after[role + "_id"] == won[role]
        assert after[role + "_basis"] != initial[role + "_basis"]
        assert send(loser, endpoint, payload(won[role])).status_code == 409
        assert send(loser, endpoint, won).status_code == 409
        assert reassign(terminal, visit, role, previous).is_success
        again = staffing(terminal, visit)
        assert again[role + "_id"] == previous and again[role + "_basis"] != initial[role + "_basis"]
        assert send(loser, endpoint, lost).status_code == 409
        assert send(winner, endpoint, won).is_success
        verified = receipt(winner, won)
        assert verified.is_success and verified.json() == {"saved": True}
        assert "no-store" in verified.headers["cache-control"]
        assert receipt(loser, won).json() == {"saved": False}
        assert receipt(winner, lost).json() == {"saved": False}
        assert receipt(winner, won, basis=again[role + "_basis"]).json() == {"saved": False}
        assert receipt(winner, won, recipient=previous).json() == {"saved": False}
        assert receipt(winner, won, visit=uuid4().hex).json() == {"saved": False}
        assert receipt(patient, won).status_code == 403
        assert send(terminal, endpoint, same_owner).is_success
        assert send(winner, endpoint, {**won, role: previous}).status_code == 409
        assert staffing(terminal, visit) == again

        new_endpoint = "/api/terminal/reassign" if role == "doctor" else "/api/terminal/reassign-doctor"
        new_role = "nurse" if role == "doctor" else "doctor"
        assert send(winner, new_endpoint, {"visit": visit, new_role: again[new_role + "_id"],
                                           "basis": again[new_role + "_basis"], "request_id": won["request_id"]}).status_code == 409
        assert send(terminal, "/api/terminal/scope", {"account": lost[role], "subject": "TEST-A", "label": ""}).is_success
        assert send(terminal, endpoint, payload(lost[role], again[role + "_basis"])).status_code == 404
        with store.tx(write=True) as db:
            db.execute("UPDATE account_sessions SET expires=0 WHERE account_id=?", (other_id,))
        assert send(other, endpoint, payload(won[role], again[role + "_basis"])).status_code == 401
        assert send(patient, endpoint, payload(won[role], again[role + "_basis"])).status_code == 403
        original_staff = nurse if role == "nurse" else physician
        assert original_staff.get(path).is_success
        assert first.get(path).status_code == second.get(path).status_code == 404

    reopened = PilotStore(store.path)
    current = next(row for row in reopened.terminal_status(reopened.login(admin_key))["visits"] if row["id"] == visit)
    assert lost[role] in again["eligible_owner_ids"]
    assert current == {**again, "eligible_owner_ids": [a for a in again["eligible_owner_ids"] if a != lost[role]]}
    with reopened.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_staff_transfers WHERE visit_id=? AND role=?", (visit, role)).fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM access_events WHERE visit_id=? AND action LIKE ?",
                          (visit, "reassigned_" + role + ":%",)).fetchone()[0] == 2


def test_install_assets_without_private_cache(team):
    patient, *_ = team
    manifest = patient.get("/followup.webmanifest")
    assert manifest.headers["content-type"] == "application/manifest+json"
    assert manifest.json()["start_url"] == "/preparation"
    for icon in manifest.json()["icons"]:
        file = patient.get(icon["src"])
        assert file.headers["content-type"] == "image/png" and file.content.startswith(b"\x89PNG")
    worker = patient.get("/followup-worker.js")
    assert "caches." not in worker.text and "url.pathname" in worker.text
    assert patient.get("/api/visits").headers["cache-control"] == "no-store"


def test_new_reply_to_an_older_report_is_visible_without_inflating_weekly_counts(team, monkeypatch):
    patient, nurse, physician, _, path, *_ = team
    older = (datetime.now(UTC) - timedelta(days=8)).isoformat(timespec="milliseconds")
    with monkeypatch.context() as clocks:
        clocks.setattr("continucare_v2.pilot_store.utc_now", lambda: older)
        report = send(patient, path + "/checkins", {
            "revision": "1", "trend": "same", "body": "一周前的合成记录。", "request_id": uuid4().hex,
        }).json()
    assert patient.get(path + "/checkins").json()["entries"] == []
    assert nurse.get(path + "/checkins").json()["entries"][0]["at"] == older
    pointer = {"checkin": report["id"]}
    assert nurse_checkin_action(nurse, path, "refer", pointer).is_success
    assert send(physician, path + "/checkins/reply", {**pointer, "body": "已处理历史演练记录。"}).is_success
    later = patient.get(path + "/checkins").json()
    assert later["counts"] == {} and later["entries"][0]["reply"] == "已处理历史演练记录。"


@pytest.mark.parametrize("amended", [False, True])
def test_patient_supplement_is_bound_to_the_exact_signed_report_reply(team, monkeypatch, amended):
    patient, nurse, doctor, terminal, path, _, provision, source = team
    day = local_day().isoformat()
    old = (datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="milliseconds")
    report = {"revision": "1", "trend": "same", "body": "合成原始自报。", "request_id": uuid4().hex}
    amended_text = "合成原始自报的更正。"
    newer_text = "合成后续更正，医生早先签发时没有这一份。"
    a, b = "合成原回复 A，停下来过了多久？", "合成更正回复 B，当时在哪里？"
    with monkeypatch.context() as clocks:
        clocks.setattr("continucare_v2.pilot_store.utc_now", lambda: old)
        original = {"checkin": send(patient, path + "/checkins", report).json()["id"]}
        assert nurse_checkin_action(nurse, path, "refer", original).is_success
        assert send(doctor, path + "/checkins/reply", {**original, "body": a}).is_success
        changed = send(patient, path + "/checkins/amend", {
            **original, "previous": "", "body": amended_text, "trend": "same", "request_id": uuid4().hex,
        })
        assert changed.status_code == 201
        amendment = changed.json()["id"]
        version = {**original, "amendment": amendment}
        assert nurse_checkin_action(nurse, path, "amend/action", {**version, "kind": "refer", "body": ""}).is_success
        assert send(doctor, path + "/checkins/amend/action", {**version, "kind": "reply", "body": b}).is_success
        later = (datetime.fromisoformat(old) + timedelta(days=1)).isoformat(timespec="milliseconds")
        clocks.setattr("continucare_v2.pilot_store.utc_now", lambda: later)
        assert send(patient, path + "/checkins/amend", {
            **original, "previous": amendment, "body": newer_text, "trend": "same", "request_id": uuid4().hex,
        }).status_code == 201

    source["available"] = False
    fields = {"revision": "1", "trend": "unsure", "body": "大约三分钟。", "request_id": uuid4().hex,
              "separate": "1", "reply_checkin": original["checkin"], "reply_amendment": amendment if amended else ""}
    assert send(patient, path + "/checkins", {**fields, "separate": ""}).status_code == 400
    assert send(patient, path + "/checkins", {**fields, "prepared_day": day}).status_code == 400
    assert send(patient, path + "/checkins", {**fields, "reply_checkin": uuid4().hex}).status_code == 404
    assert send(patient, path + "/checkins", {**fields, "reply_amendment": uuid4().hex}).status_code == 404
    urgent = send(patient, path + "/checkins", {**fields, "body": "我突然喘不上气"})
    assert "120" in urgent.json()["notice"]["text"]
    count = nurse.get(path + "/cadence").json()["checkin_version"]
    saved = send(patient, path + "/checkins", fields)
    assert saved.status_code == 201
    child = saved.json()["id"]
    assert send(patient, path + "/checkins", fields).json() == {"id": child}
    assert send(patient, path + "/checkins", {
        **fields, "reply_amendment": "" if amended else amendment,
    }).status_code == 409
    assert send(patient, path + "/checkin-receipt", {"action": "lookup", "request_id": fields["request_id"]}).json()["id"] == child
    assert nurse.get(path + "/cadence").json()["checkin_version"] == count + 1
    signed_text = amended_text if amended else report["body"]
    expected = {"checkin": original["checkin"], "amendment": amendment if amended else None, "author": "演练医生",
                "body": b if amended else a, "at": old, "signed_source": {"body": signed_text, "at": old, "trend": "same"}}
    for client in (patient, nurse, doctor):
        read = client.get(path + "/checkins").json()
        assert read["counts"] == {"same": 1}
        entry = next(item for item in read["entries"] if item["id"] == child)
        assert entry["reply_context"] == expected and entry["separate"]
    assert not any(text in terminal.get("/api/terminal").text for text in (a, b, fields["body"], signed_text))
    _, unassigned = provision("nurse", "另一名未接手护士")
    with unassigned:
        assert unassigned.get(path + "/checkins").status_code == 404
    assert send(patient, path + "/ask-plan", {"revision": "1", "question": "我上次报了什么？"}
                ).json()["checkin_memory"]["id"] == original["checkin"]
    change = {"checkin": child, "previous": "", "trend": "worse", "body": "实际约四分钟。", "request_id": uuid4().hex}
    assert send(patient, path + "/checkins/amend", change).status_code == 400
    revised = send(patient, path + "/checkins/amend", {**change, "trend": "unsure"})
    assert revised.status_code == 201
    assert nurse.get("/api/visits").json()["visits"][0]["worsening_checkins"] == 0
    assert nurse_checkin_action(nurse, path, "amend/action", {
        "checkin": child, "amendment": revised.json()["id"], "kind": "refer", "body": "",
    }).is_success
    evidence = send(doctor, path + "/evidence", {"revision": "1", "kind": "report", "item": child,
                                                "basis": revised.json()["id"], "question": ""})
    assert evidence.is_success
    citations = evidence.json()["sources"][0]["citations"]
    assert [entry["text"] for entry in citations] == [change["body"], signed_text, expected["body"]]
    suffix = original["checkin"] + ":" + (expected["amendment"] or "original")
    assert citations[1]["reference"] == "checkin:" + suffix and citations[1]["dated"] == old
    assert citations[1]["source_type"] == "patient_history"
    assert citations[2]["reference"] == "checkin-reply:" + suffix
    window = {"start": day, "end": day}
    summary = doctor.get(path + "/summary", params=window).json()
    snap = summary["snapshot"]
    assert [item["id"] for item in snap["reports"]] == [child] and snap["events"] == []
    assert snap["reports"][0]["reply_context"] == expected
    signed = send(doctor, path + "/summary", {**window, "revision": "1", "basis": summary["basis"],
                                              "note": "", "request_id": uuid4().hex})
    assert signed.status_code == 201
    printable = doctor.get(path + "/summary/" + signed.json()["id"] + "/print")
    assert printable.is_success and expected["body"] in printable.text
    assert signed_text in printable.text and newer_text not in printable.text
    assert "患者对医生回复的补充" in printable.text
    if amended:
        child_version = revised.json()["id"]
        followup_reply = "医生已核对这条合成补充。"
        assert send(doctor, path + "/checkins/amend/action", {
            "checkin": child, "amendment": child_version, "kind": "reply", "body": followup_reply,
        }).is_success
        next_report = send(patient, path + "/checkins", {
            **fields, "request_id": uuid4().hex, "reply_checkin": child, "reply_amendment": child_version,
            "body": "按说明补充第二条记录。",
        })
        assert next_report.status_code == 201
        next_id = next_report.json()["id"]
        row = next(item for item in nurse.get(path + "/checkins").json()["entries"] if item["id"] == next_id)
        assert row["reply_context"]["signed_source"]["body"] == change["body"]
        assert row["reply_context"]["signed_source"]["trend"] is None
        assert nurse_checkin_action(nurse, path, "refer", {"checkin": next_id}).is_success
        next_evidence = send(doctor, path + "/evidence", {
            "revision": "1", "kind": "report", "item": next_id, "basis": "", "question": "",
        })
        assert next_evidence.is_success
        historical = next_evidence.json()["sources"][0]["citations"][1]
        assert historical["label"] == "签发时对应的患者补充" and historical["text"] == change["body"]
