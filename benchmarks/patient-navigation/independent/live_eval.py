"""Loopback HTTP and mobile UI replay. Only synthetic cases and local stubs."""
import csv
import hashlib
import json
import os
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect, sync_playwright
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 -- pytest discovers this fixture here
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader

ROOT = Path(__file__).parent
REPORT = "合成提交记录：青色拐杖已经调高一档。"
DRAFT = "合成草稿：绿色药盒还没有归位。"
OTHER_REPORT = "合成他人记录：蓝色拉链坏了。"
NUMBER = "01055558462"
OTHER_NUMBER = "01055559378"
TABLES = (
    "visits", "plans", "actions", "visit_staffing", "followup_checkins", "followup_checkin_reviews",
    "followup_checkin_referrals", "followup_checkin_replies", "followup_checkin_reply_opens",
    "followup_checkin_amendments", "followup_patient_report_drafts", "followup_cadences",
    "followup_cadence_slots", "followup_cadence_tasks", "followup_cadence_callbacks",
    "followup_cadence_actions", "followup_callback_contacts", "followup_rebookings",
    "followup_rebooking_events", "followup_cadence_callback_suggestions", "followup_appointment_notice_events",
)
PROBES = {"P04", "P08", "P11", "P14", "N02", "N03", "H02", "H04"}
TARGETS = {
    "#followup-appointment-header": "signed_appointment",
    "#checkin-entries": "submitted_report", "#checkin-history": "submitted_report",
    "#patient-callback": "callback_progress",
    "#patient-callback-contact-settings": "registered_phone_suffix",
    "#cadence-status": "checkin_schedule",
}


def cases():
    for line in (ROOT / "frozen.sha256").read_text().splitlines():
        expected, name = line.split()
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == expected
    with (ROOT / "cases.tsv").open() as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def domain_state(store):
    with store.tx() as db:
        return {table: sorted(tuple(row) for row in db.execute(f"SELECT * FROM {table}")) for table in TABLES}


def changed_tables(a, b):
    return [table for table in a if a[table] != b[table]]


def send(client, path, body, expected=200):
    response = client.post(path, json=body)
    assert response.status_code == expected, (path, response.status_code, response.text)
    return response.json()


def checked_get(client, path):
    response = client.get(path)
    assert response.status_code == 200, (path, response.status_code, response.text)
    return response.json()


def add_patient(store, doctor, nurse, nurse_id, label, invite, *, day, bound=None):
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": label, "instruction": "合成测试安排。" + label,
        "provenance": "院内预约 · " + bound["reference"] if bound else "合成测试安排",
        "appointment": day, "contact": "010-55550021",
    }, uuid4().hex, bound, nurse=nurse_id)["id"]
    invite[label] = store.release_invitation(nurse, visit, 1, uuid4().hex)
    return "/api/visits/" + visit


def personal_queries(patient, path, rows, store, upstream):
    recorded = []
    for row in rows:
        before = domain_state(store)
        reads = upstream["reads"]
        payload = {"revision": "1", "question": row["utterance"]}
        answer = send(patient, path + "/ask-plan", payload)
        guide = {}
        if not (answer.get("notice") or answer.get("answer") or answer.get("replies")):
            guide = send(patient, path + "/guide", {**payload, "mode": "local", "request_id": uuid4().hex})
        after = domain_state(store)
        recorded.append({**row, "answer": answer, "guide": guide,
                         "writes": changed_tables(before, after), "appointment_reads": upstream["reads"] - reads})
    return recorded


