from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Event
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from starlette.testclient import TestClient
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, send

from continucare_v2.discharge import hospital_namespace
from continucare_v2.handoff import HospitalReader
from continucare_v2.handoff_bench import appointment, bundle
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day


def hospital_item(identifier, day, time, clinic, patient="TEST-A"):
    item = appointment(identifier, patient=patient, start=f"{day}T{time}:00+08:00")
    item["resource"]["participant"][1]["actor"]["display"] = "合成门诊二楼"
    item["resource"]["specialty"] = [{"text": clinic}]
    return item


def test_empty_or_multiple_choices_cannot_redirect_patient_or_replay_a_different_selection(tmp_path):
    store = PilotStore(tmp_path / "selection.sqlite")
    staff_id, staff_code = store.coordinator("合成医生")
    day = (local_day() + timedelta(days=4)).isoformat()
    first = hospital_item("AP-ALPHA", day, "09:10", "合成骨科")
    chosen = hospital_item("AP-BETA", day, "14:35", "合成心内科")
    same_slot = hospital_item("AP-GAMMA", day, "14:35", "合成肾内科")
    other_subject = hospital_item("AP-BETA", day, "14:35", "合成心内科", patient="TEST-B")
    sources = {"Patient/TEST-A": bundle(chosen, same_slot, first), "Patient/TEST-B": bundle(other_subject)}
    reachable = True

    def hospital(method, path, _payload, _headers):
        assert method == "GET"
        subject, = parse_qs(urlsplit(path).query)["patient"]
        return (200, sources[subject]) if reachable else (503, {})

    listed = {"subject": "TEST-A", "choose": "1"}
    selected = {**listed, "reference": "Appointment/AP-BETA"}
    basics = {"instruction": "带上合成出院资料。", "kind": "check-appointment", "contact": "010-55550123"}
    with stub_api(hospital) as url:
        scope = hospital_namespace(url)
        for subject in ("TEST-A", "TEST-B"):
            store.set_hospital_scope(staff_id, scope, subject, "合成患者 " + subject)
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=HospitalReader(url))
        with (TestClient(app, base_url=ORIGIN) as staff, TestClient(app, base_url=ORIGIN) as patient):
            assert send(staff, "/api/login", {"code": staff_code}).is_success
            assert send(staff, "/api/hospital/preview", {"subject": "TEST-A"}).status_code == 409
            offer = send(staff, "/api/hospital/preview", listed)
            assert offer.is_success and "fingerprint" not in offer.json()
            assert [item["reference"] for item in offer.json()["choices"]] == [
                "Appointment/AP-ALPHA", "Appointment/AP-BETA", "Appointment/AP-GAMMA",
            ]
            preview = send(staff, "/api/hospital/preview", selected).json()
            assert preview["choices"][1]["labels"] == ["合成心内科"]
            payload = {**basics, "request_id": uuid4().hex, "subject": selected["subject"],
                       "fingerprint": preview["fingerprint"], "reference": selected["reference"]}
            assert send(staff, "/api/hospital/publish", {**payload, "subject": "TEST-B"}).status_code == 409
            assert send(staff, "/api/hospital/publish", {**payload, "reference": ""}).status_code == 409
            chosen["resource"]["specialty"] = [{"text": "合成专病门诊"}]
            stale = send(staff, "/api/hospital/publish", payload)
            assert stale.status_code == 409 and stale.json()["code"] == "appointment_choice_changed"
            preview = send(staff, "/api/hospital/preview", selected).json()
            assert preview["choices"][1]["labels"] == ["合成专病门诊"]
            payload["fingerprint"] = preview["fingerprint"]
            issued = send(staff, "/api/hospital/publish", payload)
            assert issued.status_code == 201
            visit = issued.json()["id"]
            root = "/api/visits/" + visit
            assert send(patient, "/api/invite", {"code": issued.json()["access_code"]}).is_success
            assert send(patient, "/api/hospital/preview", listed).status_code == 403
            first["resource"]["start"] = f"{day}T12:10:00+08:00"
            sources["Patient/TEST-A"] = bundle(same_slot, first, chosen)
            verified = patient.get(root).json()
            assert verified["appointment_status"] == "current" and verified["slot"]["time"] == "14:35"
            assert send(staff, "/api/hospital/preview", selected).json()["fingerprint"] == payload["fingerprint"]

            reachable = False
            assert send(staff, "/api/hospital/publish", payload).json() == {"id": visit, "access_code": None}
            wrong_replay = send(staff, "/api/hospital/publish", {**payload, "reference": "Appointment/AP-GAMMA"})
            assert wrong_replay.status_code == 409
            assert patient.get(root).json()["appointment_status"] == "unavailable"
            reachable = True
            chosen["resource"]["status"] = "cancelled"
            inaccessible = patient.get(root).json()
            assert inaccessible["appointment_status"] == "changed" and "slot" not in inaccessible
            assert "14:35" not in send(patient, root + "/ask-plan", {
                "question": "我复诊几点到？", "revision": "1",
            }).text
            comparison = send(patient, root + "/compare-paper", {
                "revision": "1", "day": day, "time": "14:35", "place": "合成门诊二楼",
            }).json()
            assert comparison["state"] == "unavailable" and comparison["appointment_status"] == "changed"
            options = send(staff, root + "/preview-his", {"revision": "1", "choose": "1"}).json()
            assert options["previous_reference"] == selected["reference"] and "reference" not in options
            proposed = send(staff, root + "/preview-his", {
                "revision": "1", "choose": "1", "reference": "Appointment/AP-ALPHA",
            }).json()
            assert proposed["reference_changed"]
            revised = {**basics, "revision": "1", "reference": proposed["reference"],
                       "fingerprint": proposed["fingerprint"]}
            assert send(staff, root + "/refresh-his", revised).status_code == 409
            assert send(staff, root + "/refresh-his", {
                **revised, "confirmed_reference": proposed["reference"],
            }).is_success
            assert patient.get(root).json()["slot"]["time"] == "12:10"


