from contextlib import ExitStack
from datetime import timedelta
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_handoff_review import stub_api
from test_ortho_previsit import command
from test_patient_discharge import ORIGIN, send

from continucare_v2.discharge import hospital_namespace
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app


@pytest.mark.parametrize("scenario", ["hospital", "wrong-patient", "wrong-issuer", "no-consent",
                                     "paper", "paper-without-proof", "revoked", "lost-receipt",
                                     "replacement", "paper-to-hospital", "true-new-visit", "stale-preview"])
def test_chart_continuity_benchmark(cadence, scenario, request):
    _, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    physician, nursing = store.login(doctor_key), store.login(nurse_key)
    paper = scenario.startswith("paper")
    issuer, subject = "hospital-a", "TEST-A"
    offline, version, official_link = False, "1", True
    link_modifier, reference_type = {}, "Patient"
    on_lookup = None
    reader = None

    def upstream(_method, path, *_args):
        nonlocal on_lookup
        if on_lookup:
            finish_change, on_lookup = on_lookup, None
            finish_change()
        if offline:
            return 503, {}
        new = path.endswith("/TEST-B")
        return 200, {"resourceType": "Patient", "active": new, "id": "TEST-B" if new else "TEST-A",
                     "meta": {"versionId": version},
                     "link": [{**link_modifier, "type": "replaces" if new else "replaced-by",
                               "other": {"type": reference_type, "reference": ("Patient/TEST-A" if new else "Patient/TEST-B")
                                         if official_link else "Patient/OTHER"}}]}

    if scenario == "replacement":
        source_api = stub_api(upstream)
        address = source_api.__enter__()
        request.addfinalizer(lambda: source_api.__exit__(None, None, None))
        reader = HospitalReader(address)
        issuer = hospital_namespace(address)
    next_issuer = "hospital-b" if scenario == "wrong-issuer" else issuer
    next_subject = "TEST-B" if scenario in {"wrong-patient", "replacement"} else subject
    if not paper or scenario == "paper-to-hospital":
        for namespace, patient in {(issuer, subject), (next_issuer, next_subject)}:
            for person in (doctor_id, nurse_id):
                store.set_hospital_scope(person, namespace, patient, "相同合成患者名")
    plan = {"kind": "check-appointment", "label": "相同合成患者名", "instruction": "合成复诊。",
            "provenance": "合成来源", "contact": "010-55550123", "appointment": day.isoformat()}

    def authority(fields, source, who, ref):
        return {
            "namespace": source, "subject": who, "reference": ref, "fingerprint": ref,
            "slot": {"day": fields["appointment"], "time": "09:00", "place": "合成"},
        }

    def publish(fields, bound):
        return "/api/visits/" + store.publish(physician, fields, uuid4().hex, bound, nurse=nurse_id)["id"]

    old = publish(plan, None if paper else authority(plan, issuer, subject, "old-appointment"))
    app = create_pilot_app(store.path, origin=ORIGIN, hospital=reader)
    with ExitStack() as clients:
        doctor, nurse, old_patient, patient = [
            clients.enter_context(TestClient(app, base_url=ORIGIN)) for _ in range(4)
        ]
        assert send(doctor, "/api/login", {"code": doctor_key}).is_success
        assert send(nurse, "/api/login", {"code": nurse_key}).is_success

        def invite(path, client):
            code = store.release_invitation(nursing, path.rsplit("/", 1)[1], 1, uuid4().hex)
            assert send(client, "/api/invite", {"code": code}).is_success

        historic = old + "/previsit"
        old_assignment = doctor.get(old).json()["reply_draft_scope"]
        assert command(doctor, historic, "start", doctor.get(historic).json(), assignment=old_assignment,
                       data={"confirmed": "1"}).is_success
        invite(old, old_patient)
        remember = scenario != "no-consent"
        intake = {"reason": "旧患者自述", "changes": "旧变化", "daily": "旧日常", "remember": "1" if remember else ""}
        assert command(old_patient, historic, "submit", old_patient.get(historic).json(), data=intake).is_success
        next_plan = {**plan, "appointment": (day + timedelta(days=1)).isoformat()}
        later = None if paper and scenario != "paper-to-hospital" else authority(
            next_plan, next_issuer, next_subject, "new-appointment",
        )
        if scenario == "true-new-visit":
            store.replace(physician, old.rsplit("/", 1)[1], 1, False, next_plan, later)
            awaiting = doctor.get(historic).json()
            assert awaiting["can_restart"] and awaiting["appointment_changed"]
            assert command(doctor, historic, "start", awaiting, assignment=old_assignment,
                           data={"confirmed": "1"}).status_code == 409
            key = uuid4().hex
            data = {"confirmed": "1", "new_appointment": "1"}
            saved = command(doctor, historic, "start", awaiting, assignment=old_assignment, data=data, key=key)
            assert saved.is_success, saved.text
            assert command(doctor, historic, "start", awaiting, assignment=old_assignment, data=data, key=key).json() == saved.json()
            view = old_patient.get(historic).json()
            assert view["intake"] == {} and view["previous"] is None
            assert view["superseded"][0]["intake"]["reason"] == intake["reason"]
            return
        assert command(doctor, historic, "sign", doctor.get(historic).json(), assignment=old_assignment,
                       data={"confirmed": "1", "source": "none", "note": "旧署名记录",
                             "carry": "旧确认事项" if remember else ""}).is_success
        move(1, 8)
        new = publish(next_plan, later)
        new_route = new + "/previsit"
        assignment = doctor.get(new).json()["reply_draft_scope"]
        invite(new, patient)
        assert patient.get(new_route).json()["previous"] is None
        chart = old.rsplit("/", 1)[1]
        body = {"prior": chart, "revision": "1", "assignment": assignment, "confirmed": "1",
                "request_id": uuid4().hex, "proof": ""}
        if scenario in {"paper", "paper-to-hospital"}:
            proof = send(old_patient, historic + "/handoff-code", {"request_id": uuid4().hex})
            assert proof.is_success, proof.text
            body["proof"] = proof.json()["code"]
        if scenario in {"wrong-patient", "wrong-issuer", "paper-without-proof"}:
            response = send(doctor, new_route + "/link", body)
            assert response.status_code in {403, 409}, response.text
            assert patient.get(new_route).json()["history"] == []
            return
        candidates_path = new_route + "/continuity"
        if scenario == "replacement":
            assert doctor.get(candidates_path).json()["candidates"] == []
            candidates_path += "?prior=" + chart
            offline = True
            assert doctor.get(candidates_path).status_code == 409
            offline = False
            official_link = False
            assert doctor.get(candidates_path).status_code == 409
            official_link = True
            link_modifier = {"modifierExtension": [{"url": "urn:example:provisional-link", "valueBoolean": True}]}
            assert doctor.get(candidates_path).status_code == 409
            link_modifier = {}
            reference_type = "RelatedPerson"
            assert doctor.get(candidates_path).status_code == 409
            reference_type = "Patient"
        listed = doctor.get(candidates_path)
        assert listed.is_success, listed.text
        assert len(listed.json()["candidates"]) == (0 if paper else 1)
        if not paper:
            body["basis"] = listed.json()["candidates"][0]["basis"]
        if scenario == "replacement":
            version = "2"
            assert send(doctor, new_route + "/link", body).status_code == 409
            body["basis"] = doctor.get(candidates_path).json()["candidates"][0]["basis"]
        if scenario == "stale-preview":
            future = {**plan, "appointment": (day + timedelta(days=2)).isoformat()}
            store.replace(physician, new.rsplit("/", 1)[1], 1, False, future,
                          authority(future, next_issuer, next_subject, "changed-appointment"))
            assert send(doctor, new_route + "/link", body).status_code == 409
            state = patient.get(new_route).json()
            assert state["revision"] == 2 and state["history"] == []
            return
        response = send(doctor, new_route + "/link", body)
        assert response.is_success, response.text
        if scenario == "lost-receipt":
            assert send(doctor, new_route + "/link", body).json() == response.json()
            assert send(doctor, new_route + "/link", {**body, "confirmed": ""}).status_code == 409
        assert command(doctor, new_route, "start", doctor.get(new_route).json(), assignment=assignment,
                       data={"confirmed": "1"}).is_success
        view = patient.get(new_route).json()
        assert view["intake"] == {} and "旧患者自述" not in str(view)
        assert [item["note"] for item in view["history"]] == ["旧署名记录"]
        assert (view["previous"] or {}).get("text") == ("旧确认事项" if remember else None)
        if scenario == "replacement":
            offline = True
            assert send(doctor, new_route + "/link", body).json() == response.json()
            assert not patient.get(new_route).json()["history"]
            offline = False
            assert patient.get(new_route).json()["previous"]["text"] == "旧确认事项"

            def finish_unlink():
                receipt = send(doctor, new_route + "/unlink", {
                    "request_id": uuid4().hex, "revision": "1", "assignment": assignment,
                    "link": response.json()["link"], "confirmed": "1",
                })
                assert receipt.is_success, receipt.text

            # The team completes its unlink while the hospital is answering the in-flight identity check.
            on_lookup = finish_unlink
            refreshed = patient.get(new_route)
            assert refreshed.is_success, refreshed.text
            assert refreshed.json()["previous"] is None
            assert refreshed.json()["history"] == []

        if scenario == "revoked":
            receipt = send(doctor, new_route + "/unlink", {"request_id": uuid4().hex, "revision": "1",
                           "assignment": assignment, "link": response.json()["link"], "confirmed": "1"})
            assert receipt.is_success, receipt.text
            assert not patient.get(new_route).json()["history"]
            assert patient.get(new_route).json()["previous"] is None


