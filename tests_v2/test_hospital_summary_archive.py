from base64 import b64decode
from copy import deepcopy
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import live_url
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle
from test_pilot import ORIGIN, sign_in, write

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.pilot_summary_archive import IDENTIFIER, HospitalSummaryArchive

METADATA = {
    "resourceType": "CapabilityStatement", "fhirVersion": "4.0.1",
    "rest": [{"mode": "server", "resource": [{
        "type": "DocumentReference", "conditionalCreate": True,
        "interaction": [{"code": "create"}, {"code": "search-type"}],
    }]}],
}


@pytest.mark.parametrize("fault", [
    "lost-response", "lost-response-revised", "wrong-patient", "wrong-appointment", "unsupported", "duplicates", "bad-body",
])
def test_hospital_archive_requires_exact_receipt_and_only_one_external_write(tmp_path, monkeypatch, fault):
    store = PilotStore(tmp_path / "archive.sqlite")
    appointment = (local_day() + timedelta(days=4)).isoformat()
    day = local_day().isoformat()
    doctor, doctor_key = store.issue_staff("合成签署医生", "doctor")
    nurse, nurse_key = store.issue_staff("合成接收护士", "nurse")
    calls = []
    archive = None
    upstream_result = None
    lost = fault.startswith("lost-response")

    def source(method, path, payload, headers):
        nonlocal upstream_result
        address = urlsplit(path)
        calls.append((method, address.path))
        if address.path == "/Appointment":
            assert method == "GET"
            assert headers.get("Cache-Control") == "no-cache"
            return 200, hospital_bundle(appointment)
        if address.path == "/metadata":
            assert method == "GET"
            capabilities = deepcopy(METADATA)
            if fault == "unsupported":
                capabilities["rest"][0]["resource"][0]["conditionalCreate"] = False
            return 200, capabilities
        assert address.path == "/DocumentReference"
        if method == "GET":
            assert headers.get("Cache-Control") == "no-cache"
            assert parse_qs(address.query)["identifier"] == [f"{IDENTIFIER}|{archive}"]
            matches = [{"resource": upstream_result}] if upstream_result else []
            if matches and fault == "duplicates":
                matches *= 2
            return 200, {"resourceType": "Bundle", "type": "searchset", "total": len(matches), "entry": matches}
        assert method == "POST" and headers["Authorization"] == "Bearer synthetic-write-token"
        assert parse_qs(headers["If-None-Exist"]) == {"identifier": [f"{IDENTIFIER}|{archive}"]}
        assert payload["subject"]["reference"] == "Patient/TEST-A"
        contents = b64decode(payload["content"][0]["attachment"]["data"]).decode("utf-8")
        assert "合成签署医生" in contents and "合成署名补充" in contents
        assert "<script" not in contents and "data-preview-actor" not in contents
        upstream_result = {**payload, "id": "Archive-001"}
        if fault == "wrong-patient":
            upstream_result["subject"] = {"reference": "Patient/TEST-B"}
        elif fault == "wrong-appointment":
            upstream_result["context"] = {"related": [{"reference": "Appointment/other-visit"}]}
        elif fault == "bad-body":
            upstream_result["content"][0]["attachment"]["data"] = "bm90IHRoZSBzaWduZWQgZG9jdW1lbnQ="
        return (503, {}) if lost else (201, {})

    with stub_api(source) as upstream:
        reader = HospitalReader(upstream)
        namespace = hospital_namespace(upstream)
        for staff in (doctor, nurse):
            store.set_hospital_scope(staff, namespace, "TEST-A", "合成归档患者")
        binding = read_visit(reader, "TEST-A")
        plan = {
            "kind": "check-appointment", "label": "合成归档患者", "instruction": "合成随访安排。",
            "provenance": "合成院内预约核对", "contact": "门诊科室", "appointment": appointment,
        }
        doctor_session = store.login(doctor_key)
        visit = store.publish(doctor_session, plan, uuid4().hex, binding, nurse=nurse)["id"]
        app = create_pilot_app(
            store.path, origin=ORIGIN, hospital=reader,
            summary_archive=HospitalSummaryArchive(reader, "synthetic-write-token"),
        )
        disabled = create_pilot_app(store.path, origin=ORIGIN, hospital=reader)
        route = f"/api/visits/{visit}/summary"
        params = {"start": day, "end": day}
        before = len(calls)
        with (
            TestClient(app, base_url=ORIGIN) as clinician,
            TestClient(app, base_url=ORIGIN) as nurse_client,
            TestClient(disabled, base_url=ORIGIN) as no_archive,
        ):
            sign_in(clinician, doctor_key)
            sign_in(nurse_client, nurse_key)
            sign_in(no_archive, doctor_key)
            preview = clinician.get(route, params=params).json()
            assert preview["can_archive"] is True
            assert "can_archive" not in nurse_client.get(route, params=params).json()
            assert "can_archive" not in no_archive.get(route, params=params).json()
            signed = write(clinician, route, {
                **params, "revision": "1", "request_id": uuid4().hex,
                "basis": preview["basis"], "note": "合成署名补充",
            })
            assert signed.status_code == 201
            archive = signed.json()["id"]
            endpoint = f"{route}/{archive}/archive"
            assert clinician.get(endpoint).json()["state"] == "unsent"
            assert no_archive.get(endpoint).status_code == 404
            assert write(nurse_client, endpoint, {"confirmed": "1"}).status_code == 403
            assert write(clinician, endpoint, {"confirmed": "0"}).status_code == 400
            assert len(calls) == before

            receipt = write(clinician, endpoint, {"confirmed": "1"})
            if fault == "unsupported":
                assert receipt.status_code == 409
                assert ("POST", "/DocumentReference") not in calls
                return

            assert receipt.status_code == 200
            expected = "pending" if lost else "conflict"
            assert receipt.json()["state"] == expected and receipt.json()["document"] is None
            if fault == "lost-response-revised":
                updated = {field: value for field, value in plan.items() if field != "label"}
                store.replace(doctor_session, visit, 1, False, {**updated, "instruction": "合成第二版安排。"}, binding)
                assert write(clinician, endpoint, {"confirmed": "1"}).status_code == 409
            count = len(calls)
            # Reopening the signed-summary list and even a future template change don't alter the outbound bytes.
            assert clinician.get(route, params=params).json()["signed"][0]["archive"]["state"] == expected
            assert len(calls) == count
            monkeypatch.setattr("continucare_v2.pilot_summary_archive.printable", lambda *_: "new template")
            checked = clinician.get(endpoint).json()
            if lost:
                assert checked["state"] == "confirmed" and checked["document"] == "DocumentReference/Archive-001"
                restarted = create_pilot_app(
                    store.path, origin=ORIGIN, hospital=reader,
                    summary_archive=HospitalSummaryArchive(reader, "synthetic-write-token"),
                )
                with TestClient(restarted, base_url=ORIGIN) as after_restart:
                    sign_in(after_restart, doctor_key)
                    if fault == "lost-response-revised":
                        assert after_restart.get(endpoint).json() == checked
                        assert write(after_restart, endpoint, {"confirmed": "1"}).status_code == 409
                    else:
                        assert write(after_restart, endpoint, {"confirmed": "1"}).json() == checked
            else:
                assert checked["state"] == "conflict" and checked["document"] is None
            assert set(checked) == {"state", "document", "checked_at"}
            assert calls[count:] == [("GET", "/DocumentReference")]
            assert calls.count(("POST", "/DocumentReference")) == 1
            # The same signed summary ID cannot be looked up under another episode.
            assert clinician.get(endpoint.replace(visit, uuid4().hex)).status_code == 404


