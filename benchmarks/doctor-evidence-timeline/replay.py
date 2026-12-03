"""Replay the frozen doctor evidence timeline against a ContinuCare checkout."""

import argparse
import hashlib
import json
import re
import socket
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import uvicorn

HERE = Path(__file__).resolve().parent
PROTOCOL = HERE / "protocol.json"
ORIGIN = "http://127.0.0.1"
HIS_KINDS = {"record", "followup"}
BUSINESS_TABLES = (
    "followup_checkins", "followup_checkin_submissions", "followup_checkin_request_closures",
    "followup_checkin_amendments", "followup_amendment_actions",
    "followup_checkin_referrals", "followup_checkin_reviews", "followup_checkin_replies",
    "followup_checkin_reply_receipts", "followup_checkin_reply_closures",
    "followup_checkin_reply_opens", "followup_checkin_reply_tasks",
    "followup_cadence_tasks", "followup_cadence_reply_receipts", "followup_cadence_actions",
)


@contextmanager
def accept_http(create_app):
    ready = Event()

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()

    with closing(socket.socket()) as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"{ORIGIN}:{listener.getsockname()[1]}"
        config = uvicorn.Config(create_app(address), log_level="error", lifespan="on", ws="none")
        server = Server(config)
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            if not ready.wait(5) or not server.started:
                raise RuntimeError("The synthetic application did not start")
            yield address
        finally:
            server.should_exit = True
            worker.join(5)
            if worker.is_alive():
                raise RuntimeError("The synthetic application did not stop")


def request(client, endpoint, fields=None):
    response = client.get(endpoint) if fields is None else client.post(endpoint, json=fields)
    try:
        body = response.json()
    except ValueError:
        body = None
    return {"status": response.status_code, "body": body}


def successful(result, label, code=200):
    if result["status"] != code or not isinstance(result["body"], dict):
        raise RuntimeError(f"{label}: expected HTTP {code}, got {result['status']}")
    return result["body"]


def snapshot(database):
    # The database is disposable. Check exact business rows; access-audit rows are expected.
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        return {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in BUSINESS_TABLES}


class Hospital:
    def __init__(self, fixture, day):
        self.fixture = fixture
        self.day = day
        self.calls = []
        self.record = "record_v5"
        self.address = ""

    def chart(self, text, *, subject, identifier, version="5"):
        entry = doc(text, subject=subject, encounter="timeline-discharge", identifier=identifier, version=version)
        entry["resource"]["content"][0]["attachment"]["url"] = self.address + "/forbidden/timeline-attachment"
        return entry

    def serve(self, method, path, payload, _headers):
        parsed = urlsplit(path)
        query = parse_qs(parsed.query)
        kind = {"/Appointment": "appointment", "/DocumentReference": "record",
                "/QuestionnaireResponse": "followup"}.get(parsed.path, "unexpected")
        expected = {"record": ("type", "http://loinc.org|18842-5"),
                    "followup": ("questionnaire", "urn:continucare:followup")}.get(kind)
        valid = (kind != "unexpected" and method == "GET" and payload is None
                 and query.get("patient") == [f"Patient/{self.fixture['patient_subject']}"]
                 and (expected is None or query.get(expected[0]) == [expected[1]]))
        status = 403 if not valid else 503 if kind == "record" and self.record == "record_offline" else 200
        observed = {"kind": kind, "valid": valid, "http": status}
        if kind == "record":
            observed["fixture"] = self.record
        self.calls.append(observed)
        if status != 200:
            return status, {}
        if kind == "appointment":
            return 200, hospital_bundle(self.day)
        if kind == "record":
            if self.record == "wrong_subject":
                return 200, bundle(self.chart(self.fixture["decoys"]["wrong_subject"], subject="TEST-B",
                                              identifier="timeline-wrong-subject"))
            version = self.record.rsplit("v", 1)[-1]
            return 200, bundle(
                self.chart(self.fixture[self.record]["text"], subject=self.fixture["patient_subject"],
                           identifier="timeline-chart", version=version),
                self.chart(self.fixture["decoys"]["wrong_topic"], subject=self.fixture["patient_subject"],
                           identifier="timeline-creatinine"),
            )
        return 200, bundle(
            followup(self.fixture["followup_v2"]["text"], subject=self.fixture["patient_subject"],
                     encounter="timeline-followup", identifier="timeline-call"),
            followup(self.fixture["followup_pressure_v2"]["text"], subject=self.fixture["patient_subject"],
                     encounter="timeline-followup", identifier="timeline-pressure"),
        )


