import argparse
import json
import re
from collections import Counter
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from test_browser import voice_browser_server
from test_clinical_rag import bundle, doc, followup
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle

from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot_store import PilotStore, local_day

HERE = Path(__file__).parent
PROTOCOL = json.loads((HERE / "protocol.json").read_text())
DRAFT = PROTOCOL["draft"]
INDEPENDENT = json.loads((HERE / "independent-new.json").read_text())
FINAL_HOLDOUT = json.loads((HERE / "final-holdout.json").read_text())
CREATININE = "合成查证：血清肌酐 86.00 μmol/L，出院病历原句。"
POST_MEAL = "合成查证：餐后血糖 8.30 mmol/L，出院病历原句。"
FASTING = "合成查证：空腹血糖 5.10 mmol/L，出院病历原句。"
A1C_2 = "糖化血红蛋白：>=6.40 %"
A1C_3 = "糖化血红蛋白：>=6.70 %"
BP = "家庭血压：<=123.50 mmHg"
CREATININE_REF = "v1:DocumentReference/blind-creatinine.description@4"
POST_MEAL_REF = "v1:DocumentReference/blind-post-meal.description@7"
FASTING_REF = "v1:DocumentReference/blind-fasting.description@8"
A1C_2_REF = "v1:QuestionnaireResponse/blind-a1c.item[0].answer[0].valueQuantity@2"
A1C_3_REF = "v1:QuestionnaireResponse/blind-a1c.item[0].answer[0].valueQuantity@3"
BP_REF = "v1:QuestionnaireResponse/blind-bp.item[0].answer[0].valueQuantity@4"


def questionnaire(title, rid, version, comparator, unit):
    wrapped = followup(subject="TEST-A", identifier=rid)
    resource = wrapped["resource"]
    resource["meta"]["versionId"] = version
    resource["item"] = [
        {"linkId": rid, "text": title,
         "answer": [{"valueQuantity": {"value": rid.upper(), "comparator": comparator, "unit": unit}}]}
    ]
    return wrapped


