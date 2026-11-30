from collections import Counter
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_clinical_rag import FOLLOWUP_QUOTE, bundle, followup
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle
from test_pilot_evidence import LOCAL_QUOTE
from test_pilot_evidence_planning import Choice

from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot_evidence_planning import EvidencePlanning
from continucare_v2.pilot_store import PilotStore, local_day


@pytest.mark.parametrize("planning", [False, True], ids=["fixed", "bounded"])
def test_doctor_reads_recovered_source_in_the_same_editor_after_partial_hospital_outage(browser, tmp_path, planning):
    store = PilotStore(tmp_path / "plan-and-execute.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成查证医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成责任护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=5)).isoformat()
    reads = Counter()

    def clinic(_method, path, _payload, _headers):
        source = path.split("?", 1)[0]
        if source.endswith("/Appointment"):
            return 200, hospital_bundle(day)
        kind = "record" if source.endswith("/DocumentReference") else "followup"
        reads[kind] += 1
        if kind == "followup" and reads[kind] > 1:
            return 200, bundle(followup(subject="TEST-A", encounter="separate-visit"))
        return 503, {}

    first = Choice({"retry": "record"})
    review = Choice({"retry": "followup"})
    workflow = EvidencePlanning(planner=first, reviewer=review) if planning else None
    with stub_api(clinic) as his:
        reader = HospitalReader(his)
        authority = read_visit(reader, "TEST-A")
        for member in (doctor_id, nurse_id):
            store.set_hospital_scope(member, authority["namespace"], "TEST-A", "合成查证患者")
        visit = store.publish(doctor, {"kind": "check-appointment", "label": "合成查证患者",
            "instruction": "请带上合成检查记录。", "provenance": "合成院内计划",
            "contact": "010-55550123", "appointment": day}, uuid4().hex, authority, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        item = store.record_checkin(patient, visit, 1, "same", LOCAL_QUOTE, uuid4().hex)
        store.refer_checkin(nurse, visit, item)
        with (
            voice_browser_server(store.path, None, hospital=reader, enable_his_evidence=True, evidence_planning=workflow) as origin,
            browser.new_context(viewport={"width": 390, "height": 800}, has_touch=True) as device,
        ):
            page = device.new_page()
            page.goto(origin + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(doctor_key)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            card = page.locator("#checkin-" + item)
            editor = card.get_by_label("写下给患者的近况回复")
            editor.fill("合成未签发草稿，保持现有内容。")
            editor.evaluate("node => { window.originalClinicalDraft = node; node.setSelectionRange(2, 7); }")
            panel = card.locator(".case-evidence")
            with page.expect_response("**/evidence") as checked:
                panel.get_by_text("核对依据", exact=True).press("Enter")
            assert checked.value.ok
            result = checked.value.json()
            states = {source["kind"]: source["state"] for source in result["sources"]}
            assert states["record"] == "offline"
            assert states["followup"] == ("available" if planning else "offline")
            if planning:
                panel.get_by_text("院内随访问卷 · 1 条", exact=True).press("Enter")
                expect(panel.get_by_text(FOLLOWUP_QUOTE, exact=True)).to_be_visible()
                assert len(first.inputs) == len(review.inputs) == 1
            else:
                expect(panel.get_by_text(FOLLOWUP_QUOTE, exact=True)).to_have_count(0)
                assert not first.inputs and not review.inputs
            assert reads == {"record": 1, "followup": 2 if planning else 1}
            assert editor.evaluate("node => node === window.originalClinicalDraft && node.selectionStart === 2 && node.selectionEnd === 7")
            expect(editor).to_have_value("合成未签发草稿，保持现有内容。")
            assert not store.checkins(patient, visit)["entries"][0].get("reply")