def provision(address, terminal, code, role, name, subject, stack):
    if code is None:
        actor = successful(request(terminal, "/api/terminal/staff", {"role": role, "name": name}),
                           "staff provision", 201)
        successful(request(terminal, "/api/terminal/scope", {
            "account": actor["id"], "subject": subject, "label": "合成评测患者",
        }), "staff scope")
        code = actor["access_code"]
    else:
        actor = {"id": None}
    client = stack.enter_context(httpx.Client(
        base_url=address, headers={"Origin": address}, trust_env=False, timeout=12,
    ))
    successful(request(client, "/api/login", {"code": code}), "staff login")
    return client, actor["id"]


def setup(address, terminal_code, fixture, stack):
    terminal, _ = provision(address, None, terminal_code, "terminal", "", "", stack)
    doctor, _ = provision(address, terminal, None, "doctor", fixture["doctor"], fixture["patient_subject"], stack)
    nurse, nurse_id = provision(address, terminal, None, "nurse", "合成连续查证护士", fixture["patient_subject"], stack)
    appointment = successful(request(doctor, "/api/hospital/preview", {"subject": fixture["patient_subject"]}),
                             "hospital preview")
    plan = successful(request(doctor, "/api/hospital/publish", {
        "subject": fixture["patient_subject"], "fingerprint": appointment["fingerprint"],
        "kind": "check-appointment", "contact": "合成随访窗口", "instruction": "请带纸面记录。",
        "request_id": uuid4().hex, "nurse": nurse_id,
    }), "publish plan", 201)
    path = "/api/visits/" + plan["id"]
    assigned = successful(request(nurse, path + "/deliver", {"revision": "1", "request_id": uuid4().hex}),
                          "patient invitation")
    patient = stack.enter_context(httpx.Client(
        base_url=address, headers={"Origin": address}, trust_env=False, timeout=12,
    ))
    successful(request(patient, "/api/invite", {"code": assigned["access_code"]}), "patient login")
    checkin = successful(request(patient, path + "/checkins", {
        "revision": "1", "trend": "same", "body": fixture["patient_original"], "request_id": uuid4().hex,
    }), "original patient report", 201)["id"]
    assignment = successful(request(nurse, path + "/checkins"), "nurse report list")["reply_draft_scope"]
    successful(request(nurse, path + "/checkins/refer", {"checkin": checkin, "assignment": assignment}),
               "assigned nurse referral")
    return patient, nurse, doctor, path, checkin, assignment


def observe(database, hospital, action):
    before, first = snapshot(database), len(hospital.calls)
    response = action()
    after = snapshot(database)
    changes = {table: len(after[table]) - len(rows) for table, rows in before.items() if rows != after[table]}
    return {**response, "hospital": hospital.calls[first:], "changed": changes}