def serve_scenario(browser, protocol, database, captures):
    code = protocol["id"]
    store = PilotStore(database)
    doctor_id, doctor_key = store.issue_staff("合成查证医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成责任护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=5)).isoformat()
    calls = Counter()
    upstream = {"a1c_revision": "2", "followup_status": 200}

    def hospital(method, path, _payload, _headers):
        assert method == "GET"
        source = urlsplit(path).path.rsplit("/", 1)[-1]
        if source == "Appointment":
            return 200, hospital_bundle(day)
        calls[source] += 1
        if code == "D05":
            fixture = protocol["fixture"]
            if source == "DocumentReference":
                chart = doc(fixture["record"][0], subject="TEST-A", identifier="blind-oxygen-chart", version="11")
                return 200, bundle(chart)
            assert source == "QuestionnaireResponse"
            oxygen = questionnaire("血氧饱和度", "blind-oxygen-form", "6", ">=", "%")
            oxygen["resource"]["item"].append(
                {"linkId": "blind-pulse", "text": "脉搏", "answer": [{"valueQuantity": {"value": 78, "unit": "次/分"}}]}
            )
            return 200, json.dumps(bundle(oxygen)).replace('"BLIND-OXYGEN-FORM"', "93.50").encode()
        if code == "D04":
            fixture = protocol["fixture"]
            if source == "DocumentReference":
                return 200, bundle(doc(fixture["record"][0], subject="TEST-A", identifier="blind-record-a1c", version="9"))
            assert source == "QuestionnaireResponse"
            flow = questionnaire("Peak expiratory flow", "blind-flow", "5", ">=", "L/min")
            flow["resource"]["item"].append(
                {"linkId": "blind-fev1", "text": "FEV1", "answer": [{"valueQuantity": {"value": 2.35, "unit": "L"}}]}
            )
            return 200, json.dumps(bundle(flow)).replace('"BLIND-FLOW"', "410.50").encode()
        if source == "DocumentReference":
            return 200, bundle(
                doc(FASTING, subject="TEST-A", identifier="blind-fasting", version="8"),
                doc(CREATININE, subject="TEST-A", identifier="blind-creatinine", version="4"),
                doc(POST_MEAL, subject="TEST-A", identifier="blind-post-meal", version="7"),
            )
        assert source == "QuestionnaireResponse"
        if upstream["followup_status"] != 200:
            return upstream["followup_status"], {}
        version = upstream["a1c_revision"]
        a1c = questionnaire("糖化血红蛋白", "blind-a1c", version, ">=", "%")
        pressure = questionnaire("家庭血压", "blind-bp", "4", "<=", "mmHg")
        payload = json.dumps(bundle(pressure, a1c))
        a1c_value = "6.40" if version == "2" else "6.70"
        return 200, payload.replace('"BLIND-A1C"', a1c_value).replace('"BLIND-BP"', "123.50").encode()

    with stub_api(hospital) as upstream_address:
        reader = HospitalReader(upstream_address)
        authority = read_visit(reader, "TEST-A")
        for principal in (doctor_id, nurse_id):
            store.set_hospital_scope(principal, authority["namespace"], "TEST-A", "合成查证患者")
        visit = store.publish(
            doctor, {"kind": "check-appointment", "label": "合成查证患者", "instruction": "请带上合成检查记录。",
                     "provenance": "合成院内计划", "contact": "010-55550123", "appointment": day},
            uuid4().hex, authority, nurse=nurse_id,
        )["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        item = store.record_checkin(patient, visit, 1, "same", "合成无指标占位报告，语义与院内来源区分。", uuid4().hex)
        store.refer_checkin(nurse, visit, item)
        viewport = {"width": 390, "height": 844} if code in {"D03", "D04"} else {"width": 1366, "height": 900}
        with (
            voice_browser_server(store.path, None, hospital=reader, enable_his_evidence=True) as origin,
            browser.new_context(viewport=viewport, has_touch=(code in {"D03", "D04"})) as device,
        ):
            page = device.new_page()
            page_errors = []
            console_errors = []
            failed_paths = []
            page.on("response", lambda response: failed_paths.append((response.status, urlsplit(response.url).path))
                    if response.status >= 400 else None)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on("console", lambda message: console_errors.append(message.text)
                    if message.type in {"error", "warning"} else None)
            page.goto(origin + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(doctor_key)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            case = page.locator("#checkin-" + item)
            draft = case.get_by_label("写下给患者的近况回复")
            draft.fill(DRAFT)
            draft.evaluate("(node, range) => { window.originalBlindDraft = node; node.setSelectionRange(...range); }",
                           PROTOCOL["selection"])
            panel = case.locator(".case-evidence")
            ask = panel.get_by_label("追问当前待办", exact=True)
            submit = panel.get_by_role("button", name="查证", exact=True)
            retry = panel.get_by_role("button", name="重查这次问题", exact=True)
            result = panel.locator(".case-evidence-results")

            def trigger(label, action, question):
                before = calls.copy()

                def matches(response):
                    if not response.url.endswith("/evidence") or response.request.method != "POST":
                        return False
                    request = response.request.post_data_json
                    return not request.get("verify") and request.get("question") == question

                with page.expect_response(matches, timeout=5000) as checked:
                    action()
                expect(submit).not_to_have_attribute("aria-disabled", "true")
                response = checked.value
                payload = response.json()
                rows = result.locator("details").all()
                for group in rows:
                    if group.locator("summary").is_visible() and group.get_attribute("open") is None:
                        group.locator("summary").click()
                headings = result.get_by_role("heading").all_text_contents()
                body = result.inner_text()
                panel_text = panel.inner_text()
                request = response.request.post_data_json
                continuation = request.get("continuation") or ""
                current_draft = draft.evaluate("node => ({id: node===window.originalBlindDraft, value: node.value, "
                                               "selection: [node.selectionStart, node.selectionEnd]})")
                if captures and label != "opened":
                    panel.screenshot(path=captures / f"{code}-{label}.png")
                return {"http": response.status, "continuation_sent": bool(continuation),
                        "reads": dict(calls - before), "headings": headings,
                        "api_message": payload.get("next_step"), "visible_result": body,
                        "visible_retry": retry.is_visible(), "visible_status": panel.locator("[role=status]").inner_text(),
                        "input_preserved": ask.input_value() == question, "panel_has_original_question": question in panel_text,
                        "draft_preserved": current_draft == {"id": True, "value": DRAFT, "selection": PROTOCOL["selection"]},
                        "draft_unsigned": not store.checkins(patient, visit)["entries"][0].get("reply")}, request

            env = {
                "title": page.title(), "path": urlsplit(page.url).path, "viewport": viewport,
                "workbench_visible": draft.is_visible() and panel.is_visible(),
                "framework_error_overlay": page.locator("vite-error-overlay, #webpack-dev-server-client-overlay, nextjs-portal").count(),
            }
            opened, _ = trigger("opened", lambda: panel.get_by_text("核对依据", exact=True).press("Enter"), "")

            def query(label, text):
                ask.fill(text)
                return trigger(label, submit.click, text)

            initial, _ = query("initial", protocol["initial"])
            if code == "D03":
                upstream["followup_status"] = 503
            follow_question_key = {"D04": "ambiguous", "D05": "narrow"}.get(code, "follow")
            follow, requested = query("follow", protocol[follow_question_key])
            steps = {"opened": opened, "initial": initial, "follow": follow}
            if code == "D01":
                upstream["a1c_revision"] = "3"
                steps["revised"] = query("revised", protocol["revised"])[0]
            if code == "D03":
                upstream["followup_status"] = 200
                if retry.is_visible():
                    repeated, retried = trigger("retry", retry.click, protocol["follow"])
                    repeated["replayed_original_request"] = retried == requested
                    steps["retry"] = repeated
            if code == "D04":
                steps["clarified"] = query("clarified", protocol["clarified"])[0]
            env["page_errors"] = page_errors
            env["console_errors"] = console_errors
            env["failed_endpoint_responses"] = failed_paths
            env["horizontal_overflow"] = page.evaluate("document.documentElement.scrollWidth > innerWidth")
            return env, steps


def has(step, *items):
    return all(item in step["visible_result"] for item in items)


def excludes(step, *items):
    return all(item not in step["visible_result"] for item in items)


def judge(code, steps):
    first, follow = steps["initial"], steps["follow"]
    checks = {
        "response_success": all(step["http"] == 200 for step in steps.values()),
        "draft_and_selection_preserved_without_send":
            all(step["draft_preserved"] and step["draft_unsigned"] for step in steps.values()),
        "follow_sent_prior_context": follow["continuation_sent"],
    }
    if code == "D01":
        revised = steps["revised"]
        checks.update(
            initial_exact_values_and_refs=has(first, CREATININE, CREATININE_REF, A1C_2, A1C_2_REF),
            follow_only_questionnaire_value_and_ref=has(follow, A1C_2, A1C_2_REF)
            and excludes(follow, CREATININE, CREATININE_REF, BP, BP_REF) and follow["reads"] == {"QuestionnaireResponse": 1},
            revised_only_current_value_and_ref=has(revised, A1C_3, A1C_3_REF)
            and excludes(revised, A1C_2, A1C_2_REF, CREATININE, CREATININE_REF, BP, BP_REF)
            and revised["reads"] == {"QuestionnaireResponse": 1},
        )
    elif code == "D02":
        checks.update(
            initial_exact_values_and_refs_in_requested_order=has(first, POST_MEAL, POST_MEAL_REF, FASTING, FASTING_REF)
            and first["headings"][:2] == ["餐后血糖", "空腹血糖"],
            follow_only_requested_record_and_ref=has(follow, POST_MEAL, POST_MEAL_REF)
            and excludes(follow, FASTING, FASTING_REF) and follow["reads"] == {"DocumentReference": 1},
        )
    elif code == "D05":
        fixture = FINAL_HOLDOUT["fixture"]
        record_value, record_ref = fixture["record"]
        questionnaire_value, questionnaire_ref = fixture["questionnaire"]
        decoy = fixture["questionnaire_decoy"]
        checks.pop("follow_sent_prior_context")
        checks.update(
            initial_reads_each_source_once=first["reads"] == {"DocumentReference": 1, "QuestionnaireResponse": 1},
            initial_exact_values_and_refs=has(first, record_value, record_ref, questionnaire_value, questionnaire_ref)
            and excludes(first, decoy),
            narrow_reads_only_requested_document=follow["reads"] == {"DocumentReference": 1},
            narrow_returns_original_record_and_ref=has(follow, record_value, record_ref)
            and excludes(follow, questionnaire_value, questionnaire_ref, decoy),
            narrow_no_unnecessary_clarification=not re.search(r"请写明|请明确|请选择",
                                                              follow["visible_result"] + follow["visible_status"]),
        )
    elif code == "D04":
        fixture = INDEPENDENT["fixture"]
        questionnaire_value, questionnaire_ref = fixture["questionnaire"]
        record_value, record_ref = fixture["record"]
        decoy = fixture["questionnaire_decoy"]
        clarified = steps["clarified"]
        checks.update(
            initial_exact_values_and_refs=has(first, questionnaire_value, questionnaire_ref, record_value, record_ref)
            and excludes(first, decoy),
            ambiguous_no_hospital_reads_and_no_guessed_citations=follow["reads"] == {}
            and excludes(follow, questionnaire_value, questionnaire_ref, record_value, record_ref, decoy),
            ambiguous_visible_clarification=bool(re.search(r"写明|选择|请选择|哪一项|哪个指标|哪份",
                                                            follow["visible_result"] + follow["visible_status"])),
            clarified_direct_questionnaire_value_and_ref_without_other_record=has(
                clarified, questionnaire_value, questionnaire_ref)
            and excludes(clarified, record_value, record_ref, decoy) and clarified["reads"] == {"QuestionnaireResponse": 1},
        )
    else:
        replay = steps.get("retry")
        checks.update(
            initial_exact_values_and_refs=has(first, FASTING, FASTING_REF, BP, BP_REF),
            failure_tied_to_requested_source_without_relabeling_old_value=
            has(follow, "院内随访问卷", "接口暂不可达") and excludes(follow, FASTING, FASTING_REF, BP, BP_REF)
            and follow["reads"] == {"QuestionnaireResponse": 1},
            failure_explains_next_manual_action=bool(re.search(r"稍后|再试|核实|人工|重新查证",
                                                               follow["visible_result"] + follow["visible_status"])),
            failure_one_click_retry_or_preserved_question=follow["visible_retry"] or follow["input_preserved"],
            recovery_replays_original_request_and_ref=bool(replay and replay["replayed_original_request"]
                and has(replay, BP, BP_REF) and excludes(replay, FASTING, FASTING_REF)
                and replay["reads"] == {"QuestionnaireResponse": 1}),
        )
    return checks


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", required=True)
    parser.add_argument("--output", type=Path, help="Optional directory for the JSON report and screenshots.")
    parser.add_argument("--captures", action="store_true", help="Include screenshots of the post-login evidence panel.")
    parser.add_argument("--only", choices=["D01", "D02", "D03", "D04", "D05"])
    args = parser.parse_args()
    if args.captures and not args.output:
        parser.error("--captures requires --output")
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
    captures = (args.output / (args.build + "-screenshots")) if args.captures else None
    if captures:
        captures.mkdir(exist_ok=True)
    report = {"build": args.build, "scenarios": {}}
    with TemporaryDirectory(prefix="blind-doctor-") as data, sync_playwright() as playwright, playwright.chromium.launch() as chromium:
        report["chromium"] = chromium.version
        for case in [*PROTOCOL["scenarios"], INDEPENDENT, FINAL_HOLDOUT]:
            identifier = case["id"]
            if args.only and identifier != args.only:
                continue
            env, steps = serve_scenario(chromium, case, Path(data) / f"{identifier}.sqlite", captures)
            report["scenarios"][identifier] = {"env": env, "checks": judge(identifier, steps), "steps": steps}
    if args.output:
        (args.output / f"{args.build}-result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    for identifier, evidence in report["scenarios"].items():
        print(identifier, json.dumps(evidence["checks"], ensure_ascii=False))
