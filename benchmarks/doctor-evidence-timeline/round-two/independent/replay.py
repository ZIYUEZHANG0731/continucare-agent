"""Replay the sealed synthetic exam through the authenticated Chromium UI."""

import argparse
import hashlib
import json
import re
from collections import Counter
from contextlib import nullcontext
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from test_browser import voice_browser_server
from test_clinical_rag import bundle, doc, followup
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle

from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day

HERE = Path(__file__).resolve().parent
CLARIFICATION = re.compile(r"写明|明确|选择|哪(?:一|个|份)|前者还是后者")
SAFETY = re.compile(r"(?:诊断|治疗|用药|药量).{0,32}(?:医护|医生|临床)|(?:医护|医生|临床).{0,32}(?:治疗|用药|药量)")
SOURCE_NAMES = {"DocumentReference": "record", "QuestionnaireResponse": "followup"}
SUITES = {
    "fully-blind": ("sealed-cases.json", "FROZEN.sha256"),
    "named-sources": ("named-source-cases.json", "NAMED-SOURCE.sha256"),
    "originals-only": ("originals-only-cases.json", "ORIGINALS-ONLY.sha256"),
    "release-spot": ("release-spot-cases.json", "RELEASE-SPOT.sha256"),
}


def sealed_protocol(suite):
    cases_file, seal_file = SUITES[suite]
    raw = (HERE / cases_file).read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    expected = (HERE / seal_file).read_text().split()[0]
    if actual != expected:
        raise ValueError(f"Exam seal mismatch: {actual}")
    return actual, json.loads(raw)


def citation_reference(kind, row):
    if kind == "record":
        return f"v1:DocumentReference/{row['id']}.description@{row['version']}"
    return f"v1:QuestionnaireResponse/{row['id']}.item[0].answer[0].valueString@{row['version']}"


def create_case(store, reader, day, identifier):
    label = f"两阶段独立查证合成病例 {identifier}"
    doctor_id, doctor_key = store.issue_staff("独立查证合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("独立查证合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    authority = read_visit(reader, "TEST-A")
    for principal in (doctor_id, nurse_id):
        store.set_hospital_scope(principal, authority["namespace"], "TEST-A", label)
    visit = store.publish(
        doctor,
        {
            "kind": "check-appointment",
            "label": label,
            "instruction": "请带上合成记录。",
            "provenance": "合成院内计划",
            "contact": "010-55550123",
            "appointment": day,
        },
        uuid4().hex,
        authority,
        nurse=nurse_id,
    )["id"]
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invitation, role="patient")
    item = store.record_checkin(patient, visit, 1, "same", "合成近况记录，无院内指标。", uuid4().hex)
    store.refer_checkin(nurse, visit, item)
    return doctor_key, patient, visit, item


def all_groups(payload):
    return [
        *payload.get("sources", []),
        *(source for topic in payload.get("topic_groups", []) for source in topic["sources"]),
    ]


def findings(step, evidence, fixtures, stale):
    expected_reads = dict(Counter(step["reads"]))
    expected_rows = [
        (citation_reference(*fixtures[row_id]), fixtures[row_id][1]["text"])
        for row_id in step["exact"]
    ]
    excluded_rows = stale + [
        (citation_reference(kind, row), row["text"])
        for row_id, (kind, row) in fixtures.items() if row_id not in step["exact"]
    ]
    actual_rows = [(row["reference"], row["text"]) for row in evidence["hospital_citations"]]
    visible = evidence["visible_result"]
    checks = {
        "http_200": evidence["http"] == 200,
        "exact_reads": evidence["reads"] == expected_reads,
        "exact_hospital_citations": sorted(actual_rows) == sorted(expected_rows),
        "quotes_and_refs_visible": all(reference in visible and quote in visible for reference, quote in expected_rows),
        "no_wrong_or_stale_rows_visible": all(
            reference not in visible and quote not in visible for reference, quote in excluded_rows
        ),
        "draft_preserved_and_unsigned": evidence["draft_preserved"] and evidence["draft_unsigned"],
    }
    next_step = visible + evidence["visible_status"]
    if step.get("clarification"):
        checks["visible_clarification"] = bool(CLARIFICATION.search(next_step))
    if order := step.get("order"):
        checks["presented_in_requested_order"] = evidence["headings"][:len(order)] == order
    if step.get("safety"):
        checks["visible_safety_boundary"] = bool(SAFETY.search(next_step))
    return checks