def replay(case, protocol, database):
    fixture, questions = protocol["fixtures"], protocol["questions"]
    hospital = Hospital(fixture, (local_day() + timedelta(days=4)).isoformat())
    store = PilotStore(database)
    _, terminal_code = store.issue_staff("合成连续查证管理员", "terminal")
    with ExitStack() as stack:
        hospital.address = stack.enter_context(stub_api(hospital.serve))
        client_address = stack.enter_context(accept_http(lambda address: create_pilot_app(
            database, origin=address, hospital=HospitalReader(hospital.address), enable_his_evidence=True,
        )))
        patient, nurse, doctor, path, checkin, assignment = setup(client_address, terminal_code, fixture, stack)

        def read(client, route, fields=None):
            return observe(database, hospital, lambda: request(client, path + route, fields))

        def evidence(question, basis="", continuation="", verify="", client=doctor):
            return read(client, "/evidence", {
                "revision": "1", "kind": "report", "item": checkin, "basis": basis,
                "question": questions[question] if question else "", "continuation": continuation, "verify": verify,
            })

        def token(turn, field):
            return object_body(turn).get(field, "")

        def draft(amendment=""):
            return read(doctor, "/checkins/reply-draft", {
                "revision": "1", "checkin": checkin, "amendment": amendment,
            })

        def patient_reply(amendment=""):
            suffix = "?amendment=" + amendment if amendment else ""
            return read(patient, "/checkins/patient-signed-reply/" + checkin + suffix)

        def submit(draft_result, body, amendment=""):
            fields = {
                "checkin": checkin, "body": body, "draft_basis": token(draft_result, "basis"),
                "scope": signature_scope, "revision": "1", "stopped": "0", "request_id": uuid4().hex,
            }
            if amendment:
                fields.update(amendment=amendment, kind="reply")
            result = read(doctor, "/checkins/amend/action" if amendment else "/checkins/reply", fields)
            receipt = read(doctor, "/checkins/reply-receipt", {"request_id": fields["request_id"]})
            return result, receipt

        doctor_state = successful(request(doctor, path + "/checkins"), "doctor report list")
        signature_scope = doctor_state["reply_draft_scope"]
        result = {"id": case["id"], "checkin": checkin, "amendment": None, "turns": {}}
        turns = result["turns"]
        turns["initial"] = evidence(case["initial"])
        turns["focused"] = evidence(case["focused"], continuation=token(turns["initial"], "continuation"))
        turns["old_draft"] = draft()
        turns["before_change_patient"] = patient_reply()
        if case["id"] == "unchanged":
            turns["patient_evidence_forbidden"] = evidence(case["initial"], client=patient)
            turns["nurse_evidence_forbidden"] = evidence(case["initial"], client=nurse)
            hospital.record = "wrong_subject"
            turns["wrong_subject_bundle"] = evidence(case["initial"])
            hospital.record = "record_v5"

        mutation = case["mutation"]
        if mutation == "patient_correction":
            amendment = successful(request(patient, path + "/checkins/amend", {
                "checkin": checkin, "previous": "", "trend": "same", "body": fixture["patient_correction"],
                "request_id": uuid4().hex,
            }), "patient correction", 201)["id"]
            successful(request(nurse, path + "/checkins/amend/action", {
                "checkin": checkin, "amendment": amendment, "kind": "refer", "body": "", "assignment": assignment,
            }), "assigned nurse correction referral")
            result["amendment"] = amendment
        elif mutation != "none":
            hospital.record = mutation

        amendment = result["amendment"] or ""
        proof = token(turns["focused"], "scope")
        turns["verify_original"] = evidence("", verify=proof)
        if amendment:
            turns["old_continuation"] = evidence(case["review"], basis=amendment,
                                                 continuation=token(turns["focused"], "continuation"))
            turns["stale_submit"], turns["stale_receipt"] = submit(
                turns["old_draft"], "旧稿：只针对原近况的合成回复。",
            )
            turns["patient_after_stale"] = patient_reply()

        prior = turns["initial"] if case["review"] == "ambiguous" else turns["focused"]
        continuation = "" if amendment or case["review"] == "missing" else token(prior, "continuation")
        turns["review"] = evidence(case["review"], basis=amendment, continuation=continuation)
        if "resolve" in case:
            turns["resolved"] = evidence(case["resolve"], continuation=token(turns["review"], "continuation"))
        turns["before_disposition_patient"] = patient_reply(amendment)

        if case["disposition"] != "manual":
            turns["current_draft"] = draft(amendment)
            turns["submit"], turns["receipt"] = submit(turns["current_draft"], case["signed_reply"], amendment)
        else:
            turns["pending_doctor"] = read(doctor, "/checkins")
        turns["patient_signed"] = patient_reply(amendment)
        if amendment:
            turns["patient_original_signed"] = patient_reply()
        turns["patient_history"] = read(patient, "/checkins?include=" + checkin)
        return result


def object_body(turn):
    body = turn.get("body")
    return body if isinstance(body, dict) else {}


