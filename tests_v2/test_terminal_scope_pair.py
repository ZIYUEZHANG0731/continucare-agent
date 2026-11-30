from uuid import uuid4

from starlette.testclient import TestClient
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, send

from continucare_v2.discharge import hospital_namespace
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

PAIR = "/api/terminal/scope-team"


def active_grants(store, namespace, subject):
    with store.tx() as db:
        return dict(db.execute(
            "SELECT account_id, grant_id FROM hospital_followup_grants WHERE namespace=? AND subject=?",
            (namespace, subject),
        ).fetchall())


def scope_payload(terminal, doctor, nurse, subject="TEST-A", label="合成随访患者"):
    desk = terminal.get("/api/terminal").json()
    people = {person["id"]: person for person in desk["staff"]}
    return {"doctor": doctor, "nurse": nurse, "subject": subject, "label": label, "confirmed": "1",
            "basis": desk["scope_basis"], "request_id": uuid4().hex,
            "doctor_version": str(people[doctor]["scope_version"]), "nurse_version": str(people[nurse]["scope_version"])}


def test_pair_is_atomic_scope_only_and_exact_receipt_never_reactivates_a_revoked_grant(tmp_path):
    store = PilotStore(tmp_path / "paired.sqlite")
    terminal_id, terminal_code = store.issue_staff("合成终端", "terminal")
    _, another_terminal_code = store.issue_staff("合成另一终端", "terminal")
    doctor_id, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, _ = store.issue_staff("合成护士", "nurse")
    other_id, _ = store.issue_staff("合成另一医生", "doctor")
    obsolete_id, _ = store.issue_staff("将停用护士", "nurse")
    calls = []

    def hospital(*args):
        calls.append(args)
        return 503, {}

    with stub_api(hospital) as origin:
        namespace = hospital_namespace(origin)
        reader = HospitalReader(origin)
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=reader)
        with (TestClient(app, base_url=ORIGIN) as terminal, TestClient(app, base_url=ORIGIN) as other_terminal,
              TestClient(app, base_url=ORIGIN) as doctor):
            for client, code in ((terminal, terminal_code), (other_terminal, another_terminal_code), (doctor, doctor_code)):
                assert send(client, "/api/login", {"code": code}).is_success
            unauthorized = scope_payload(terminal, doctor_id, nurse_id)
            assert send(doctor, PAIR, unauthorized).status_code == 403
            assert send(terminal, PAIR, {**unauthorized, "confirmed": "0"}).status_code == 400
            assert send(terminal, PAIR, {**unauthorized, "nurse": other_id}).status_code == 409
            obsolete = scope_payload(terminal, doctor_id, obsolete_id)
            assert send(other_terminal, "/api/terminal/revoke", {"account": obsolete_id}).is_success
            assert send(terminal, PAIR, obsolete).status_code == 409
            assert not active_grants(store, namespace, "TEST-A")

            before = terminal.get("/api/terminal").headers["etag"]
            stale = scope_payload(terminal, doctor_id, nurse_id)
            for label in ("合成随访患者", ""):
                assert send(other_terminal, "/api/terminal/scope", {
                    "account": nurse_id, "label": label, "subject": "TEST-A",
                }).is_success
            refreshed = terminal.get("/api/terminal", headers={"If-None-Match": before})
            assert refreshed.status_code == 200
            denied = send(terminal, PAIR, stale)
            assert denied.status_code == 409 and denied.json()["code"] == "scope_team_changed"
            assert not active_grants(store, namespace, "TEST-A")

            assert send(other_terminal, "/api/terminal/scope", {
                "account": doctor_id, "label": "合成随访患者", "subject": "TEST-A",
            }).is_success
            retained = active_grants(store, namespace, "TEST-A")[doctor_id]
            inconsistent = scope_payload(terminal, doctor_id, nurse_id, label="不同称呼")
            assert send(terminal, PAIR, inconsistent).status_code == 409
            assert set(active_grants(store, namespace, "TEST-A")) == {doctor_id}
            approved = scope_payload(terminal, doctor_id, nurse_id)
            assert send(other_terminal, "/api/terminal/scope", {
                "account": other_id, "label": "另一病例", "subject": "TEST-B",
            }).is_success
            first = send(terminal, PAIR, approved)
            assert first.is_success and first.json()["current"]
            assert active_grants(store, namespace, "TEST-A")[doctor_id] == retained
            assert send(terminal, PAIR, approved).json() == first.json()
            assert doctor.get("/api/visits").json()["patients"] == [{"subject": "TEST-A", "label": "合成随访患者"}]
            assert send(other_terminal, "/api/terminal/scope", {"account": nurse_id, "label": "", "subject": "TEST-A"}).is_success
            replay = send(terminal, PAIR, approved)
            assert replay.json() == {"recorded_at": first.json()["recorded_at"], "current": False}
            assert set(active_grants(store, namespace, "TEST-A")) == {doctor_id}
            assert send(terminal, PAIR, {**approved, "subject": "TEST-C"}).status_code == 409
            assert not active_grants(store, namespace, "TEST-C")
            assert terminal.get("/api/terminal").json()["visits"] == [] and calls == []

            unsent = scope_payload(terminal, doctor_id, nurse_id)
            exported = tmp_path / "recovered.sqlite"
            store.backup(exported)
            recovered = PilotStore(exported)
            recovered_code = recovered.rotate_coordinator(terminal_id)
            recovered_app = create_pilot_app(recovered.path, origin=ORIGIN, hospital=reader)
            with TestClient(recovered_app, base_url=ORIGIN) as restored:
                assert send(restored, "/api/login", {"code": recovered_code}).is_success
                assert send(restored, PAIR, unsent).status_code == 409
                archived_result = send(restored, PAIR, approved)
                assert archived_result.json() == {"recorded_at": first.json()["recorded_at"], "current": False}
                assert not active_grants(recovered, namespace, "TEST-A")
