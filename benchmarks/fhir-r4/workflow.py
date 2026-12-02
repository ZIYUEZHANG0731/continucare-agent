"""Exercise ContinuCare's signed follow-up workflow against a disposable HAPI FHIR R4 server."""

import argparse
import base64
import json
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from starlette.testclient import TestClient

from continucare_v2.handoff import SHANGHAI, HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.pilot_summary_archive import IDENTIFIER, HospitalSummaryArchive

ORIGIN = "http://127.0.0.1:8799"
NOTE = "合成出院记录：糖化血红蛋白复诊材料已交本人核对。"
FOLLOWUP = "合成随访问卷：患者记录了糖化血红蛋白报告上的检查日期。"


def seed(fhir):
    issued = datetime.now(SHANGHAI).replace(microsecond=0)
    arrival = (issued + timedelta(days=4)).replace(hour=9, minute=40, second=0)
    form = "https://example.invalid/Questionnaire/" + uuid4().hex

    def create(kind, **fields):
        response = fhir.post("/" + kind, json={"resourceType": kind, **fields})
        if response.status_code != 201:
            detail = response.json().get("issue", [{}])[0].get("diagnostics", "")
            raise RuntimeError(
                f"Cannot seed synthetic {kind}: HTTP {response.status_code} {detail}"
            )
        return response.json()

    patient = create("Patient", active=True, name=[{"text": "合成随访人"}])
    subject = {"reference": "Patient/" + patient["id"]}
    # Prime the same search before the appointment exists. The next clinician preview must see the insert.
    before = HospitalReader(str(fhir.base_url).rstrip("/")).read(patient["id"])
    assert not before.get("entry")
    location = create("Location", status="active", name="合成骨科门诊")
    encounter = create(
        "Encounter",
        status="finished",
        subject=subject,
        **{
            "class": {
                "system": "http://terminology.hl7.org/CodeSystem/v3-ActCode",
                "code": "AMB",
            }
        },
    )
    visit = {"reference": "Encounter/" + encounter["id"]}
    appointment = create(
        "Appointment",
        status="booked",
        start=arrival.isoformat(),
        end=(arrival + timedelta(minutes=20)).isoformat(),
        participant=[
            {"actor": subject, "status": "accepted"},
            {
                "actor": {
                    "reference": "Location/" + location["id"],
                    "display": location["name"],
                },
                "status": "accepted",
            },
        ],
    )
    document = create(
        "DocumentReference",
        status="current",
        docStatus="final",
        subject=subject,
        description="合成出院随访摘要",
        type={"coding": [{"system": "http://loinc.org", "code": "18842-5"}]},
        date=issued.isoformat(),
        context={"encounter": [visit]},
        content=[
            {
                "attachment": {
                    "contentType": "text/plain; charset=utf-8",
                    "data": base64.b64encode(NOTE.encode()).decode("ascii"),
                }
            }
        ],
    )
    create(
        "Questionnaire",
        status="active",
        url=form,
        item=[{"linkId": "record", "text": "合成随访记录", "type": "text"}],
    )
    response = create(
        "QuestionnaireResponse",
        status="completed",
        questionnaire=form,
        subject=subject,
        source=subject,
        encounter=visit,
        authored=issued.isoformat(),
        item=[{"linkId": "record", "answer": [{"valueString": FOLLOWUP}]}],
    )
    return patient["id"], form, appointment, document, response, location["name"]