def test_replacing_an_intermediate_paper_link_never_widens_the_confirmed_descendant_history(cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成骨科医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成骨科护士", "nurse")
    physician, nursing = store.login(doctor_key), store.login(nurse_key)
    app = create_pilot_app(store.path, origin=ORIGIN)

    with ExitStack() as clients:
        doctor = clients.enter_context(TestClient(app, base_url=ORIGIN))
        assert send(doctor, "/api/login", {"code": doctor_key}).is_success

        def case(label, offset):
            day = move(offset, 8).date().isoformat()
            fields = {"kind": "check-appointment", "label": label, "instruction": "合成", "provenance": "合成纸面",
                      "contact": "010-55550123", "appointment": day}
            visit = store.publish(physician, fields, uuid4().hex, nurse=nurse_id)["id"]
            patient = clients.enter_context(TestClient(app, base_url=ORIGIN))
            code = store.release_invitation(nursing, visit, 1, uuid4().hex)
            assert send(patient, "/api/invite", {"code": code}).is_success
            path = "/api/visits/" + visit
            return visit, path + "/previsit", patient, doctor.get(path).json()["reply_draft_scope"]

        def sign(chart, label):
            _, path, patient, scope = chart
            assert command(doctor, path, "start", doctor.get(path).json(), assignment=scope,
                           data={"confirmed": "1"}).is_success
            assert command(patient, path, "submit", patient.get(path).json(),
                           data={"reason": "合成", "changes": "合成", "daily": "合成", "remember": "1"}).is_success
            assert command(doctor, path, "sign", doctor.get(path).json(), assignment=scope,
                           data={"confirmed": "1", "source": "none", "note": label, "carry": label}).is_success

        def link(old, new):
            prior, previous_path, patient, _ = old
            _, new_path, _, scope = new
            proof = send(patient, previous_path + "/handoff-code", {"request_id": uuid4().hex}).json()["code"]
            body = {"prior": prior, "revision": "1", "assignment": scope, "confirmed": "1",
                    "request_id": uuid4().hex, "proof": proof}
            saved = send(doctor, new_path + "/link", body)
            assert saved.is_success, saved.text
            return saved.json()["link"]

        original, alternate = case("原资料", 0), None
        sign(original, "原资料签署")
        alternate = case("替代资料", 1)
        sign(alternate, "替代资料签署")
        middle = case("中间档案", 2)
        first_link = link(original, middle)
        sign(middle, "中间档案签署")
        descendant = case("下游档案", 3)
        link(middle, descendant)
        _, descendant_path, descendant_patient, _ = descendant

        def notes(client, path):
            return [record["note"] for record in client.get(path).json()["history"]]

        assert notes(descendant_patient, descendant_path) == ["中间档案签署", "原资料签署"]
        _, middle_path, _, scope = middle
        removed = send(doctor, middle_path + "/unlink", {"request_id": uuid4().hex, "revision": "1",
                       "assignment": scope, "link": first_link, "confirmed": "1"})
        assert removed.is_success
        link(alternate, middle)
        assert notes(doctor, middle_path) == ["替代资料签署"]
        assert notes(descendant_patient, descendant_path) == notes(doctor, descendant_path) == ["中间档案签署"]