def test_doctor_can_reopen_pending_archive_and_check_it_without_resending(tmp_path, browser):
    store = PilotStore(tmp_path / "first-use-archive.sqlite")
    now = local_day()
    appointment = (now + timedelta(days=3)).isoformat()
    doctor, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse, _ = store.issue_staff("合成护士", "nurse")
    record = None
    delivered = []

    def upstream(method, path, body, _headers):
        nonlocal record
        resource = urlsplit(path).path
        if resource == "/Appointment":
            return 200, hospital_bundle(appointment)
        if resource == "/metadata":
            return 200, METADATA
        assert resource == "/DocumentReference"
        if method == "POST":
            record = {**body, "id": "HospitalArchive-001"}
            delivered.append(record)
            return 503, {}
        return 200, {"resourceType": "Bundle", "type": "searchset", "entry": [{"resource": record}] if record else []}

    with stub_api(upstream) as base:
        for staff in (doctor, nurse):
            store.set_hospital_scope(staff, hospital_namespace(base), "TEST-A", "合成归档患者")
        binding = read_visit(HospitalReader(base), "TEST-A")
        visit = store.publish(store.login(doctor_code), {
            "kind": "check-appointment", "label": "合成归档患者", "instruction": "合成随访安排。",
            "provenance": "合成院内预约核对", "contact": "门诊科室", "appointment": appointment,
        }, uuid4().hex, binding, nurse=nurse)["id"]
        with (
            live_url(store.path, "--pilot", "--his-base-url", base, "--pilot-summary-archive") as address,
            browser.new_context(viewport={"width": 320, "height": 760}, has_touch=True) as phone,
        ):
            page = phone.new_page()
            page.goto(address + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(doctor_code)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            panel = page.locator(".staff-handoff-summary")

            def organize():
                page.get_by_text("院外随访小结", exact=True).click()
                panel.get_by_label("起始日期（上海时间）").fill(now.isoformat())
                panel.get_by_label("截止日期（含当天）").fill(now.isoformat())
                panel.get_by_role("button", name="整理小结", exact=True).click()
                expect(panel.get_by_role("status")).to_contain_text("小结已整理")

            organize()
            panel.get_by_role("button", name="签署小结", exact=True).click()
            expect(panel.get_by_role("status")).to_contain_text("已签署")
            assert not delivered
            panel.get_by_role("button", name="确认送交院内归档", exact=True).click()
            expect(panel.get_by_role("status")).to_contain_text("院内接收结果待确认")
            assert len(delivered) == 1
            page.reload()
            organize()
            expect(panel.get_by_text("院内接收结果待确认", exact=False)).to_have_count(1)
            panel.get_by_role("button", name="核对院内接收回执", exact=True).click()
            expect(panel.get_by_role("status")).to_contain_text("已确认院内接收")
            expect(panel.get_by_text("DocumentReference/HospitalArchive-001", exact=False)).to_be_visible()
            assert len(delivered) == 1
