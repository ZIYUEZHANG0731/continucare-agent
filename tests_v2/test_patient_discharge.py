from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from starlette.testclient import TestClient
from test_handoff_review import stub_api

from continucare_v2.discharge import hospital_namespace
from continucare_v2.handoff import HospitalReader
from continucare_v2.handoff_bench import appointment, bundle
from continucare_v2.harness import CareHarness
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day

ORIGIN = "http://127.0.0.1:8799"


def hospital_bundle(day, time="09:40", place="西区门诊三楼"):
    record = appointment("AP-MOBILE", patient="TEST-A", start=day + "T" + time + ":00+08:00")
    record["resource"]["participant"][1]["actor"]["display"] = place
    return bundle(record)


def send(client, route, payload):
    return client.post(route, json=payload, headers={"Origin": ORIGIN})


def test_hospital_publish_is_scoped_and_change_keeps_patient_question(tmp_path, monkeypatch):
    database = tmp_path / "pilot.sqlite"
    store = PilotStore(database)
    staff_id, staff_key = store.coordinator("合成随访协调员")
    _, other_key = store.coordinator("另一位人员")
    day = (local_day() + timedelta(days=4)).isoformat()
    source = {"time": "09:40", "place": "西区门诊三楼", "available": True}
    reads = []

    def hospital(method, path, payload, headers):
        assert method == "GET"
        reads.append(parse_qs(urlsplit(path).query)["patient"][0])
        if source["available"]:
            return 200, hospital_bundle(day, source["time"], source["place"])
        return 503, {}

    with stub_api(hospital) as address:
        namespace = hospital_namespace(address)
        store.set_hospital_scope(staff_id, namespace, "TEST-A", "演练患者")
        app = create_pilot_app(database, origin=ORIGIN, hospital=HospitalReader(address))
        with (TestClient(app, base_url=ORIGIN) as staff, TestClient(app, base_url=ORIGIN) as other,
              TestClient(app, base_url=ORIGIN) as patient):
            assert send(staff, "/api/login", {"code": staff_key}).is_success
            assert send(other, "/api/login", {"code": other_key}).is_success
            assert staff.get("/api/visits").json()["patients"] == [{"subject": "TEST-A", "label": "演练患者"}]
            assert other.get("/api/visits").json()["patients"] == []
            assert send(other, "/api/hospital/preview", {"subject": "TEST-A"}).status_code == 404
            assert reads == []
            assert send(patient, "/api/invite", {"code": staff_key}).status_code == 401
            preview = send(staff, "/api/hospital/preview", {"subject": "TEST-A"}).json()
            issue = {
                "subject": "TEST-A", "fingerprint": preview["fingerprint"], "kind": "check-appointment",
                "contact": "010-55550123，工作日 9–17 点", "instruction": "请带上出院小结。",
                "request_id": uuid4().hex,
            }
            source["time"] = "10:10"
            assert send(staff, "/api/hospital/publish", issue).status_code == 409
            preview = send(staff, "/api/hospital/preview", {"subject": "TEST-A"}).json()
            issue["fingerprint"] = preview["fingerprint"]
            assert send(staff, "/api/hospital/publish", {
                **issue, "instruction": "报到时间：08:10\n到诊地点：旧地方",
            }).status_code == 400
            created = send(staff, "/api/hospital/publish", issue)
            assert created.status_code == 201
            visit, invite = created.json().values()
            assert send(staff, "/api/hospital/publish", issue).json() == {"id": visit, "access_code": None}
            assert send(staff, "/api/hospital/publish", {**issue, "request_id": uuid4().hex}).status_code == 409
            assert send(patient, "/api/invite", {"code": invite}).status_code == 200
            root = "/api/visits/" + visit
            detail = patient.get(root).json()
            assert detail["slot"] == {"day": day, "time": "10:10", "place": "西区门诊三楼"}
            assert detail["telephone"] == "01055550123" and detail["appointment_status"] == "current"
            assert "TEST-A" not in patient.get(root).text and "合成示例" not in patient.get(root).text
            assert patient.get("/api/studio/" + visit).status_code == 409
            assert other.get(root).status_code == 404
            assert send(patient, "/api/hospital/preview", {"subject": "TEST-A"}).status_code == 403

            waiting, proceed = Event(), Event()
            inquire = CareHarness.inquire

            def paused_inquiry(engine, *args, **kwargs):
                waiting.set()
                assert proceed.wait(5)
                return inquire(engine, *args, **kwargs)

            with monkeypatch.context() as holds, ThreadPoolExecutor() as worker:
                holds.setattr(CareHarness, "inquire", paused_inquiry)
                pending = worker.submit(send, patient, root + "/ask-plan", {
                    "revision": "1", "question": "复诊几点到？药单怎么整理？",
                })
                try:
                    assert waiting.wait(5)
                    store.set_hospital_scope(staff_id, namespace, "TEST-A", "")
                finally:
                    proceed.set()
                invalidated = pending.result(timeout=5)
                assert invalidated.status_code == 409 and "西区门诊三楼" not in invalidated.text
            store.set_hospital_scope(staff_id, namespace, "TEST-A", "演练患者")

            source.update(time="11:20", place="东区门诊一楼")
            state = patient.get(root).json()
            assert state["appointment_status"] == "changed" and "slot" not in state and "appointment" not in state
            question = send(patient, root + "/ask-plan", {"revision": "1", "question": "我应该在哪儿报到"})
            assert question.json()["contact"] and "西区门诊" not in question.text
            blocked = send(patient, root + "/action", {
                "revision": "1", "version": "0", "action": "finish", "detail": "", "request_id": uuid4().hex,
            })
            assert blocked.status_code == 409
            source["available"] = False
            assert patient.get(root).json()["appointment_status"] == "unavailable"
            assert send(patient, root + "/action", {
                "revision": "1", "version": "0", "action": "ask", "detail": "我应该去哪个院区？",
                "request_id": uuid4().hex,
            }).status_code == 200

            source["available"] = True
            new = send(staff, root + "/preview-his", {"revision": "1"}).json()
            revision = {"revision": "1", "instruction": issue["instruction"],
                        "contact": issue["contact"], "kind": issue["kind"], "fingerprint": new["fingerprint"]}
            assert send(patient, root + "/refresh-his", revision).status_code == 403
            assert send(staff, root + "/refresh-his", revision).status_code == 200
            latest = patient.get(root).json()
            assert latest["slot"]["place"] == "东区门诊一楼" and latest["revision"] == 2
            assert latest["task"]["status"] == "waiting"
            assert latest["task"]["events"][0]["detail"] == "我应该去哪个院区？"
            store.set_hospital_scope(staff_id, namespace, "TEST-A", "")
            count = len(reads)
            assert patient.get(root).json()["appointment_status"] == "unavailable"
            assert len(reads) == count


