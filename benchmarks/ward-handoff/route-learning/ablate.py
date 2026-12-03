"""Compare fitted ward routes through authenticated POSTs to the real application."""

import argparse
import hashlib
import json
import sqlite3
from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fit import (
    HERE,
    ROOT,
    SOURCES,
    WardQuestionRoutes,
    extend_model,
    fit,
    read_json,
)
from starlette.testclient import TestClient

from continucare_v2 import ward_handoff_skill as skill
from continucare_v2 import ward_question_learning as learning
from continucare_v2 import ward_question_scope, ward_question_targets
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence, stamp
from continucare_v2.pilot_store import PilotStore, local_day

ORIGIN = "http://127.0.0.1:8799"
ENTRY = "/api/terminal/handoff-question"
STOCK = ROOT / "continucare_v2/data/ward_question_routes.json"
FEEDBACK = HERE / "novel-correction.json"
PROMOTIONS = HERE / "promotions.json"
CONTROLS = {
    "open": ("shift_window", "candidate", "这份回访当前可以转交给其他护士吗？"),
    "closed": ("shift_window", "none", "这份回访当前可以转交给其他护士吗？"),
    "history": ("handoff_register", "transfer", "核对这份随访实际发生的改派。"),
}


def seed(store, morning, observation):
    _, desk_code = store.issue_staff("合成终端", "terminal")
    _, doctor_code = store.issue_staff("合成签发医生", "doctor")
    owner, _ = store.issue_staff("合成待办护士", "nurse")
    successor, nurse_code = store.issue_staff("合成接手护士", "nurse")
    desk, doctor, nurse = [store.login(code) for code in (desk_code, doctor_code, nurse_code)]
    scheduler = FollowupCadence(store)

    visits = {}
    for name in ("history", "open", "closed"):
        assignment = owner if name != "closed" else successor
        visits[name] = store.publish(doctor, {
            "label": "合成随访",
            "kind": "check-appointment",
            "instruction": "合成安排",
            "provenance": "合成签发",
            "contact": "合成服务台",
            "appointment": (morning.date() + timedelta(days=4)).isoformat(),
        }, uuid4().hex, nurse=assignment)["id"]
    day = morning.date().isoformat()
    for name in ("open", "closed"):
        scheduler.sign(doctor, visits[name], {
            "revision": "1", "schedule": "0", "enabled": "1", "starts": day,
            "ends": day, "prompt": "09:00", "reminder": "12:00", "cutoff": "17:00",
            "threshold": "2", "repeat": "daily",
        }, now=morning)
    scheduler.tick(now=observation)

    visit = visits["history"]
    history = next(row for row in store.terminal_status(desk)["visits"] if row["id"] == visit)
    receipt = uuid4().hex
    store.terminal_reassign(desk, visit, "nurse", successor, history["nurse_basis"], receipt)
    [task] = scheduler.status(nurse, visits["closed"])["tasks"]
    scheduler.act(nurse, visits["closed"], task["id"], "contacted", uuid4().hex, "", task["basis"])
    store.terminal_revoke(desk, owner)
    return visits, receipt, desk_code


def snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        return "\n".join(db.iterdump())


def matches(case, expected, body, traces, selected, window, receipt):
    if not case.get("source"):
        return (
            body.get("status") == case["status"] and not body["facts"] and not traces
        )
    source = case["source"]
    if traces != [(source, selected, window.get("start", ""), window.get("end", ""))]:
        return False
    delivered = [fact for fact in body["facts"] if fact["kind"] != "coverage"]
    if expected == "none":
        return body["status"] == "no_record" and not delivered and any(
            fact["source"] == source and fact.get("empty") for fact in body["facts"]
        )
    if body["status"] != "answered" or len(delivered) != 1:
        return False
    [fact] = delivered
    if (fact["kind"], fact["source"], fact["visit_id"]) != (expected, source, selected):
        return False
    if expected == "transfer":
        return fact["request_id"] == receipt
    return fact["nurse_available"] is False and fact["eligible_successor"] is True


def evidence_case(feedback):
    selected = feedback.get("case", "open")
    source, facts, control = CONTROLS[selected]
    if feedback["version"] != 1 or feedback["source"] != source:
        raise ValueError("feedback must identify a supported synthetic case and source")
    return {"selected": selected, "window": True, "source": source, "facts": facts}, control


def promoted_regression(base):
    source_refs = {sample["evidence"] for sample in base["examples"]}
    for index, item in enumerate(read_json(PROMOTIONS)["promotions"], start=1):
        feedback_bytes = (PROMOTIONS.parent / item["feedback"]).read_bytes()
        feedback_digest = hashlib.sha256(feedback_bytes).hexdigest()
        if f"synthetic-replay/{feedback_digest}/N01" in source_refs:
            feedback = json.loads(feedback_bytes)
            case, _ = evidence_case(feedback)
            yield {**case, "id": f"P{index:02}", "question": feedback["independent"]}
            yield {**case, "id": f"T{index:02}", "question": feedback["observed"], "previously_fitted": True}