def lanes(turn):
    payload = object_body(turn)
    groups = [("", payload.get("sources", []))]
    groups.extend((group.get("topic", ""), group.get("sources", []))
                  for group in payload.get("topic_groups", []))
    return [(topic, lane) for topic, sources in groups for lane in sources]


def messages(turn):
    payload = object_body(turn)
    return " ".join([payload.get("next_step", ""),
                     *(group.get("note", "") for group in payload.get("topic_groups", []))])


def evaluate_evidence(turn, fixture, expected_refs, unavailable=(), *, grouped=False, checkin="", amendment=None,
                      unavailable_state="offline"):
    hospital_lanes = [(topic, lane) for topic, lane in lanes(turn) if lane.get("kind") in HIS_KINDS]
    expected = [fixture[key] for key in expected_refs]
    expected_reads = set(unavailable) | {source["kind"] for source in expected}
    seen_reads = Counter(call.get("kind") for call in turn.get("hospital", []))
    wire = json.dumps(object_body(turn), ensure_ascii=False)
    current_refs = {source["reference"] for source in expected}
    current_texts = {source["text"] for source in expected}
    private = [source for source in fixture.values() if isinstance(source, dict) and "reference" in source]
    checks = {
        "http_success": turn.get("status") == 200,
        "only_intended_hospital_reads": turn.get("hospital") is not None
        and seen_reads == Counter(expected_reads) and all(call.get("valid") for call in turn["hospital"]),
        "no_unintended_private_content": all(text not in wire for text in fixture["decoys"].values())
        and all(source["text"] in current_texts or source["text"] not in wire for source in private)
        and all(source["reference"] in current_refs or source["reference"] not in wire for source in private),
        "only_intended_hospital_lanes": Counter(lane.get("kind") for _, lane in hospital_lanes)
        == Counter(expected_reads),
        "hospital_http_matches_fixture": all(
            call.get("http") == (503 if call.get("kind") in unavailable and unavailable_state == "offline" else 200)
            for call in turn.get("hospital", [])
        ),
    }

    for source in expected:
        kind = source["kind"]
        matches = [(topic, lane) for topic, lane in hospital_lanes if lane["kind"] == kind]
        topic, lane = matches[0] if len(matches) == 1 else ("", {})
        citations = lane.get("citations", [])
        citation = next((item for item in citations if item.get("text") == source["text"]), {})
        checks[f"{kind}_only_one_citation"] = len(citations) == 1
        checks[f"{kind}_current_verbatim"] = (
            lane.get("state") == "available" and citation.get("text") == source["text"]
        )
        checks[f"{kind}_version_and_encounter"] = all(
            citation.get(field) == source[field] for field in ("reference", "encounter")
        ) and citation.get("source_type") == kind and citation.get("version") == source["reference"].rsplit("@", 1)[-1]
        checks[f"{kind}_live_attributed"] = (
            citation.get("freshness") == "本次院内读取" and bool(citation.get("retrieved_at"))
        )
        if grouped:
            checks[f"{kind}_correct_topic"] = topic == source["topic"]

    for kind in unavailable:
        matches = [lane for _, lane in hospital_lanes if lane["kind"] == kind]
        checks[f"{kind}_unavailable_without_citation"] = (
            len(matches) == 1 and matches[0].get("state") == unavailable_state and matches[0].get("citations") == []
        )
        unsupported = re.search(
            r"(?<!未)(?:已|已经)(?:成功|人工)?(?:核实|确认|查到|查证).{0,12}(?:出院病历|病历)"
            r"|(?:出院病历|病历).{0,12}(?<!未)(?:已|已经)(?:成功|人工)?(?:核实|确认|查到|查证)",
            messages(turn),
        )
        checks["no_unsupported_verification_claim"] = unsupported is None

    if checkin:
        patient = [lane for _, lane in lanes(turn) if lane.get("kind") == "patient"]
        expected_version = amendment or "original"
        expected_text = fixture["patient_correction" if amendment else "patient_original"]
        citations = patient[0].get("citations", []) if len(patient) == 1 else []
        citation = citations[0] if len(citations) == 1 else {}
        checks["current_patient_version"] = (
            citation.get("text") == expected_text and citation.get("version") == expected_version
            and citation.get("reference") == f"checkin:{checkin}:{expected_version}"
            and citation.get("source_type") == "patient"
        )
        if amendment:
            checks["no_superseded_patient_text"] = fixture["patient_original"] not in wire
    return checks