def test_recovered_hospital_can_replace_a_cancelled_appointment_without_a_new_patient_invite(tmp_path):
    database = tmp_path / "hospital-rebooking.sqlite"
    store = PilotStore(database)
    doctor_id, doctor_key = store.issue_staff("合成改约医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成改约护士", "nurse")
    _, other_key = store.issue_staff("合成其他医生", "doctor")
    old_day, new_day = ((local_day() + timedelta(days=n)).isoformat() for n in (4, 5))
    old = appointment("REBOOK-A", patient="TEST-A", start=old_day + "T09:40:00+08:00")
    cancelled = appointment("REBOOK-A", patient="TEST-A", start=old_day + "T09:40:00+08:00", status="cancelled")
    replacement = appointment("REBOOK-B", patient="TEST-A", start=new_day + "T11:25:00+08:00")
    replacement["resource"]["participant"][1]["actor"]["display"] = "合成改约新院区"
    simultaneous = new_day + "T13:00:00+08:00"
    incomplete = appointment("REBOOK-MISSING", patient="TEST-A", start=simultaneous)
    incomplete["resource"]["participant"].pop()
    source = bundle(old)
    offline = False
    reads = []

    def hospital(method, path, payload, headers):
        assert method == "GET"
        reads.append(parse_qs(urlsplit(path).query)["patient"])
        return (503, {}) if offline else (200, source)

    with stub_api(hospital) as address:
        namespace = hospital_namespace(address)
        for account in (doctor_id, nurse_id):
            store.set_hospital_scope(account, namespace, "TEST-A", "合成改约患者")
        app = create_pilot_app(database, origin=ORIGIN, hospital=HospitalReader(address))
        with (TestClient(app, base_url=ORIGIN) as doctor, TestClient(app, base_url=ORIGIN) as nurse,
              TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as other):
            for client, key in ((doctor, doctor_key), (nurse, nurse_key), (other, other_key)):
                assert send(client, "/api/login", {"code": key}).is_success
            preview = send(doctor, "/api/hospital/preview", {"subject": "TEST-A"}).json()
            plan = {"kind": "check-appointment", "instruction": "请携带合成材料。",
                    "contact": "010-55550123，工作日 9–17 点"}
            issued = send(doctor, "/api/hospital/publish", {
                **plan, "subject": "TEST-A", "fingerprint": preview["fingerprint"], "nurse": nurse_id,
                "request_id": uuid4().hex,
            })
            assert issued.status_code == 201
            visit = issued.json()["id"]
            root = "/api/visits/" + visit
            invite = store.release_invitation(store.login(nurse_key), visit, 1, uuid4().hex)
            assert send(patient, "/api/invite", {"code": invite}).is_success
            assert patient.get(root).json()["slot"]["time"] == "09:40"
            offline = True
            assert patient.get(root).json()["appointment_status"] == "unavailable"
            assert send(doctor, root + "/preview-his", {"revision": "1"}).status_code == 503
            note = "请确认我应该去哪边复诊。"
            assert send(patient, root + "/action", {
                "revision": "1", "version": "0", "action": "ask", "detail": note, "request_id": uuid4().hex,
            }).is_success

            offline = False
            source = bundle(cancelled, replacement)
            before_sign = patient.get(root)
            unverified = before_sign.json()
            assert unverified["appointment_status"] == "changed"
            assert unverified.keys().isdisjoint({"slot", "appointment", "checked_at", "instruction", "provenance"})
            assert all(place not in before_sign.text for place in ("西区门诊", "合成改约新院区"))
            paper = {"day": new_day, "time": "11:25", "place": "合成改约新院区"}
            before_paper = send(patient, root + "/compare-paper", {"revision": "1", **paper}).json()
            assert before_paper["state"] == "unavailable" and before_paper["appointment_status"] == "changed"
            assert "合成改约新院区" not in send(patient, root + "/ask-plan", {
                "revision": "1", "question": "我几点到，去哪个院区？",
            }).text
            assert send(doctor, "/api/hospital/preview", {"subject": "TEST-A"}).status_code == 409
            count = len(reads)
            for client, expected in ((patient, 403), (nurse, 403), (other, 404)):
                assert send(client, root + "/preview-his", {"revision": "1"}).status_code == expected
            assert len(reads) == count

            for blocked in (
                bundle(cancelled),
                bundle(cancelled, replacement, appointment("REBOOK-ACTIVE", patient="TEST-A", start=simultaneous)),
                bundle(cancelled, replacement, appointment("REBOOK-FOREIGN", patient="TEST-B", status="cancelled", start=simultaneous)),
                bundle(cancelled, replacement, appointment("REBOOK-FAILED", patient="TEST-A", status="noshow", start=simultaneous)),
                bundle(cancelled, replacement, appointment("REBOOK-WAIT", patient="TEST-A", status="pending", start=simultaneous)),
                bundle(cancelled, incomplete),
                {**bundle(cancelled, replacement), "total": 3},
            ):
                source = blocked
                assert send(doctor, root + "/preview-his", {"revision": "1"}).status_code == 409
            source = bundle(cancelled, replacement)
            proposal = send(doctor, root + "/preview-his", {"revision": "1"})
            assert proposal.status_code == 200
            assert proposal.json()["slot"] == paper and proposal.json()["reference_changed"] is True
            assert proposal.json()["previous_reference"] == "Appointment/REBOOK-A"
            assert proposal.json()["previous_slot"]["time"] == "09:40"
            revision = {**plan, "revision": "1", "fingerprint": proposal.json()["fingerprint"]}
            assert send(doctor, root + "/refresh-his", revision).status_code == 409
            assert send(doctor, root + "/refresh-his", {
                **revision, "confirmed_reference": "Appointment/REBOOK-A",
            }).status_code == 409
            revision["confirmed_reference"] = "Appointment/REBOOK-B"
            source = bundle(cancelled, appointment("REBOOK-C", patient="TEST-A", start=new_day + "T10:50:00+08:00"))
            assert send(doctor, root + "/refresh-his", revision).status_code == 409
            assert patient.get(root).json()["revision"] == 1
            source = bundle(cancelled, replacement)
            assert send(doctor, root + "/refresh-his", revision).is_success
            signed = patient.get(root).json()
            assert signed["appointment_status"] == "current" and signed["slot"] == paper
            assert signed["revision"] == 2 and signed["task"]["events"][0]["detail"] == note
            assert send(patient, root + "/compare-paper", {"revision": "2", **paper}).json()["state"] == "matching"
            answer = send(patient, root + "/ask-plan", {"revision": "2", "question": "复诊几点到？"})
            assert "11:25" in answer.json()["answer"] and "09:40" not in answer.json()["answer"]
            assert all(item == ["Patient/TEST-A"] for item in reads)


