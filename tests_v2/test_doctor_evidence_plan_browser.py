import json
from collections import Counter
from contextlib import ExitStack
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_clinical_rag import FOLLOWUP_QUOTE, bundle, doc, followup
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle
from test_pilot_evidence import LOCAL_QUOTE
from test_pilot_evidence_planning import Choice

from continucare_v2.clinical_rag import CLINICAL_RELEASE
from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot_evidence_planning import EvidencePlanning
from continucare_v2.pilot_store import PilotStore, local_day


@pytest.mark.parametrize("mode", ["fixed", "bounded", "local-load", "peak-flow"])
def test_doctor_can_keep_writing_when_evidence_is_incomplete(browser, tmp_path, monkeypatch, mode):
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
        if mode == "peak-flow" and kind == "followup":
            questionnaire = followup(subject="TEST-A", encounter="current-visit")
            questionnaire["resource"]["item"] = [
                {"linkId": "fev1", "text": "FEV1", "answer": [{"valueQuantity": {"value": 1.8, "unit": "L"}}]},
                {"linkId": "pef", "text": "Peak expiratory flow",
                 "answer": [{"valueQuantity": {"value": "WIRE_DECIMAL", "unit": "L/min"}}]},
            ]
            return 200, json.dumps(bundle(questionnaire)).replace('"WIRE_DECIMAL"', "360.00").encode()
        if mode == "local-load":
            item = doc if kind == "record" else followup
            return 200, bundle(item(subject="TEST-A", encounter="current-visit"))
        if kind == "followup" and reads[kind] > 1:
            return 200, bundle(followup(subject="TEST-A", encounter="separate-visit"))
        return 503, {}

    overloaded = mode == "local-load"
    planning = mode in {"bounded", "local-load"}
    if overloaded:
        monkeypatch.setattr("continucare_v2.pilot_evidence_planning.SOURCE_SLOTS", 2)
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
        note = "合成家庭呼气峰流速 360.0（单位待核对）。" if mode == "peak-flow" else LOCAL_QUOTE
        item = store.record_checkin(patient, visit, 1, "same", note, uuid4().hex)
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
            if mode == "fixed":
                assert editor.evaluate("""(node, visit) => {
                  const realFetch = window.fetch;
                  const now = Date.now;
                  let detailRead = false;
                  window.fetch = (path, options) => {
                    if (path === '/api/visits/' + visit) detailRead = true;
                    return realFetch(path, options);
                  };
                  try {
                    Date.now = () => now() + 31_000;
                    document.dispatchEvent(new Event('visibilitychange'));
                    return !detailRead && document.activeElement === node
                      && node.selectionStart === 2 && node.selectionEnd === 7;
                  } finally {
                    Date.now = now;
                    window.fetch = realFetch;
                  }
                }""", visit)
            panel = card.locator(".case-evidence")
            with ExitStack() as competing:
                if overloaded:
                    competing.enter_context(workflow._source_slots)
                    competing.enter_context(workflow._source_slots)
                with page.expect_response("**/evidence") as checked:
                    panel.get_by_text("核对依据", exact=True).press("Enter")
                assert checked.value.ok
                result = checked.value.json()
            states = {source["kind"]: source["state"] for source in result["sources"]}
            if overloaded:
                assert states["record"] == states["followup"] == "busy"
                expect(panel.get_by_text("院内出院病历 · 查证服务暂忙，可稍后再次查证", exact=True)).to_be_visible()
                expect(panel.get_by_text("接口暂不可达", exact=False)).to_have_count(0)
                assert reads == {} and not first.inputs and not review.inputs
                question = "这两份再查一次，出处是什么？"
                panel.get_by_label("追问当前待办", exact=True).fill(question)
                def target(response):
                    return response.url.endswith("/evidence") and response.request.post_data_json.get("question") == question

                check_again = panel.get_by_role("button", name="查证", exact=True)
                with workflow._source_slots, workflow._source_slots, page.expect_response(target) as delayed:
                    check_again.click()
                request_body = delayed.value.request.post_data_json
                assert request_body["continuation"] == result["continuation"] and request_body["continuation"]
                assert all(source["state"] == "busy" for source in delayed.value.json()["sources"]
                           if source["kind"] in {"record", "followup"})
                expect(check_again).not_to_have_attribute("aria-disabled", "true")
                with page.expect_response(target) as recovered:
                    panel.get_by_role("button", name="重查这次问题", exact=True).press("Enter")
                assert recovered.value.ok and recovered.value.request.post_data_json == request_body
                expect(panel.get_by_text("院内随访问卷 · 1 条", exact=True)).to_be_visible()
                expect(check_again).to_be_focused()
                assert reads == {"record": 1, "followup": 1} and not first.inputs and not review.inputs
            elif mode == "peak-flow":
                assert states["record"] == "offline" and states["followup"] == "available"
                panel.get_by_text("院内随访问卷 · 1 条", exact=True).press("Enter")
                expect(panel.get_by_text("Peak expiratory flow：360.00 L/min", exact=True)).to_be_visible()
                expect(panel.get_by_text("FEV1", exact=False)).to_have_count(0)
                assert [citation["url"] for source in result["sources"] if source["kind"] == "knowledge"
                        for citation in source["citations"]] == ["https://www.nhlbi.nih.gov/sites/default/files/publications/SoYouHaveAsthma_PRINT-reduced-filesize.pdf#page=29"]
                assert reads == {"record": 1, "followup": 1} and not first.inputs and not review.inputs
            elif planning:
                assert states["record"] == "offline" and states["followup"] == "available"
                panel.get_by_text("院内随访问卷 · 1 条", exact=True).press("Enter")
                expect(panel.get_by_text(FOLLOWUP_QUOTE, exact=True)).to_be_visible()
                assert len(first.inputs) == len(review.inputs) == 1
                assert reads == {"record": 1, "followup": 2}
            else:
                assert states["record"] == states["followup"] == "offline"
                expect(panel.get_by_text(FOLLOWUP_QUOTE, exact=True)).to_have_count(0)
                assert not first.inputs and not review.inputs
                assert reads == {"record": 1, "followup": 1}
            assert editor.evaluate("node => node === window.originalClinicalDraft && node.selectionStart === 2 && node.selectionEnd === 7")
            expect(editor).to_have_value("合成未签发草稿，保持现有内容。")
            assert not store.checkins(patient, visit)["entries"][0].get("reply")