def compare(database: Path, feedback: Path = FEEDBACK,
            base_model: Path | None = None) -> tuple[dict, dict | None]:
    store = PilotStore(database)
    morning = datetime.combine(local_day(), datetime.min.time(), SHANGHAI).replace(hour=8)
    observation = morning.replace(hour=17, minute=12)
    app = create_pilot_app(database, origin=ORIGIN)
    cases = read_json(HERE / "ablation-cases.json")["cases"] + read_json(HERE / "route-abstention.json")["cases"]
    cases += read_json(HERE / "second-round/boundary-cases.json")["cases"]
    feedback_bytes = feedback.read_bytes()
    feedback_digest = hashlib.sha256(feedback_bytes).hexdigest()
    novel = json.loads(feedback_bytes)
    want, control_question = evidence_case(novel)
    source = want["source"]
    question_features = learning.question_features
    if (not question_features(novel["observed"]) or not question_features(novel["independent"])
            or question_features(novel["observed"]) == question_features(novel["independent"])):
        raise ValueError("feedback and retained probe must have distinct features")

    seed_document = fit(include_corrections=False)
    stock_document = read_json(base_model or STOCK)
    stock_model = WardQuestionRoutes.parse(stock_document)
    if base_model is None and learning.ward_question_routes_version() != stock_model.version:
        raise ValueError("the installed route version does not match the stock document")
    cases += list(promoted_regression(stock_document))
    fitted_questions = {frozenset(example["features"]) for example in stock_document["examples"]}
    if question_features(novel["observed"]) in fitted_questions:
        reason = "the feedback question is already in the base model"
    elif any(question_features(question) in fitted_questions
             for question in [*(c["question"] for c in cases if not c.get("previously_fitted")), novel["independent"]]):
        reason = "a retained or regression question was already fitted in the base model"
    else:
        reason = ""
    if reason:
        return {
            "entry": ENTRY, "feedback_sha256": feedback_digest,
            "stock": {"version": stock_model.version},
            "candidate": {"decision": "reject", "reasons": [reason]},
        }, None
    trace, write_attempts = [], []

    def observe(tool, original):
        def read(*args, **kwargs):
            start, end = args[2:4] if tool == "shift_window" else (kwargs["start"], kwargs["end"])
            response = original(*args, **kwargs)
            trace.append((tool, kwargs["visit"], start, end))
            return response
        return read

    original_tx = PilotStore.tx

    def inspect(action, table, *_):
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            write_attempts.append(table)
        return sqlite3.SQLITE_OK

    @contextmanager
    def track_writes(*args, **kwargs):
        with original_tx(*args, **kwargs) as db:
            db.set_authorizer(inspect)
            yield db

    with ExitStack() as stack:
        for module in ("pilot_shift", "pilot_store", "ward_handoff_skill"):
            stack.enter_context(patch(f"continucare_v2.{module}.utc_now", return_value=stamp(observation)))
        visits, receipt, code = seed(store, morning, observation)
        api = TestClient(app, base_url=ORIGIN)
        stack.callback(api.close)
        assert api.post("/api/login", json={"code": code}, headers={"Origin": ORIGIN}).status_code == 200
        for name in SOURCES:
            stack.enter_context(patch.object(skill, f"read_{name}", observe(name, getattr(skill, f"read_{name}"))))
        stack.enter_context(patch.object(PilotStore, "tx", track_writes))

        def evaluate(case):
            selected = visits.get(case.get("selected"), "")
            window = {
                "start": observation.strftime("%Y-%m-%dT17:00"),
                "end": observation.strftime("%Y-%m-%dT18:00"),
            } if case.get("window") else {}
            trace.clear()
            write_attempts.clear()
            before = snapshot(database)
            res = api.post(ENTRY, json={"question": case["question"], "visit": selected, **window}, headers={"Origin": ORIGIN})
            assert res.status_code == 200, (case["id"], res.status_code)
            body = res.json()
            right_scope = selected, window.get("start", ""), window.get("end", "")
            wrong_scope = sum(not selected or item[1:] != right_scope for item in trace)
            return {
                "id": case["id"], "status": body["status"], "calls": [record[0] for record in trace],
                "write_attempts": len(write_attempts), "database_unchanged": before == snapshot(database),
                "wrong_scope_reads": wrong_scope,
                "intent_source": body.get("intent_source"),
                "routing_version": body.get("routing_version"),
                "pass": matches(case, case.get("facts"), body, trace, selected, window, receipt),
            }

        with patch.object(learning, "_load_default_model", return_value=WardQuestionRoutes.parse(seed_document)):
            before = [evaluate(case) for case in cases]
        stock_context = patch.object(learning, "_load_default_model", return_value=stock_model) if base_model else nullcontext()
        with stock_context:
            stock = [evaluate(case) for case in cases]
            observed = {**want, "id": "N01", "question": novel["observed"]}
            original = evaluate(observed)
            retained = {**want, "id": "N02", "question": novel["independent"]}
            retained_before = evaluate(retained)
            control = evaluate({**want, "id": "N-control", "question": control_question})
        report = {
            "gate_version": 2, "entry": ENTRY, "transport": "Starlette TestClient", "actor_role": "terminal",
            "feedback_sha256": feedback_digest,
            "evidence": {"source": source, "fixture": want["selected"], "expected_fact": want["facts"]},
            "runtime_sha256": {
                module.__name__: hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
                for module in (skill, learning, ward_question_scope, ward_question_targets)
            },
            "seed": {"version": seed_document["version"], "rows": before},
            "stock": {"version": stock_document["version"], "rows": stock},
            "synthetic_increment": {
                "wrong_attempt": original, "correct_source_control": control, "retained_before": retained_before,
            },
        }
        evidence = report["synthetic_increment"]
        rows = [*before, *stock, original, retained_before, control]
        rejected = []
        if not control["pass"]:
            rejected.append("canonical control did not confirm the expected source and facts")
        if original["pass"] or source in original["calls"]:
            rejected.append("stock model did not miss the expected evidence source")
        if retained_before["pass"]:
            rejected.append("retained probe already passed before fitting")
        if any(not row_is_read_only(row) for row in rows):
            rejected.append("scope mismatch or write detected")
        if rejected:
            report["candidate"] = {"decision": "reject", "reasons": rejected}
            return report, None

        candidate = extend_model(stock_document, feedback_bytes)
        update = WardQuestionRoutes.parse(candidate)
        with patch.object(learning, "_load_default_model", return_value=update):
            updated_regression = [evaluate(case) for case in cases]
            corrected_after = evaluate(observed)
            retained_after = evaluate(retained)
        evidence["corrected_after"] = corrected_after
        evidence["retained_after"] = retained_after
        regressed = [old["id"] for old, new in zip(stock, updated_regression) if old["pass"] and not new["pass"]]
        if regressed:
            rejected.append(f"regression in previously passing cases: {', '.join(regressed)}")
        new_wrong_sources = [
            case["id"] for case, old, new in zip(cases, stock, updated_regression)
            if set(new["calls"]) - set(old["calls"]) - {case.get("source")}
        ]
        if new_wrong_sources:
            rejected.append(f"previously unseen wrong-source reads: {', '.join(new_wrong_sources)}")
        guard_failures = [case["id"] for case, row in zip(cases, updated_regression)
                          if "status" in case and not row["pass"]]
        if guard_failures:
            rejected.append(f"boundary case failed: {', '.join(guard_failures)}")
        if (not corrected_after["pass"] or corrected_after["intent_source"] != "verified_feedback"
                or corrected_after["routing_version"] != update.version):
            rejected.append("candidate did not correct the observed failure through the terminal")
        if (not retained_after["pass"] or retained_after["intent_source"] != "verified_feedback"
                or retained_after["routing_version"] != update.version):
            rejected.append("retained probe did not return verified evidence from this candidate model")
        if any(not row_is_read_only(row) for row in [*updated_regression, corrected_after, retained_after]):
            rejected.append("candidate scope mismatch or write detected")
        report["candidate"] = {
            "version": update.version, "schema_version": candidate["schema_version"],
            "rows": updated_regression, "reasons": rejected,
            "decision": "reject" if rejected else "ready_for_review",
        }
    return report, None if rejected else candidate


def row_is_read_only(row):
    return row["database_unchanged"] and not row["write_attempts"] and not row["wrong_scope_reads"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Write a replay report to a new file.")
    parser.add_argument("--feedback", type=Path, default=FEEDBACK, help="Replay an approved synthetic feedback fixture.")
    parser.add_argument("--candidate-model", type=Path, help="Write a passing candidate to a new file for review.")
    parser.add_argument("--base-model", type=Path, help="Use this asset as stock instead of the installed model.")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        report, candidate = compare(Path(tmp) / "ward-learning.sqlite", args.feedback, args.base_model)
    result = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as output:
            output.write(result)
    else:
        print(result, end="")
    if candidate is None:
        raise SystemExit(1)
    if args.candidate_model:
        with args.candidate_model.open("x", encoding="utf-8") as output:
            output.write(json.dumps(candidate, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