def test_doctor_can_confirm_saved_hospital_publication_while_source_is_unavailable(tmp_path):
    database = tmp_path / "publication-confirmation.sqlite"
    store = PilotStore(database)
    doctor_id, doctor_key = store.issue_staff("合成签发医生", "doctor")
    _, other_key = store.issue_staff("合成其他医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    day = (local_day() + timedelta(days=4)).isoformat()
    reachable = True
    reads = []
    held, release = Event(), Event()
    hold_next = False

    def hospital(method, path, payload, headers):
        nonlocal hold_next
        reads.append(path)
        if hold_next:
            hold_next = False
            held.set()
            assert release.wait(5)
            return 503, {}
        return (200, hospital_bundle(day)) if reachable else (503, {})

    with stub_api(hospital) as address:
        namespace = hospital_namespace(address)
        for account in (doctor_id, nurse_id):
            store.set_hospital_scope(account, namespace, "TEST-A", "合成签发患者")
        app = create_pilot_app(database, origin=ORIGIN, hospital=HospitalReader(address))
        with (TestClient(app, base_url=ORIGIN) as doctor, TestClient(app, base_url=ORIGIN) as nurse,
              TestClient(app, base_url=ORIGIN) as other):
            for client, key in ((doctor, doctor_key), (nurse, nurse_key), (other, other_key)):
                assert send(client, "/api/login", {"code": key}).is_success
            route = "/api/hospital/publish"
            preview = send(doctor, "/api/hospital/preview", {"subject": "TEST-A"}).json()
            issue = {
                "request_id": uuid4().hex, "subject": "TEST-A", "fingerprint": preview["fingerprint"],
                "nurse": nurse_id, "kind": "check-appointment", "contact": "合成科室工作日接听。",
                "instruction": "请带上出院小结。",
            }
            hold_next = True
            with ThreadPoolExecutor() as worker:
                slow = worker.submit(send, doctor, route, issue)
                try:
                    assert held.wait(5)
                    saved = send(doctor, route, issue)
                    assert saved.status_code == 201
                finally:
                    release.set()
                assert slow.result(timeout=5).json() == saved.json()
            visits = nurse.get("/api/visits").json()["visits"]
            assert len(visits) == 1
            visit = visits[0]["id"]
            assert saved.json() == {"id": visit, "access_code": None}
            reachable = False
            before = len(reads)

            recovered = send(doctor, route, issue)
            assert recovered.status_code == 201
            assert recovered.json() == {"id": visit, "access_code": None}
            for change in ({"instruction": "不同说明。"}, {"contact": "另一接听时段。"},
                           {"fingerprint": "f" * 64}, {"nurse": uuid4().hex}, {"subject": "TEST-B"}):
                assert send(doctor, route, {**issue, **change}).status_code == 409
            assert send(doctor, route, {**issue, "request_id": uuid4().hex}).status_code == 503
            assert len(reads) == before + 1
            assert send(other, route, issue).status_code == 404
            assert len(reads) == before + 1
            assert [row["id"] for row in nurse.get("/api/visits").json()["visits"]] == [visit]

            store.set_hospital_scope(doctor_id, namespace, "TEST-A", "名册更新后的合成称呼")
            assert send(doctor, route, issue).json() == recovered.json()
            store.set_hospital_scope(doctor_id, namespace, "TEST-A", "")
            denied = send(doctor, route, issue)
            assert denied.status_code == 404 and visit not in denied.text
            assert len(reads) == before + 1


def test_expired_or_rotated_patient_invitation_cannot_restore_old_session(tmp_path):
    database = tmp_path / "invite.sqlite"
    store = PilotStore(database)
    _, key = store.coordinator("演练协调员")
    app = create_pilot_app(database, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as staff, TestClient(app, base_url=ORIGIN) as patient:
        assert send(staff, "/api/login", {"code": key}).is_success
        created = send(staff, "/api/visits", {
            "label": "合成患者", "contact": "010-55550123", "kind": "check-appointment",
            "provenance": "由医护核对", "instruction": "请带上出院小结。",
            "appointment": (local_day() + timedelta(days=4)).isoformat(), "request_id": uuid4().hex,
        }).json()
        root = "/api/visits/" + created["id"]
        assert send(patient, "/api/invite", {"code": created["access_code"]}).is_success
        new = send(staff, root + "/reissue", {}).json()["access_code"]
        assert patient.get(root).status_code == 401
        assert send(patient, "/api/invite", {"code": created["access_code"]}).status_code == 401
        assert send(patient, "/api/invite", {"code": new}).status_code == 200


def test_withdrawal_during_his_read_never_returns_old_appointment(tmp_path):
    file = tmp_path / "withdraw.sqlite"
    store = PilotStore(file)
    account, staff_key = store.coordinator("合成协调员")
    actor = store.login(staff_key)
    day = (local_day() + timedelta(days=4)).isoformat()
    withheld = None

    def hospital(*_args):
        if withheld:
            store.withdraw(actor, withheld, 1)
        return 200, hospital_bundle(day)

    with stub_api(hospital) as address:
        store.set_hospital_scope(account, hospital_namespace(address), "TEST-A", "合成患者")
        app = create_pilot_app(file, origin=ORIGIN, hospital=HospitalReader(address))
        with TestClient(app, base_url=ORIGIN) as staff, TestClient(app, base_url=ORIGIN) as patient:
            assert send(staff, "/api/login", {"code": staff_key}).is_success
            preview = send(staff, "/api/hospital/preview", {"subject": "TEST-A"}).json()
            created = send(staff, "/api/hospital/publish", {
                "subject": "TEST-A", "fingerprint": preview["fingerprint"], "kind": "check-appointment",
                "contact": "010-55550123", "instruction": "请带出院小结。", "request_id": uuid4().hex,
            }).json()
            assert send(patient, "/api/invite", {"code": created["access_code"]}).is_success
            withheld = created["id"]
            updated = patient.get(f"/api/visits/{withheld}")
            assert updated.is_success and updated.json()["stopped"]
            assert all(field not in updated.json() for field in ("slot", "appointment", "instruction"))


def test_hospital_update_cannot_restore_a_plan_withdrawn_during_the_source_read(tmp_path):
    file = tmp_path / "withdraw-during-refresh.sqlite"
    store = PilotStore(file)
    account, staff_key = store.coordinator("合成授权协调员")
    actor = store.login(staff_key)
    day = (local_day() + timedelta(days=4)).isoformat()
    withdraw_on_read = None

    def hospital(*_args):
        nonlocal withdraw_on_read
        if withdraw_on_read:
            store.withdraw(actor, withdraw_on_read, 1)
            withdraw_on_read = None
        return 200, hospital_bundle(day)

    with stub_api(hospital) as address:
        store.set_hospital_scope(account, hospital_namespace(address), "TEST-A", "合成患者")
        app = create_pilot_app(file, origin=ORIGIN, hospital=HospitalReader(address))
        with TestClient(app, base_url=ORIGIN) as staff, TestClient(app, base_url=ORIGIN) as patient:
            assert send(staff, "/api/login", {"code": staff_key}).is_success
            initial = send(staff, "/api/hospital/preview", {"subject": "TEST-A"}).json()
            plan = {"kind": "check-appointment", "contact": "010-55550123", "instruction": "请带合成出院小结。"}
            created = send(staff, "/api/hospital/publish", {
                **plan, "subject": "TEST-A", "fingerprint": initial["fingerprint"], "request_id": uuid4().hex,
            }).json()
            assert send(patient, "/api/invite", {"code": created["access_code"]}).is_success
            root = "/api/visits/" + created["id"]
            verified = send(staff, root + "/preview-his", {"revision": "1"}).json()
            candidate = {**plan, "revision": "1", "instruction": "新版合成说明。", "fingerprint": verified["fingerprint"]}
            withdraw_on_read = created["id"]
            assert send(staff, root + "/refresh-his", candidate).status_code == 409
            stopped = patient.get(root).json()
            assert stopped["stopped"] and stopped["revision"] == 1
            assert all(field not in stopped for field in ("slot", "appointment", "instruction"))
            assert send(staff, root + "/refresh-his", {**candidate, "was_withdrawn": "0"}).status_code == 409
            assert send(staff, root + "/refresh-his", {**candidate, "was_withdrawn": "x"}).status_code == 400
            preview = send(staff, root + "/preview-his", {"revision": "1"}).json()
            explicit = {**candidate, "fingerprint": preview["fingerprint"], "was_withdrawn": "1"}
            assert send(staff, root + "/refresh-his", explicit).is_success
            restored = patient.get(root).json()
            assert restored["revision"] == 2 and not restored["stopped"]
            assert restored["instruction"] == candidate["instruction"]