def test_offers_require_complete_authorized_fhir_scope_and_exact_scheduling_evidence(tmp_path):
    store = PilotStore(tmp_path / "protected-choices.sqlite")
    staff_id, staff_code = store.coordinator("合成医生")
    day = (local_day() + timedelta(days=4)).isoformat()
    first = hospital_item("AP-MAIN", day, "09:10", "合成骨科")
    alternative = hospital_item("AP-OTHER", day, "11:00", "合成普外科")
    source = bundle(first, alternative)
    holds, release = Event(), Event()
    paused = False

    def hospital(*_args):
        if paused:
            holds.set()
            assert release.wait(5)
        return 200, source

    request = {"subject": "TEST-A", "choose": "1"}
    with stub_api(hospital) as url:
        scope = hospital_namespace(url)
        store.set_hospital_scope(staff_id, scope, "TEST-A", "合成预约患者")
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=HospitalReader(url))
        first["resource"]["participant"][0]["actor"]["reference"] = url + "/Patient/TEST-A/_history/7"
        first["resource"]["participant"].append({
            "actor": {"reference": url + "/Practitioner/ONE", "display": "合成医生甲"}, "status": "accepted",
        })
        with TestClient(app, base_url=ORIGIN) as staff:
            assert send(staff, "/api/login", {"code": staff_code}).is_success
            selected = {**request, "reference": "Appointment/AP-MAIN"}
            existing = send(staff, "/api/hospital/preview", selected).json()
            assert existing["choices"][0]["labels"] == ["合成医生甲", "合成骨科"]
            first["resource"]["participant"][2]["actor"]["reference"] = url + "/Practitioner/TWO"
            assert send(staff, "/api/hospital/preview", selected).json()["fingerprint"] != existing["fingerprint"]
            mixed = deepcopy(first)
            mixed["resource"]["participant"].append({
                "actor": {"reference": "https://other.invalid/fhir/Patient/TEST-B/_history/3"}, "status": "accepted",
            })
            typed_patient = deepcopy(first)
            typed_patient["resource"]["participant"].append({
                "actor": {"type": "Patient", "identifier": {"value": "different"}}, "status": "accepted",
            })
            conflict = deepcopy(first)
            conflict["resource"]["specialty"] = [{"text": "合成冲突版本"}]
            foreign_base = {**first, "fullUrl": "https://other.invalid/fhir/Appointment/AP-MAIN"}
            complete = bundle(first, alternative)
            for incomplete in (
                bundle(mixed, alternative), bundle(typed_patient, alternative), bundle(foreign_base, alternative),
                bundle(first, alternative, conflict), {**complete, "total": "3"},
                {**complete, "total": 3}, {**complete, "link": ["next"]},
                {**complete, "link": [{"relation": " Next ", "url": "/opaque-next"}]},
            ):
                source = incomplete
                response = send(staff, "/api/hospital/preview", request)
                assert response.status_code == 409 and "choices" not in response.json()
            malformed = deepcopy(first)
            malformed["resource"]["start"] = "9999-12-31T23:59:00-12:00"
            source = bundle(malformed, alternative)
            available = send(staff, "/api/hospital/preview", request)
            assert available.is_success and len(available.json()["choices"]) == 1
            assert send(staff, "/api/hospital/preview", selected).status_code == 409
            source = complete
            paused = True
            with ThreadPoolExecutor() as worker:
                pending = worker.submit(send, staff, "/api/hospital/preview", request)
                try:
                    assert holds.wait(5)
                    store.set_hospital_scope(staff_id, scope, "TEST-A", "")
                finally:
                    release.set()
                denied = pending.result(timeout=5)
                assert denied.status_code == 404 and "choices" not in denied.json()