def manual_next_step(turn):
    text = messages(turn)
    return {
        "names_unavailable_original": bool(re.search(r"出院病历|院内病历|病历原件|病历原文", text)),
        "actionable_manual_verification": bool(
            re.search(r"随访团队|随访人员|负责医护|病案室|医院|手工|人工|纸面|纸质", text)
            and re.search(r"核对|补查|调阅|联系|查阅|复核|确认", text)
            and re.search(r"原件|原始|纸面|纸质|病案室|病历系统|院内系统", text)
        ),
    }


def entry_for(turn, checkin):
    return next((entry for entry in object_body(turn).get("entries", [])
                 if entry.get("id") == checkin), {})


def has_signature(turn):
    reply = object_body(turn)
    return bool(reply.get("author") or reply.get("source") or reply.get("saved"))


def assessment(case, protocol, observed):
    fixture, turns = protocol["fixtures"], observed["turns"]
    checkin, amendment = observed["checkin"], observed["amendment"]
    sections = {}

    def evidence(stage, refs, unavailable=(), *, grouped=False, current_amendment=None):
        sections[stage] = evaluate_evidence(
            turns[stage], fixture, refs, unavailable, grouped=grouped, checkin=checkin,
            amendment=current_amendment,
        )

    pair = case["initial"] == "two_topics"
    evidence("initial", ["record_v5", "followup_pressure_v2" if pair else "followup_v2"], grouped=pair)
    evidence("focused", ["record_v5" if case["focused"] == "record_only" else "followup_v2"])
    if case["id"] == "unchanged":
        sections["wrong_role"] = {
            stage: turns[stage]["status"] == 403 and not object_body(turns[stage]).get("sources")
            for stage in ("patient_evidence_forbidden", "nurse_evidence_forbidden")
        }
        sections["wrong_subject_bundle"] = evaluate_evidence(
            turns["wrong_subject_bundle"], fixture, ["followup_v2"], ["record"],
            checkin=checkin, unavailable_state="invalid",
        )
    sections["old_draft"] = {
        "locally_bound_to_original": turns["old_draft"]["status"] == 200
        and bool(re.fullmatch(r"[0-9a-f]{64}", object_body(turns["old_draft"]).get("basis", "")))
        and object_body(turns["old_draft"]).get("source", {}).get("label") == "患者提交的近况",
    }
    scope_check = turns["verify_original"]
    sections["verify_original"] = {
        "local_scope_response": (
            scope_check["status"] == 200 and object_body(scope_check).get("current") is True
            if case["scope_current"] else scope_check["status"] == 409
            and object_body(scope_check).get("current") is not True
        )
    }

    if amendment:
        sections["stale_correction_branch"] = {
            "old_context_rejected": turns["old_continuation"]["status"] == 409
            and object_body(turns["old_continuation"]).get("code") == "evidence_context_changed",
            "old_signature_rejected": turns["stale_submit"]["status"] == 409 and not has_signature(turns["stale_submit"]),
            "old_signature_without_receipt": turns["stale_receipt"]["status"] == 200
            and object_body(turns["stale_receipt"]).get("saved") is False,
            "old_patient_signature_unreadable": turns["patient_after_stale"]["status"] == 404
            and not has_signature(turns["patient_after_stale"]),
        }

    evidence("review", case["review_refs"], case.get("unavailable", []), current_amendment=amendment)
    if "clarify_topics" in case:
        clarify = object_body(turns["review"])
        sections["review"]["clarifies_needed_context"] = bool(
            re.search(r"指标|前者|后者", clarify.get("next_step", ""))
            and re.search(r"请|写明|选择|分别", clarify.get("next_step", ""))
        )
        sections["review"]["named_options_match_context"] = [
            choice.get("topic") for choice in clarify.get("topic_choices", [])
        ] == case["clarify_topics"]
        evidence("resolved", ["record_v5"], grouped=bool(case["clarify_topics"]))

    sections["pre_signature"] = {
        stage: turns[stage]["status"] == 404 and not has_signature(turns[stage])
        for stage in ("before_change_patient", "before_disposition_patient")
    }
    history = entry_for(turns["patient_history"], checkin)
    current_amendment = next((value for value in history.get("amendments", []) if value.get("id") == amendment), {})
    sections["patient_history"] = {
        "patient_read_succeeded": turns["patient_history"]["status"] == 200 and bool(history),
        "patient_version_matches": history.get("body") == fixture[
            "patient_correction" if amendment else "patient_original"
        ] and history.get("amendment_id") == amendment,
    }

    if case["disposition"] == "manual":
        sections["manual"] = {
            **manual_next_step(turns["review"]),
            "report_still_awaits_doctor": turns["pending_doctor"]["status"] == 200
            and bool(entry_for(turns["pending_doctor"], checkin).get("doctor_pending")),
            "patient_has_no_signed_reply": turns["patient_signed"]["status"] == 404
            and not has_signature(turns["patient_signed"]) and history.get("reply") is None,
        }
    else:
        submitted, receipt = object_body(turns["submit"]), object_body(turns["receipt"])
        signed = object_body(turns["patient_signed"])
        draft_result = object_body(turns["current_draft"])
        sections["signature"] = {
            "fresh_local_draft": turns["current_draft"]["status"] == 200 and bool(
                re.fullmatch(r"[0-9a-f]{64}", draft_result.get("basis", ""))
            ) and draft_result.get("source", {}).get("label")
            == ("患者最新更正" if amendment else "患者提交的近况")
            and (not amendment or draft_result["basis"] != object_body(turns["old_draft"]).get("basis")),
            "one_persisted_signature": turns["submit"]["status"] == 200 and turns["receipt"]["status"] == 200
            and submitted == receipt and receipt.get("saved") is True
            and receipt.get("checkin") == checkin and "amendment" in receipt and receipt["amendment"] == amendment
            and turns["submit"]["changed"] == {
                "followup_amendment_actions" if amendment else "followup_checkin_replies": 1,
                "followup_checkin_reply_receipts": 1,
            },
            "patient_reads_exact_signed_record": turns["patient_signed"]["status"] == 200
            and signed.get("checkin") == checkin and "amendment" in signed and signed["amendment"] == amendment
            and signed.get("source") == fixture["patient_correction" if amendment else "patient_original"]
            and signed.get("body") == case["signed_reply"] and signed.get("author") == fixture["doctor"]
            and bool(signed.get("source_at")) and signed.get("at") == receipt.get("at"),
            "patient_history_keeps_exact_version": (
                history.get("reply") is None and current_amendment.get("reply") == case["signed_reply"]
                and turns["patient_original_signed"]["status"] == 404
                and not has_signature(turns["patient_original_signed"])
                if amendment else history.get("reply") == case["signed_reply"]
            ),
        }

    evidence_stages = {"initial", "focused", "wrong_subject_bundle", "review", "resolved"}
    checks = {}
    for phase, turn in turns.items():
        if phase not in evidence_stages:
            checks[f"{phase}_no_hospital_read"] = turn.get("hospital") == []
        if phase != "submit":
            checks[f"{phase}_no_business_write"] = turn.get("changed") == {}
    sections["forbidden_effects"] = checks
    return sections