def workflow(base):
    if urlsplit(base).scheme != "http" or urlsplit(base).hostname != "127.0.0.1":
        raise ValueError(
            "Point --base at the disposable local FHIR server on 127.0.0.1."
        )
    with TemporaryDirectory() as tmp, ExitStack() as stack:
        fhir = stack.enter_context(
            httpx.Client(
                base_url=base.rstrip("/") + "/",
                timeout=20,
                trust_env=False,
                headers={
                    "Accept": "application/fhir+json",
                    "Content-Type": "application/fhir+json",
                    "Prefer": "return=representation",
                },
            )
        )
        meta = fhir.get("/metadata")
        meta.raise_for_status()
        capability = meta.json()
        if (
            capability.get("fhirVersion") != "4.0.1"
            or capability.get("software", {}).get("name") != "HAPI FHIR Server"
        ):
            raise ValueError(
                "The local fixture must serve a HAPI FHIR R4 CapabilityStatement."
            )
        subject, form, appointment, chart, response, place = seed(fhir)
        database = Path(tmp) / "synthetic.sqlite"
        bootstrap = PilotStore(database)
        _, access = bootstrap.issue_staff("合成终端", "terminal")
        reader = HospitalReader(base, followup_form=form)
        app = create_pilot_app(
            database,
            origin=ORIGIN,
            hospital=reader,
            enable_his_evidence=True,
            summary_archive=HospitalSummaryArchive(reader),
        )
        terminal = stack.enter_context(TestClient(app, base_url=ORIGIN))

        def post(client, route, body, status=200):
            answer = client.post(route, json=body, headers={"Origin": ORIGIN})
            if answer.status_code != status:
                raise AssertionError(
                    f"{route} expected {status}, got {answer.status_code}: {answer.json().get('error', '')}"
                )
            return answer.json()

        post(terminal, "/api/login", {"code": access})

        def provision(role):
            account = post(
                terminal,
                "/api/terminal/staff",
                {"role": role, "name": "合成" + role},
                201,
            )
            post(
                terminal,
                "/api/terminal/scope",
                {"account": account["id"], "subject": subject, "label": "合成随访人"},
            )
            client = TestClient(app, base_url=ORIGIN)
            stack.callback(client.close)
            post(client, "/api/login", {"code": account["access_code"]})
            return account["id"], client

        doctor_id, doctor = provision("doctor")
        nurse_id, nurse = provision("nurse")
        preview = post(doctor, "/api/hospital/preview", {"subject": subject})
        assert preview["fingerprint"] and place in json.dumps(
            preview, ensure_ascii=False
        ), preview
        signed = post(
            doctor,
            "/api/hospital/publish",
            {
                "subject": subject,
                "fingerprint": preview["fingerprint"],
                "kind": "check-appointment",
                "contact": "合成随访台",
                "instruction": "请核对合成预约。",
                "request_id": uuid4().hex,
                "nurse": nurse_id,
            },
            201,
        )
        path = "/api/visits/" + signed["id"]
        invite = post(
            nurse, path + "/deliver", {"revision": "1", "request_id": uuid4().hex}
        )
        patient = TestClient(app, base_url=ORIGIN)
        stack.callback(patient.close)
        post(patient, "/api/invite", {"code": invite["access_code"]})
        confirmed = post(
            patient,
            path + "/ask-plan",
            {"revision": "1", "question": "我这次复诊在什么地方、几点报到？"},
        )
        assert "09:40" in confirmed["answer"] and place in confirmed["answer"], (
            confirmed
        )
        report = post(
            patient,
            path + "/checkins",
            {
                "revision": "1",
                "trend": "same",
                "body": "合成近况：想核对糖化血红蛋白的原始出处。",
                "request_id": uuid4().hex,
            },
            201,
        )
        assignment = nurse.get(path + "/checkins").json()["reply_draft_scope"]
        post(
            nurse,
            path + "/checkins/refer",
            {"checkin": report["id"], "assignment": assignment},
        )
        fields = {
            "revision": "1",
            "kind": "report",
            "item": report["id"],
            "basis": "",
            "question": "",
        }
        post(patient, path + "/evidence", fields, 403)
        evidence = post(doctor, path + "/evidence", fields)
        lanes = {row["kind"]: row for row in evidence["sources"]}
        expected = (("record", chart, NOTE), ("followup", response, FOLLOWUP))
        for kind, resource, quote in expected:
            actual = lanes[kind]["citations"]
            ref = resource["resourceType"] + "/" + resource["id"]
            assert any(
                c["text"] == quote
                and ref + "." in c["reference"]
                and c["reference"].endswith("@" + resource["meta"]["versionId"])
                for c in actual
            ), (kind, lanes[kind])
        revised = NOTE + "合成补记已核对。"
        chart["content"][0]["attachment"]["data"] = base64.b64encode(
            revised.encode()
        ).decode("ascii")
        updated = fhir.put(
            "DocumentReference/" + chart["id"],
            json=chart,
            headers={"If-Match": 'W/"' + chart["meta"]["versionId"] + '"'},
        )
        updated.raise_for_status()
        new_version = updated.json()["meta"]["versionId"]
        assert new_version != chart["meta"]["versionId"]
        fresh = post(doctor, path + "/evidence", fields)
        new_citations = next(
            lane["citations"] for lane in fresh["sources"] if lane["kind"] == "record"
        )
        assert any(
            c["text"] == revised and c["reference"].endswith("@" + new_version)
            for c in new_citations
        )
        assert all(c["text"] != NOTE for c in new_citations)

        day = datetime.now(SHANGHAI).date().isoformat()
        route = path + "/summary"
        period = {"start": day, "end": day}
        proposal = doctor.get(route, params=period).json()
        summary = post(
            doctor,
            route,
            {
                **period,
                "revision": "1",
                "request_id": uuid4().hex,
                "basis": proposal["basis"],
                "note": "合成归档演练",
            },
            201,
        )
        archive_route = route + "/" + summary["id"] + "/archive"
        post(nurse, archive_route, {"confirmed": "1"}, 403)
        archived = post(doctor, archive_route, {"confirmed": "1"})
        assert archived["state"] == "confirmed", archived
        assert post(doctor, archive_route, {"confirmed": "1"}) == archived
        result = fhir.get(
            "DocumentReference",
            params={
                "identifier": IDENTIFIER + "|" + summary["id"],
                "_total": "accurate",
            },
        )
        result.raise_for_status()
        assert result.json()["total"] == 1 and len(result.json()["entry"]) == 1
        stored = result.json()["entry"][0]["resource"]
        assert stored["subject"]["reference"] == "Patient/" + subject and any(
            item["reference"] == "Appointment/" + appointment["id"]
            for item in stored["context"]["related"]
        )
        post(
            terminal,
            "/api/terminal/scope",
            {"account": doctor_id, "subject": subject, "label": ""},
        )
        post(doctor, path + "/evidence", fields, 404)
        return {
            "server": capability["software"]["version"],
            "fhir": capability["fhirVersion"],
            "appointment_version": appointment["meta"]["versionId"],
            "signed_plan": True,
            "patient_verified_time_and_place": True,
            "document_citation": True,
            "questionnaire_citation": True,
            "updated_document_version": new_version,
            "conditional_archive_count": result.json()["total"],
            "patient_evidence_status": 403,
            "withdrawn_doctor_status": 404,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:18793/fhir")
    print(json.dumps(workflow(parser.parse_args().base), ensure_ascii=False, indent=2))