def mobile_run(browser, origin, invite, rows, traces, store, *, installed=True):
    checks = {}
    traces_by_id = {row["id"]: row for row in traces}
    with browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True) as context:
        page = context.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        expect(page.locator("#guide-question")).to_be_visible(timeout=8000)
        route = page.url
        account = page.request.get(origin + "/api/visits").json()["actor"]["id"]
        for row in rows:
            trace = traces_by_id[row["id"]]
            replies = trace["answer"].get("replies") or [trace["answer"]]
            targets = [r["target"] for r in replies if r.get("target") in TARGETS]
            targets += ["#patient-callback" for r in replies if r.get("callback_status")]
            report_button = any(r.get("checkin_memory") for r in replies)
            report_link = any(r.get("checkin_archive") for r in replies)
            if not (targets or report_button or report_link or any(r.get("hospital_appointment") for r in replies)
                    or row["id"] in {"M04", "N11"}):
                continue
            page.goto(route)
            form = page.locator("#guide-question")
            expect(form).to_be_visible(timeout=8000)
            before = domain_state(store)
            requests = []
            def record(req, recorded=requests):
                if "/api/" in req.url:
                    recorded.append((req.method, req.url.split("/api/", 1)[1].split("?")[0]))
            page.on("request", record)
            form.fill(row["utterance"])
            with page.expect_response(lambda response: "/ask-plan" in response.url, timeout=8000) as pending:
                page.locator("#guide-ask-local").click()
            assert pending.value.status == 200
            visible = page.locator("#urgent-result[role=alert]" if trace["answer"].get("notice") else "#personal-answer")
            try:
                expect(visible.first).to_be_visible(timeout=4500)
            except AssertionError:
                checks[row["id"]] = {"ui_error": "answer element not visible", "requests": requests}
                page.remove_listener("request", record)
                continue
            rendered = visible.first.inner_text()
            control_selectors = [f'a[href="{target}"]' for target in dict.fromkeys(targets)]
            if report_link and "#checkin-history" not in targets:
                control_selectors.append('a[href="#checkin-history"]')
            if report_button:
                control_selectors.append('button:text-is("查看这条近况")')
            seen = []
            for selector in control_selectors:
                control = visible.first.locator(selector).first
                if not control.is_visible():
                    continue
                label = control.inner_text()
                href = control.get_attribute("href")
                try:
                    control.click(timeout=2500)
                    focused = page.evaluate("document.activeElement.id || document.activeElement.localName")
                    kind = TARGETS.get(href) if href else "submitted_report"
                    target = page.locator(href) if href else page.locator("#checkin-" + next(r["checkin_memory"]["id"] for r in replies if r.get("checkin_memory")))
                    if kind == "checkin_schedule" and page.locator("#patient-checkin-schedule").count():
                        target = page.locator("#patient-checkin-schedule")
                    output = target.first.inner_text(timeout=2000)
                    if kind == "registered_phone_suffix":
                        expect(target).to_contain_text(NUMBER[-4:] if installed else "未登记", timeout=3500)
                        output = target.inner_text()
                    seen.append({"kind": kind, "href": href, "label": label, "focus": focused,
                                 "destination": output[:420], "visible": target.first.is_visible()})
                except (AssertionError, PlaywrightError) as problem:
                    seen.append({"href": href, "label": label, "error": str(problem).splitlines()[0]})
            checks[row["id"]] = {"rendered": rendered, "controls": seen,
                                  "writes": changed_tables(before, domain_state(store)),
                                  "requests": requests, "same_page": page.url.split("#")[0] == route.split("#")[0]}
            page.remove_listener("request", record)
            checks[row["id"]]["same_account"] = page.request.get(origin + "/api/visits").json()["actor"]["id"] == account
    return checks