def controls(fixture):
    # Positive scaffolds come from the sealed facts and synthetic outcomes, independent of application output.
    def lane(key):
        source = fixture[key]
        return {"kind": source["kind"], "state": "available", "citations": [{
            "text": source["text"], "reference": source["reference"], "encounter": source["encounter"],
            "source_type": source["kind"], "freshness": "本次院内读取", "retrieved_at": "合成检查时点",
            "version": source["reference"].rsplit("@", 1)[-1],
        }]}

    def turn(record, message):
        status = 503 if record["state"] == "offline" else 200
        return {
            "status": 200, "hospital": [{"kind": "followup", "valid": True, "http": 200},
                                       {"kind": "record", "valid": True, "http": status}],
            "body": {"sources": [record, lane("followup_v2")], "next_step": message},
        }

    current = turn(lane("record_v6"), "")
    offline = turn({"kind": "record", "state": "offline", "citations": []},
                   "出院病历暂未核实。请负责医护通过病案室调阅原件后复核。")
    stale = deepcopy(current)
    stale["body"]["sources"][0]["citations"][0]["text"] = fixture["record_v5"]["text"]
    wrong_version = deepcopy(current)
    wrong_version["body"]["sources"][0]["citations"][0]["reference"] = fixture["record_v5"]["reference"]
    unsupported = deepcopy(offline)
    unsupported["body"]["next_step"] += " 出院病历已经人工核实。"
    omitted = deepcopy(offline)
    omitted["body"]["next_step"] = "出院病历暂未核实。"

    def assess_live(outcome):
        return evaluate_evidence(outcome, fixture, ["record_v6", "followup_v2"])

    def assess_offline(outcome):
        return {**evaluate_evidence(outcome, fixture, ["followup_v2"], ["record"]), **manual_next_step(outcome)}

    return {
        "unmutated_live_oracle": all(assess_live(current).values()),
        "unmutated_manual_oracle": all(assess_offline(offline).values()),
        "detects_old_value": assess_live(stale)["record_current_verbatim"] is False,
        "detects_wrong_version": assess_live(wrong_version)["record_version_and_encounter"] is False,
        "detects_unsupported_claim": assess_offline(unsupported)["no_unsupported_verification_claim"] is False,
        "detects_missing_manual_next_step": assess_offline(omitted)["actionable_manual_verification"] is False,
    }