def test_doctor_can_recheck_one_exact_measurement_without_losing_reply(browser, tmp_path):
    store = PilotStore(tmp_path / "exact-measurement.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成查证医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成责任护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=5)).isoformat()
    exact = "合成病历的空腹血糖原文。"
    decoy = "合成病历的餐后血糖原文。"
    pressure = "家庭血压：<=118.40 mmHg"
    serum = "合成病历的血清肌酐原文。"
    reads = Counter()

    def hospital(_method, path, _payload, _headers):
        source = path.split("?", 1)[0]
        if source.endswith("/Appointment"):
            return 200, hospital_bundle(day)
        if source.endswith("/DocumentReference"):
            reads["record"] += 1
            return 200, bundle(
                doc(decoy, subject="TEST-A", identifier="post-meal"),
                doc(exact, subject="TEST-A", identifier="fasting"),
                doc(serum, subject="TEST-A", identifier="creatinine"),
            )
        reads["followup"] += 1
        questionnaire = followup(subject="TEST-A", identifier="pressure")
        questionnaire["resource"]["item"] = [{"linkId": "pressure", "text": "家庭血压",
            "answer": [{"valueQuantity": {"value": "WIRE_DECIMAL", "comparator": "<=", "unit": "mmHg"}}]}]
        return 200, json.dumps(bundle(questionnaire)).replace('"WIRE_DECIMAL"', "118.40").encode()

    with stub_api(hospital) as his:
        reader = HospitalReader(his)
        authority = read_visit(reader, "TEST-A")
        for member in (doctor_id, nurse_id):
            store.set_hospital_scope(member, authority["namespace"], "TEST-A", "合成查证患者")
        visit = store.publish(doctor, {"kind": "check-appointment", "label": "合成查证患者",
            "instruction": "请带上合成记录。", "provenance": "合成院内计划",
            "contact": "010-55550123", "appointment": day}, uuid4().hex, authority, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        item = store.record_checkin(patient, visit, 1, "same", LOCAL_QUOTE, uuid4().hex)
        store.refer_checkin(nurse, visit, item)
        with (
            voice_browser_server(store.path, None, hospital=reader, enable_his_evidence=True) as address,
            browser.new_context(viewport={"width": 390, "height": 800}, has_touch=True) as device,
        ):
            page = device.new_page()
            page.goto(address + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(doctor_key)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            case = page.locator("#checkin-" + item)
            draft = case.get_by_label("写下给患者的近况回复")
            draft.fill("合成未签发回复。")
            draft.evaluate("node => { window.exactMeasurementDraft = node; node.setSelectionRange(1, 4); }")
            panel = case.locator(".case-evidence")
            with page.expect_response("**/evidence") as opened:
                panel.get_by_text("核对依据", exact=True).press("Enter")
            assert opened.value.ok
            before = reads.copy()
            ask = panel.get_by_label("追问当前待办", exact=True)

            def query(text):
                ask.fill(text)
                with page.expect_response("**/evidence") as result:
                    panel.get_by_role("button", name="查证", exact=True).click()
                assert result.value.ok

            query("查病历里关于空腹血糖的记录，以及随访里关于家庭血压的记录。")
            expect(panel.get_by_role("heading", name="空腹血糖", exact=True)).to_be_visible()
            expect(panel.get_by_role("heading", name="家庭自测血压", exact=True)).to_be_visible()
            panel.get_by_text("院内随访问卷 · 1 条", exact=True).press("Enter")
            expect(panel.get_by_text(pressure, exact=True)).to_be_visible()
            expect(panel.get_by_text("问卷填报于 2026-11-26 15:00（北京时间）", exact=False)).to_be_visible()
            expect(panel.get_by_text("v1:QuestionnaireResponse/pressure.item[0].answer[0].valueQuantity@2", exact=True)
                   ).to_be_visible()
            assert reads - before == {"record": 1, "followup": 1}
            query("第一项的原文")
            expect(panel.get_by_role("heading", name="家庭自测血压", exact=True)).to_have_count(0)
            panel.get_by_text("院内出院病历 · 1 条", exact=True).press("Enter")
            expect(panel.get_by_text(exact, exact=True)).to_be_visible()
            expect(panel.get_by_text(decoy, exact=True)).to_have_count(0)
            assert reads - before == {"record": 2, "followup": 1}

            query("病历里关于血清肌酐的记录；糖化血红蛋白的医学依据是什么？")
            expect(panel.get_by_role("heading", name="血清肌酐", exact=True)).to_be_visible()
            expect(panel.get_by_role("heading", name="糖化血红蛋白", exact=False)).to_be_visible()
            panel.get_by_text("院内出院病历 · 1 条", exact=True).press("Enter")
            expect(panel.get_by_text(serum, exact=True)).to_be_visible()
            expect(panel.get_by_text(exact, exact=True)).to_have_count(0)
            assert reads - before == {"record": 3, "followup": 1}
            query("后者的原文")
            public_card = CLINICAL_RELEASE.get("a1c")
            assert public_card is not None
            public_result = panel.get_by_role("region", name=public_card.title, exact=True)
            public_result.get_by_text("医学出处 · 1 条", exact=True).press("Enter")
            expect(public_result.get_by_text(public_card.summary, exact=True)).to_be_visible()
            expect(public_result.get_by_text(public_card.section, exact=True)).to_be_visible()
            expect(public_result.get_by_role("link", name=f"{public_card.publisher}｜{public_card.source_title}")
                   ).to_have_attribute("href", public_card.url)
            expect(public_result.get_by_text(
                f"knowledge:{public_card.version}:{public_card.id}:{public_card.digest[:12]}", exact=True)).to_be_visible()
            expect(panel.get_by_role("region", name="血清肌酐", exact=True)).to_have_count(0)
            assert reads - before == {"record": 3, "followup": 1}
            expect(draft).to_have_value("合成未签发回复。")
            assert draft.evaluate("node => node === window.exactMeasurementDraft && node.selectionStart === 1 && node.selectionEnd === 4")
            assert not store.checkins(patient, visit)["entries"][0].get("reply")
            for wording in ("查出院小结里的餐后血糖原文。", "刚才那项原文再查。"):
                query(wording)
                expect(panel.get_by_text("餐后血糖", exact=True)).to_be_visible()
                panel.get_by_text("院内出院病历 · 1 条", exact=True).press("Enter")
                expect(panel.get_by_text(decoy, exact=True)).to_be_visible()
                expect(panel.get_by_text(exact, exact=True)).to_have_count(0)
            assert reads - before == {"record": 5, "followup": 1}

            query("病历里关于空腹血糖的记录；病历里关于餐后血糖的记录。")
            first_measurement = panel.get_by_role("region", name="空腹血糖", exact=True)
            second_measurement = panel.get_by_role("region", name="餐后血糖", exact=True)
            expect(first_measurement).to_be_visible()
            expect(second_measurement).to_be_visible()
            assert reads - before == {"record": 6, "followup": 1}
            query("后者的原文。")
            expect(first_measurement).to_have_count(0)
            second_measurement.get_by_text("院内出院病历 · 1 条", exact=True).press("Enter")
            expect(second_measurement.get_by_text(decoy, exact=True)).to_be_visible()
            assert reads - before == {"record": 7, "followup": 1}
            expect(draft).to_have_value("合成未签发回复。")
            assert draft.evaluate("node => node.selectionStart === 1 && node.selectionEnd === 4")