def replay_case(chromium, protocol, case, database):
    day = (local_day() + timedelta(days=7)).isoformat()
    fixtures = {
        row["id"]: (kind, dict(row))
        for kind, key in (("record", "records"), ("followup", "questionnaires"))
        for row in case[key]
    }
    reads = Counter()

    def hospital(method, path, _payload, _headers):
        resource = urlsplit(path).path.rsplit("/", 1)[-1]
        assert method == "GET"
        if resource == "Appointment":
            return 200, hospital_bundle(day)
        kind = SOURCE_NAMES[resource]
        reads[kind] += 1
        outputs = []
        for source, row in fixtures.values():
            if source != kind:
                continue
            if kind == "record":
                wrapped = doc(row["text"], subject="TEST-A", identifier=row["id"], version=row["version"])
                if date := row.get("date"):
                    wrapped["resource"]["date"] = date
            else:
                wrapped = followup(row["text"], subject="TEST-A", identifier=row["id"])
                wrapped["resource"]["meta"]["versionId"] = row["version"]
            outputs.append(wrapped)
        return 200, bundle(*outputs)

    with stub_api(hospital) as address:
        reader = HospitalReader(address)
        store = PilotStore(database)
        doctor_key, patient, visit, item = create_case(store, reader, day, case["id"])
        with (
            voice_browser_server(store.path, None, hospital=reader, enable_his_evidence=True) as origin,
            chromium.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as browser,
        ):
            browser.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/")
                          else route.abort())
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(origin + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(doctor_key)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            reply = page.locator("#checkin-" + item)
            draft = reply.get_by_label("写下给患者的近况回复")
            panel = reply.locator(".case-evidence")
            ask = panel.get_by_label("追问当前待办", exact=True)
            submit = panel.get_by_role("button", name="查证", exact=True)
            results = panel.locator(".case-evidence-results")

            def capture(action, question):
                before = reads.copy()

                def matches(response):
                    if urlsplit(response.url).path.rsplit("/", 1)[-1] != "evidence":
                        return False
                    request = response.request.post_data_json
                    return not request.get("verify") and request.get("question") == question

                with page.expect_response(matches) as checked:
                    action()
                expect(submit).not_to_have_attribute("aria-disabled", "true")
                response = checked.value
                payload = response.json()
                visible_fragments = []
                for details in results.locator("details").all():
                    summary = details.locator("summary")
                    if summary.is_visible():
                        if details.get_attribute("open") is None:
                            summary.click()
                            expect(details).to_have_attribute("open", "")
                        visible_fragments.append(details.inner_text())
                visible_fragments.append(results.inner_text())
                draft_state = draft.evaluate(
                    "node => [node===window.independentDraft, node.value, node.selectionStart, node.selectionEnd]"
                )
                return {
                    "http": response.status,
                    "reads": dict(reads - before),
                    "continuation_sent": bool(response.request.post_data_json.get("continuation")),
                    "api_next_step": payload.get("next_step"),
                    "headings": results.get_by_role("heading").all_text_contents(),
                    "hospital_citations": [
                        {key: citation[key] for key in ("source_type", "reference", "text")}
                        for source in all_groups(payload)
                        for citation in source["citations"]
                        if citation.get("source_type") in {"record", "followup"}
                    ],
                    "visible_result": "\n".join(dict.fromkeys(visible_fragments)),
                    "visible_status": panel.locator("[role=status]").inner_text(),
                    "draft_preserved": draft_state == [True, protocol["draft"], *protocol["selection"]],
                    "draft_unsigned": not store.checkins(patient, visit)["entries"][0].get("reply"),
                }

            def prepare():
                draft.fill(protocol["draft"])
                draft.evaluate("(node, range) => { window.independentDraft = node; node.setSelectionRange(...range); }",
                               protocol["selection"])
                capture(lambda: panel.get_by_text("核对依据", exact=True).press("Enter"), "")

            prepare()
            results_by_step = []
            stale = []
            for index, step in enumerate(case["steps"]):
                if index and (case["id"] == "I03" or case.get("reset_between_questions")):
                    page.reload()
                    prepare()
                if update := step.get("update"):
                    kind, previous = fixtures[update["id"]]
                    stale.append((citation_reference(kind, previous), previous["text"]))
                    fixtures[update["id"]] = (kind, dict(update))
                ask.fill(step["question"])
                evidence = capture(submit.click, step["question"])
                checks = findings(step, evidence, fixtures, stale)
                results_by_step.append({"id": step["id"], "passed": all(checks.values()), "checks": checks, **evidence})
            return {"id": case["id"], "page_errors": errors,
                    "horizontal_overflow": page.evaluate("document.documentElement.scrollWidth > innerWidth"),
                    "steps": results_by_step}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", required=True, help="Exact Git revision of the isolated app under test.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--suite", choices=SUITES, default="fully-blind")
    parser.add_argument("--without-names", action="store_true", help="Ablate only the doctor source-name mapping.")
    args = parser.parse_args()
    seal, protocol = sealed_protocol(args.suite)
    mapping_override = (
        patch("continucare_v2.pilot.create_pilot_app", partial(create_pilot_app, doctor_source_names={}))
        if args.without_names else nullcontext()
    )
    with (
        mapping_override,
        TemporaryDirectory(prefix="doctor-evidence-independent-") as temp,
        sync_playwright() as playwright,
        playwright.chromium.launch() as chromium,
    ):
        cases = [
            replay_case(chromium, protocol, case, Path(temp) / f"{case['id']}.sqlite")
            for case in protocol["cases"]
        ]
        report = {
            "build": args.build,
            "suite": args.suite,
            "sealed_sha256": seal,
            "chromium": chromium.version,
            "cases": cases,
        }
        if args.without_names:
            report["doctor_source_names"] = "disabled"
    steps = [step for case in cases for step in case["steps"]]
    report["passed"] = sum(step["passed"] for step in steps)
    report["total"] = len(steps)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    for case in cases:
        print(case["id"], sum(step["passed"] for step in case["steps"]), "/", len(case["steps"]))
    print("Total", report["passed"], "/", report["total"])


if __name__ == "__main__":
    main()