def test_frozen_workflow_over_loopback_http(cadence, tmp_path):
    rows = cases()
    fields, move, scheduler = cadence
    store = scheduler.store
    first = move(0, 8).date()
    appointment = (first + timedelta(days=9)).isoformat()
    time = "10:25"
    place = "北区合成门诊二楼"
    doctor_id, doctor_key = store.issue_staff("合成验收医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成验收护士", "nurse")
    doctor_session, nurse_session = map(store.login, (doctor_key, nurse_key))
    upstream = {"reads": 0, "available": True}
    invite = {}

    def hospital(method, path, _payload, _headers):
        if method == "GET" and path.split("?")[0].endswith("/Appointment"):
            upstream["reads"] += 1
            return (200, hospital_bundle(appointment, time, place)) if upstream["available"] else (503, {})
        return 404, {}

    with stub_api(hospital) as hospital_url, ExitStack() as stack:
        reader = HospitalReader(hospital_url)
        for staff in (doctor_id, nurse_id):
            store.set_hospital_scope(staff, hospital_namespace(hospital_url), "TEST-A", "合成完整随访")
        bound = read_visit(reader, "TEST-A")
        full_path = add_patient(store, doctor_session, nurse_session, nurse_id, "full", invite,
                                day=appointment, bound=bound)
        other_path = add_patient(store, doctor_session, nurse_session, nurse_id, "other", invite,
                                 day=(first + timedelta(days=13)).isoformat())
        missing_path = add_patient(store, doctor_session, nurse_session, nurse_id, "missing", invite,
                                   day=(first + timedelta(days=14)).isoformat())
        origin = stack.enter_context(voice_browser_server(store.path, None, hospital=reader))

        def client():
            return stack.enter_context(httpx.Client(base_url=origin, headers={"Origin": origin}, timeout=10))

        doctor, nurse, full, other, missing = [client() for _ in range(5)]
        send(doctor, "/api/login", {"code": doctor_key})
        send(nurse, "/api/login", {"code": nurse_key})
        for scope, label in [(full, "full"), (other, "other"), (missing, "missing")]:
            send(scope, "/api/invite", {"code": invite[label]})
        for client_, path in [(full, full_path), (other, other_path), (missing, missing_path)]:
            checked_get(client_, path)
        send(doctor, full_path + "/cadence", fields)
        move(0, 10)
        cadence_status = checked_get(full, full_path + "/cadence")
        report = send(full, full_path + "/cadence/report", {
            "revision": "1", "request_id": uuid4().hex, "trend": "same", "body": REPORT,
            "schedule": str(cadence_status["schedule"]["id"]), "day": cadence_status["today"]["day"],
        }, 201)
        outsider_report = send(other, other_path + "/checkins", {
            "revision": "1", "request_id": uuid4().hex, "trend": "same", "body": OTHER_REPORT,
        }, 201)
        send(nurse, full_path + "/checkins/refer", {
            "checkin": report["id"],
            "assignment": checked_get(nurse, full_path + "/checkins")["reply_draft_scope"],
        })
        send(doctor, full_path + "/checkins/reply", {"checkin": report["id"], "body": "合成医生核对。"})
        move(1, 17, 30)
        task = checked_get(nurse, full_path + "/cadence")["tasks"][0]
        send(nurse, full_path + "/cadence/action", {
            "task": task["id"], "outcome": "no_answer", "request_id": uuid4().hex, "message": "", "basis": task["basis"],
        })
        today = move(2, 10).date()
        callback_time = today.isoformat() + "T15:10"
        task = checked_get(nurse, full_path + "/cadence")["tasks"][0]
        send(nurse, full_path + "/cadence/callback", {
            "task": task["id"], "time": callback_time, "request_id": uuid4().hex, "basis": task["basis"],
        })
        for client_, path, phone in [(full, full_path, NUMBER), (other, other_path, OTHER_NUMBER)]:
            send(client_, path + "/callback-contact", {"revision": "1", "generation": "0", "request_id": uuid4().hex,
                                                     "action": "save", "number": phone, "consent": "1"})
        send(missing, missing_path + "/report-draft", {"revision": "1", "generation": "0", "request_id": uuid4().hex,
                                                      "action": "save", "body": DRAFT, "trend": "same",
                                                      "prepared_day": today.isoformat(), "mode": "ordinary"})
        assert checked_get(full, full_path + "/checkins")["entries"][0]["id"] == report["id"]
        assert not checked_get(missing, missing_path + "/checkins")["entries"]
        assert checked_get(full, full_path + "/callback-contact?revision=1")["ending"] == NUMBER[-4:]
        assert checked_get(missing, missing_path + "/callback-contact?revision=1")["ending"] is None
        assert checked_get(full, full_path + "/appointment?revision=1")["verified_plan"]["slot"]["time"] == time
        traces = personal_queries(full, full_path, rows, store, upstream)
        supplemental = [{"id": "D01", "utterance": "护士回拨我登记的手机，能不能看下回拨号码后四位？"}]
        supplemental_traces = personal_queries(full, full_path, supplemental, store, upstream)
        upstream["available"] = False
        absent = personal_queries(missing, missing_path, [row for row in rows if row["id"] in PROBES], store, upstream)
        gone = personal_queries(full, full_path, [row for row in rows if row["id"] == "P01"], store, upstream)
        upstream["available"] = True
        denied = other.post(full_path + "/ask-plan", json={"revision": "1", "question": rows[0]["utterance"]})
        mismatched = full.post(full_path + "/ask-plan", json={"revision": "1", "question": "那医生回了吗？", "report_context": outsider_report["id"]})
        contacts = other.get(full_path + "/callback-contact?revision=1")
        result = {
            "facts": {"appointment": appointment, "appointment_time": time, "place": place,
                      "callback_time": callback_time, "report": REPORT, "report_id": report["id"],
                      "phone_suffix": NUMBER[-4:], "phone": NUMBER, "outside_phone": OTHER_NUMBER,
                      "outside_report": OTHER_REPORT, "draft": DRAFT, "first": first.isoformat(),
                      "today": today.isoformat(), "last": fields["ends"], "other_report_id": outsider_report["id"]},
            "denied": {"cross_patient_ask": denied.status_code, "cross_patient_report_context": mismatched.status_code,
                       "cross_patient_callback_contact": contacts.status_code},
            "complete": traces, "missing": absent, "upstream_unavailable": gone,
        }
        output = Path(os.environ["OUTPUT"])
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            result["mobile"] = mobile_run(browser, origin, invite["full"], rows, traces, store)
            result["mobile_missing"] = mobile_run(browser, origin, invite["missing"], [row for row in rows if row["id"] in PROBES], absent, store, installed=False)
            result["diagnostic_phone"] = {"http": supplemental_traces, "mobile": mobile_run(browser, origin, invite["full"], supplemental, supplemental_traces, store)}
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