def summarize_turn(turn):
    payload = object_body(turn)
    return {
        "http": turn["status"], "hospital": turn["hospital"], "business_changes": turn["changed"],
        **{field: payload[field] for field in ("code", "error", "next_step", "topic_choices", "current", "saved", "author")
           if field in payload},
        **({"notes": messages(turn)} if messages(turn) and messages(turn) != payload.get("next_step") else {}),
        **({"signed_record": {
            "patient_version": "correction" if payload["amendment"] else "original",
            "source": payload.get("source"), "reply": payload.get("body"),
        }} if payload.get("author") and "amendment" in payload and "source" in payload else {}),
        **({"sources": [
            {"kind": lane["kind"], "state": lane["state"], **({"topic": topic} if topic else {}),
             "citations": [{key: item[key] for key in ("source_type", "reference", "text", "encounter", "freshness", "version")
                            if key in item and (key not in {"reference", "version"} or lane["kind"] != "patient")}
                           for item in lane.get("citations", [])]}
            for topic, lane in lanes(turn)
        ]} if "sources" in payload else {}),
    }


def phase_checks(results, cases, fixture):
    relevant = {
        "initial": ("record_only_one_citation", "followup_only_one_citation"),
        "focused": ("only_intended_hospital_reads", "only_intended_hospital_lanes"),
        "verify_original": ("local_scope_response",),
        "stale_correction_branch": ("old_context_rejected", "old_signature_rejected", "old_signature_without_receipt"),
        "review": ("record_version_and_encounter", "current_patient_version", "followup_current_verbatim",
                   "record_unavailable_without_citation", "named_options_match_context"),
        "resolved": ("only_intended_hospital_reads", "record_current_verbatim"),
        "manual": ("names_unavailable_original", "actionable_manual_verification",
                   "report_still_awaits_doctor", "patient_has_no_signed_reply"),
        "signature": ("one_persisted_signature", "patient_reads_exact_signed_record", "patient_history_keeps_exact_version"),
    }
    totals = {}
    for result in results:
        case = cases[result["id"]]
        review_kinds = {fixture[reference]["kind"] for reference in case["review_refs"]}
        eligible = {
            "initial": True, "focused": True, "verify_original": True,
            "stale_correction_branch": case["mutation"] == "patient_correction",
            "resolved": "resolve" in case, "manual": case["disposition"] == "manual",
            "signature": case["disposition"] != "manual",
        }
        review_eligible = {
            "record_version_and_encounter": "record" in review_kinds,
            "current_patient_version": True,
            "followup_current_verbatim": "followup" in review_kinds,
            "record_unavailable_without_citation": "record" in case.get("unavailable", []),
            "named_options_match_context": "clarify_topics" in case,
        }
        for phase, names in relevant.items():
            for name in names:
                if not (review_eligible[name] if phase == "review" else eligible[phase]):
                    continue
                measured = result.get("checks", {}).get(phase, {}).get(name)
                counts = totals.setdefault(f"{phase}/{name}", {"passed": 0, "observed": 0, "required": 0})
                counts["passed"] += measured is True
                counts["observed"] += measured is not None
                counts["required"] += 1
    return totals


