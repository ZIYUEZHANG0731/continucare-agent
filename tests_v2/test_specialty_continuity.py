from contextlib import ExitStack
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


@pytest.mark.parametrize("mode", ["paper", "hospital", "replacement"])
def test_chart_link_requires_matching_current_specialties_and_scopes_memory(cadence, mode):
    _, move, scheduler = cadence
    store = scheduler.store
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    physician, nursing = store.login(doctor_key), store.login(nurse_key)
    hospital = mode != "paper"
    lookups = []

    def identity(_method, path, *_args):
        lookups.append(path)
        new = path.endswith("/TEST-B")
        return 200, {"resourceType": "Patient", "id": "TEST-B" if new else "TEST-A",
                     "active": new, "meta": {"versionId": "1"},
                     "link": [{"type": "replaces" if new else "replaced-by",
                               "other": {"reference": "Patient/TEST-A" if new else "Patient/TEST-B"}}]}

    with ExitStack() as clients:
        reader = HospitalReader(clients.enter_context(stub_api(identity))) if mode == "replacement" else None
        namespace = hospital_namespace(reader.base) if reader else "hospital-a"
        latest = "TEST-B" if reader else "TEST-A"
        if hospital:
            for person in (doctor_id, nurse_id):
                for subject in {"TEST-A", latest}:
                    store.set_hospital_scope(person, namespace, subject, "合成患者")
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=reader)
        doctor = clients.enter_context(TestClient(app, base_url=ORIGIN))
        send(doctor, "/api/login", {"code": doctor_key}).raise_for_status()

        def appointment(day, chart=None, *, subject=latest):
            date = move(day, 8).date().isoformat()
            plan = {"kind": "check-appointment", "label": "合成患者", "instruction": "合成安排",
                    "appointment": date, "provenance": "合成", "contact": "合成科室"}
            reference = uuid4().hex
            bound = {"namespace": namespace, "subject": subject, "reference": reference,
                     "fingerprint": reference, "slot": {"day": date, "time": "09:00", "place": "合成"}} if hospital else None
            if chart:
                visit, path, _ = chart
                store.replace(physician, visit, doctor.get(path).json()["revision"], False, plan, bound)
                return chart
            visit = store.publish(physician, plan, uuid4().hex, bound, nurse=nurse_id)["id"]
            patient = clients.enter_context(TestClient(app, base_url=ORIGIN))
            code = store.release_invitation(nursing, visit, 1, uuid4().hex)
            send(patient, "/api/invite", {"code": code}).raise_for_status()
            return visit, f"/api/visits/{visit}/previsit", patient

        def scope(path):
            return doctor.get(path.removesuffix("/previsit")).json()["reply_draft_scope"]

        def start(chart, specialty):
            _, path, _ = chart
            return command(doctor, path, "start", doctor.get(path).json(), assignment=scope(path),
                           data={"confirmed": "1", "specialty": specialty})

        def sign(chart, label):
            _, path, patient = chart
            command(patient, path, "submit", patient.get(path).json(),
                    data={"reason": "合成原话", "changes": "合成", "daily": "合成", "remember": "1"}).raise_for_status()
            command(doctor, path, "sign", doctor.get(path).json(), assignment=scope(path),
                    data={"confirmed": "1", "source": "none", "note": label, "carry": label}).raise_for_status()

        def proof(chart):
            _, path, patient = chart
            current = patient.get(path).json()
            data = {"request_id": uuid4().hex, "round": current["round"], "version": str(current["version"]),
                    "revision": str(current["revision"])}
            result = send(patient, path + "/handoff-code", data)
            result.raise_for_status()
            assert send(patient, path + "/handoff-code", data).json() == result.json()
            return result.json()["code"]

        def link(source, target, evidence):
            prior, path = source[0], target[1]
            return send(doctor, path + "/link", {"prior": prior, "revision": "1", "assignment": scope(path),
                        "confirmed": "1", "request_id": uuid4().hex, "round": doctor.get(path).json()["round"], **evidence})

        first = appointment(0, subject="TEST-A")
        start(first, "endocrinology").raise_for_status()
        sign(first, "内分泌记录")
        appointment(1, first, subject="TEST-A")
        old = first[2].get(first[1]).json()
        stale = proof(first) if not hospital else ""
        start(first, "cardiology").raise_for_status()
        assert first[2].get(first[1]).json()["previous"] is None
        if not hospital:
            assert send(first[2], first[1] + "/handoff-code", {"request_id": uuid4().hex}).status_code == 409
        sign(first, "心内记录")
        if not hospital:
            old_issue = {"round": old["round"], "version": str(old["version"]), "request_id": uuid4().hex,
                         "revision": str(old["revision"])}
            assert send(first[2], first[1] + "/handoff-code", old_issue).status_code == 409
            assert send(first[2], first[1] + "/handoff-code", {"request_id": uuid4().hex}).status_code == 409

        other = appointment(2)
        start(other, "endocrinology").raise_for_status()
        current = appointment(3)
        if hospital:
            for chart in (other, current):
                path = chart[1] + "/continuity"
                requested = {"round": doctor.get(chart[1]).json()["round"]}
                assert doctor.get(path, params=requested).json()["candidates"] == []
                assert doctor.get(path, params={**requested, "prior": first[0]}).json()["candidates"] == []
            assert not lookups
            start(current, "cardiology").raise_for_status()
            params = {"prior": first[0]} if reader else {}
            assert doctor.get(current[1] + "/continuity", params={**params, "round": ""}).status_code == 409
            params["round"] = doctor.get(current[1]).json()["round"]
            candidates = doctor.get(current[1] + "/continuity", params=params).json()["candidates"]
            assert [item["visit"] for item in candidates] == [first[0]]
            if reader:
                assert lookups == ["/Patient/TEST-A", "/Patient/TEST-B"]
                lookups.clear()
            evidence = {"basis": candidates[0]["basis"]}
        else:
            evidence = {"proof": proof(first)}
            assert link(first, current, evidence).status_code == 409
            start(current, "cardiology").raise_for_status()
            assert link(first, current, {"proof": stale}).status_code == 409
        assert link(first, other, evidence).status_code == 409
        assert not lookups
        assert other[2].get(other[1]).json()["history"] == []
        assert link(first, current, {**evidence, "round": ""}).status_code == 409
        receipt = link(first, current, evidence)
        receipt.raise_for_status()
        _, path, patient = current
        for client in (doctor, patient):
            state = client.get(path).json()
            assert [(row["specialty"], row["note"]) for row in state["history"]] == [("cardiology", "心内记录")]
            assert state["previous"]["text"] == "心内记录"
            assert state["previous"]["specialty"] == "cardiology"
            assert "内分泌记录" not in str(state) and "合成原话" not in str(state)

        sign(current, "本轮签署")
        if not hospital:
            descendant = appointment(4)
            start(descendant, "cardiology").raise_for_status()
            link(current, descendant, {"proof": proof(current)}).raise_for_status()
            history = descendant[2].get(descendant[1]).json()["history"]
            assert [row["note"] for row in history] == ["本轮签署", "心内记录"]

        appointment(5, current)
        assert start(current, "nephrology").status_code == 409
        send(doctor, path + "/unlink", {"request_id": uuid4().hex, "revision": "2", "assignment": scope(path),
             "link": receipt.json()["link"], "confirmed": "1", "round": doctor.get(path).json()["round"]}).raise_for_status()
        start(current, "nephrology").raise_for_status()
        state = patient.get(path).json()
        assert state["history"] == [] and state["previous"] is None