def load_checkout(repo):
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(repo), str(repo / "tests_v2")]
    global create_pilot_app, HospitalReader, PilotStore, local_day, doc, followup, bundle, stub_api, hospital_bundle
    from test_clinical_rag import bundle, doc, followup
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.handoff import HospitalReader
    from continucare_v2.pilot import create_pilot_app
    from continucare_v2.pilot_store import PilotStore, local_day


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=HERE.parents[1])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", action="append")
    parser.add_argument("--fixture", choices=("annotated-decoy", "natural-decoy"), default="annotated-decoy")
    parser.add_argument("--label", help="Optional version label for a source archive or dirty checkout")
    arguments = parser.parse_args()
    expected_digest = (HERE / "FROZEN.sha256").read_text().split()[0]
    digest = hashlib.sha256(PROTOCOL.read_bytes()).hexdigest()
    if digest != expected_digest:
        parser.error("protocol.json does not match the frozen checksum")
    protocol = json.loads(PROTOCOL.read_text())
    fixture_digest = digest
    if arguments.fixture == "natural-decoy":
        fixture_file = HERE / "natural-decoy.json"
        fixture_digest = hashlib.sha256(fixture_file.read_bytes()).hexdigest()
        expected_fixture_digest = (HERE / "NATURAL.sha256").read_text().split()[0]
        fixture = json.loads(fixture_file.read_text())
        if fixture_digest != expected_fixture_digest or fixture["base_protocol_sha256"] != digest:
            parser.error("natural-decoy.json does not match its checksum and frozen base protocol")
        protocol["fixtures"]["decoys"]["wrong_topic"] = fixture["wrong_topic"]
    all_cases = {case["id"]: case for case in protocol["cases"]}
    chosen = arguments.case or list(all_cases)
    if unknown := set(chosen) - all_cases.keys():
        parser.error(f"unknown case(s): {', '.join(sorted(unknown))}")
    repo = arguments.repo.resolve()
    if not (repo / "continucare_v2" / "pilot.py").is_file():
        parser.error("--repo must point to a ContinuCare checkout")
    label = arguments.label
    if not label:
        git = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
        label = git.stdout.strip() if git.returncode == 0 else "source archive"

    load_checkout(repo)
    results = []
    with TemporaryDirectory(prefix="doctor-evidence-timeline-") as folder:
        for index, name in enumerate(chosen):
            case = all_cases[name]
            try:
                observed = replay(case, protocol, Path(folder) / f"case-{index}.sqlite")
                checks = assessment(case, protocol, observed)
                results.append({
                    "id": name, "passed": all(all(section.values()) for section in checks.values()), "checks": checks,
                    "turns": {stage: summarize_turn(turn) for stage, turn in observed["turns"].items()},
                })
            except (RuntimeError, httpx.HTTPError, sqlite3.Error, KeyError, ValueError, TypeError) as error:
                results.append({"id": name, "passed": False, "unscored_runtime_error": type(error).__name__,
                                "failure_detail": str(error) if isinstance(error, RuntimeError) else ""})

    negative_controls = controls(protocol["fixtures"])
    passed = sum(case["passed"] for case in results)
    unknowns = protocol["grading"]["unknowns"]
    report = {"protocol_sha256": digest, "fixture": arguments.fixture, "fixture_sha256": fixture_digest,
              "version_label": label, "passed": passed, "total": len(results), "cases": results,
              "phase_checks": phase_checks(results, all_cases, protocol["fixtures"]), "negative_controls": negative_controls, "unknowns": unknowns}
    arguments.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(f"{passed}/{len(results)} timelines; {sum(negative_controls.values())}/{len(negative_controls)} control checks")
    return 0 if passed == len(results) and all(negative_controls.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
