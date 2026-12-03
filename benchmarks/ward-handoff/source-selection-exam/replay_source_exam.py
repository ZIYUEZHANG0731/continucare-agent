"""Run the separately sealed source-selection exam against a frozen candidate checkout."""

import argparse
import hashlib
import importlib
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

HERE = Path(__file__).resolve().parent
SEALED_SHA = "f6bc633901c3b67be0d21960deda18af9515f33eb0dcc47a31e50a7b1f41d53b"
SHIFT_ROUTE = "/api/terminal/shift-window"
TERMINAL_LABEL = "合成来源核对医院终端"
SUPPORTING_NURSE = "合成核对备岗护士"


def read_exam(directory):
    content = (directory / "frozen-exam.json").read_bytes()
    receipt = json.loads((directory / "seal-receipt.json").read_bytes())
    if hashlib.sha256(content).hexdigest() != SEALED_SHA or receipt["sha256"] != SEALED_SHA:
        raise ValueError("Independent exam seal does not match")
    return json.loads(content), receipt


def write_report(path, payload):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def at(exam, hhmm):
    return datetime.fromisoformat(f"{exam['date']}T{hhmm}:00+08:00")


def terminal_code(support, fixtures):
    return support.runtime_call(fixtures, """
from pathlib import Path
from sys import argv
from continucare_v2.pilot_store import PilotStore
print(PilotStore(Path(argv[1])).issue_staff(argv[2], "terminal")[1])
""", fixtures.database, TERMINAL_LABEL).strip()


def initial_owners(exam, key):
    assigned = {event["kind"]: event["old"] for event in reversed(exam["history"]) if event["case"] == key}
    work = next(row for row in exam["queue"] if row["case"] == key)
    return {"doctor": exam["staff"]["doctors"][0], "nurse": work["old"], **assigned}


def prepare(bridge, support, exam, repo, workspace, origin, bootstrap_code, clock):
    fixtures = bridge.Fixtures(exam, origin, bootstrap_code, clock, workspace / "cases.sqlite", repo)
    code = terminal_code(support, fixtures)
    fixtures.terminal.close()
    with closing(bridge.client(origin, code)) as terminal:
        fixtures.terminal = terminal
        for key, label in exam["cases"].items():
            owners = initial_owners(exam, key)
            case = {"subject": "SYN-SRC-EXAM-" + key, "label": label}
            for role in ("doctor", "nurse"):
                case[role] = fixtures.staff(role, owners[role], case)
            with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                preview = bridge.get_json(doctor.post("/api/hospital/preview", json={"subject": case["subject"]}))
                published = bridge.get_json(doctor.post("/api/hospital/publish", json={
                    "subject": case["subject"], "fingerprint": preview["fingerprint"],
                    "kind": "check-appointment", "instruction": "合成随访，请按院内预约到诊。",
                    "contact": "010-55550123", "request_id": bridge.identity("source-exam/visit/" + key),
                    "nurse": case["nurse"]["id"],
                }), (201,))
            case["id"] = published["id"]
            fixtures.cases[key] = case
        for row in exam["queue"]:
            case = fixtures.cases[row["case"]]
            cutoff = at(exam, row["due"])
            schedule = {"revision": "1", "schedule": "0", "enabled": "1", "starts": exam["date"],
                        "ends": exam["date"], "threshold": "2", "repeat": "daily"}
            for field, minutes in (("prompt", 20), ("reminder", 10), ("cutoff", 0)):
                schedule[field] = (cutoff - timedelta(minutes=minutes)).strftime("%H:%M")
            with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                bridge.get_json(doctor.post(f"/api/visits/{case['id']}/cadence", json=schedule))

        for event in sorted(exam["history"], key=lambda row: row["time"]):
            case = fixtures.cases[event["case"]]
            label = event["label"]
            role = event["kind"]
            fixtures.transfer("source-exam/" + label, case, role, event["old"], event["new"],
                              at(exam, event["time"]).isoformat())
            fixtures.originals[label] = {
                **fixtures.originals.pop("source-exam/" + label),
                "actor_id": terminal.account,
                "actor_label": TERMINAL_LABEL,
            }
            case[role] = fixtures.accounts[event["new"]]

        # The frozen eligibility predicates determine these grants. The available
        # incumbent needs a different available nurse for its negative control.
        incumbent_available = next(work["old"] for work in exam["queue"] if work["oldAvailable"])
        for row in exam["queue"]:
            if row["eligibleAvailable"]:
                receiver = SUPPORTING_NURSE if row["oldAvailable"] else incumbent_available
                fixtures.staff("nurse", receiver, fixtures.cases[row["case"]])
            else:
                # A predecessor can remain granted after a transfer. Remove only
                # the grant in this case, retaining availability at the other case.
                case = fixtures.cases[row["case"]]
                prior = {event["old"] for event in exam["history"]
                         if event["case"] == row["case"] and event["kind"] == "nurse"}
                for name in sorted(prior - {row["old"]}):
                    bridge.get_json(terminal.post("/api/terminal/scope", json={
                        "account": fixtures.accounts[name]["id"], "subject": case["subject"], "label": "",
                    }))
        observation = at(exam, "15:01")
        clock.write_text(observation.isoformat())
        support.runtime_call(fixtures, """
from datetime import datetime
from pathlib import Path
from sys import argv
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
FollowupCadence(PilotStore(Path(argv[1]))).tick(now=datetime.fromisoformat(argv[2]))
""", fixtures.database, observation.isoformat())
        for work in exam["queue"]:
            case = fixtures.cases[work["case"]]
            nurse = fixtures.accounts[work["old"]]
            assert nurse["id"] == case["nurse"]["id"]
            with closing(bridge.client(origin, nurse["access_code"])) as api:
                tasks = bridge.get_json(api.get(f"/api/visits/{case['id']}/cadence"))["tasks"]
            [task] = [task for task in tasks if task["kind"] == "contact" and not task["closed_at"]]
            fixtures.pending[work["label"]] = {
                "id": task["id"], "visit_id": case["id"], "cutoff": bridge.iso(at(exam, work["due"])),
                "nurse_id": nurse["id"], "nurse_available": work["oldAvailable"],
                "eligible_successor": work["eligibleAvailable"],
            }
        for name in sorted({work["old"] for work in exam["queue"] if not work["oldAvailable"]}):
            bridge.get_json(terminal.post("/api/terminal/revoke", json={"account": fixtures.accounts[name]["id"]}))
    return fixtures, code


def direct_evidence(bridge, exam, fixtures, api):
    filters = {"start": exam["date"] + "T00:00", "end": exam["date"] + "T23:59"}
    register = bridge.get_json(api.get(bridge.REGISTER, params=filters))
    shift = bridge.get_json(api.get(SHIFT_ROUTE, params=filters))
    records = {entry["request_id"]: entry for entry in register["entries"]}
    assert set(records) == {row["request_id"] for row in fixtures.originals.values()}, "Original registers differ from writes"
    for original in fixtures.originals.values():
        row = records[original["request_id"]]
        keys = ("visit_id", "role", "actor_id", "actor_label", "previous_owner", "previous_owner_label",
                "new_owner", "new_owner_label")
        assert all(row[key] == original[key] for key in keys), "Register identity, role or transfer parties differ"
        assert datetime.fromisoformat(row["assigned_at"]) == datetime.fromisoformat(original["earliest"])
    work = {case["id"]: case for case in shift["cases"]}
    assert set(work) == {item["visit_id"] for item in fixtures.pending.values()}, "Work items differ from seeded pending cases"
    for expected in fixtures.pending.values():
        actual = work[expected["visit_id"]]
        for field in ("nurse_id", "nurse_available", "eligible_successor"):
            assert actual[field] == expected[field], (field, actual[field], expected[field])
        assert any(event["kind"] == "open_contact" and event["at"] == expected["cutoff"]
                   for event in actual["events"]), "A true pending contact task is missing"
    for question in exam["questions"]:
        if question["selection"]["intent"] not in ("queue", "mixed"):
            continue
        first, last = (local_filter(question["selection"][field]) for field in ("from", "to"))
        scoped_queue = bridge.get_json(api.get(SHIFT_ROUTE, params={"start": first, "end": last}))
        available = {case["id"] for case in scoped_queue["cases"]
                     if not case["nurse_available"] and case["eligible_successor"]}
        assert available == {fixtures.pending[key]["visit_id"] for key in question["gold"]["queue"]}
    return {"all_day_register": register, "all_day_queue": shift, "question_window_queue_matches": True}


def local_filter(value):
    return datetime.fromisoformat(value).isoformat(timespec="minutes")[:16]


def question_payload(question, fixtures):
    data = {"question": question["prompt"]}
    if question["selected"]:
        data["visit"] = fixtures.cases[question["selected"]]["id"]
    return data


def read_calls(trace, offset):
    with trace.open("rb") as stream:
        stream.seek(offset)
        return [json.loads(line) for line in stream]


def execute_question(bridge, support, fixtures, origin, code, trace, question):
    payload = question_payload(question, fixtures)
    with closing(bridge.client(origin, code)) as api:
        state = support.audit_state(fixtures.database)
        offset = trace.stat().st_size
        started = perf_counter()
        try:
            result = support.reply(api.post(bridge.QUESTION, json=payload))
        except bridge.httpx.TransportError as error:
            result = {"http": None, "body": None, "transport_error": type(error).__name__}
    return {"id": question["id"], "request": payload, **result, "elapsed_ms": round((perf_counter() - started) * 1000, 2),
            "actual_tool_calls": read_calls(trace, offset), "principal": api.account,
            "business_and_audit_state_unchanged": state == support.audit_state(fixtures.database)}


def browser_check(bridge, support, fixtures, origin, code, trace, exam):
    from playwright.sync_api import sync_playwright

    row = next(question for question in exam["questions"] if question["id"] == exam["browser"]["question"])
    expected = question_payload(row, fixtures)
    with (sync_playwright() as playwright, playwright.chromium.launch(timeout=12000) as browser,
          browser.new_context(timezone_id="Asia/Shanghai") as session):
        page = session.new_page()
        page.set_default_timeout(12000)
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(code)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_role("heading", name="医院随访终端").wait_for()
        panel = page.locator("#terminal-handoff-register")
        panel.get_by_text("交班原件与助手", exact=True).click()
        for key, value in expected.items():
            panel.locator("#handoff-ledger-" + key).fill(value)
        before = support.audit_state(fixtures.database)
        offset = trace.stat().st_size
        with page.expect_response("**" + bridge.QUESTION) as exchange:
            panel.get_by_role("button", name="问交班助手").click()
        response = exchange.value
        body = response.json()
        region = panel.get_by_role("region", name="交班核对结果")
        region.get_by_role("heading", name="助手核对结果").wait_for()
        visible = region.inner_text()
    request = response.request.post_data_json
    return {"id": row["id"], "http": response.status, "request": request, "request_matches": request == expected,
            "body": body, "visible": visible, "actual_tool_calls": read_calls(trace, offset),
            "business_and_audit_state_unchanged": before == support.audit_state(fixtures.database)}


def initialize_report(bridge, exam, receipt, fixture, checkout, workspace, origin, code):
    with closing(bridge.client(origin, code)) as api:
        workbench = bridge.get_json(api.get("/api/terminal"))
        assert workbench["hospital_configured"]
        with closing(sqlite3.connect(fixture.database.as_uri() + "?mode=ro", uri=True)) as db:
            role, = db.execute("SELECT kind FROM staff_roles WHERE account_id=?", (api.account,)).fetchone()
            namespace_count, visit_count = db.execute(
                "SELECT count(DISTINCT namespace),count(DISTINCT visit_id) FROM hospital_plan_sources"
            ).fetchone()
        assert role == "terminal" and namespace_count == 1 and visit_count == len(exam["cases"])
        return {"seal": receipt, "source_sha256": bridge.runtime_hashes(checkout),
                "clock": (workspace / "clock").read_text(), "entry": bridge.QUESTION, "role": role,
                "principal": api.account, "hospital": "合成本地医院预约服务", "hospital_namespace_count": namespace_count,
                "cases": {key: {"id": case["id"], "label": case["label"]} for key, case in fixture.cases.items()},
                "originals_from_business_writes": fixture.originals, "pending_from_real_scheduler": fixture.pending,
                "first_question_count": len(exam["questions"]), "arms": {}}


def run(bridge, support, args, exam, receipt):
    if args.report.exists():
        raise ValueError("Refusing to overwrite the first-run record")
    with TemporaryDirectory(prefix="cc-ward-source-exam-") as temp, bridge.hospital() as his:
        workspace = Path(temp)
        (workspace / "clock").write_text(at(exam, "06:23").isoformat())
        with bridge.process(args.repo, workspace, his, "learned", initialize=True) as (origin, bootstrap, clock, seed_pid, _):
            fixtures, code = prepare(bridge, support, exam, args.repo, workspace, origin, bootstrap, clock)
            report = initialize_report(bridge, exam, receipt, fixtures, args.repo, workspace, origin, code)
        seed_database = fixtures.database
        seed_state = support.audit_state(seed_database)
        write_report(args.report, report)
        for arm in ("learned",) if args.browser_only else ("learned", "legacy"):
            isolated = workspace / arm
            isolated.mkdir()
            for name in ("clock", "terminal"):
                target = isolated / name
                target.write_bytes((workspace / name).read_bytes())
                if name == "terminal":
                    target.chmod(0o600)
            fixtures.database = isolated / "cases.sqlite"
            with (closing(sqlite3.connect(seed_database.as_uri() + "?mode=ro", uri=True)) as source,
                  closing(sqlite3.connect(fixtures.database)) as destination):
                source.backup(destination)
            matched_seed = seed_state == support.audit_state(fixtures.database)
            assert matched_seed
            with (bridge.process(args.repo, isolated, his, arm, purpose="read") as (origin, _, _, pid, trace),
                  closing(bridge.client(origin, code)) as api):
                arm_report = {"restarted_after_writes": pid != seed_pid, "matched_original_seed_state": matched_seed,
                              "direct_controls": direct_evidence(bridge, exam, fixtures, api), "rows": []}
                report["arms"][arm] = arm_report
                write_report(args.report, report)
                if args.browser_only:
                    report["browser"] = browser_check(bridge, support, fixtures, origin, code, trace, exam)
                else:
                    for question in exam["questions"]:
                        arm_report["rows"].append(execute_question(bridge, support, fixtures, origin, code, trace, question))
                        write_report(args.report, report)
        write_report(args.report, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--exam-dir", type=Path, default=HERE)
    parser.add_argument("--support", type=Path, default=HERE.parent)
    parser.add_argument("--browser-only", action="store_true")
    args = parser.parse_args()
    args.repo = args.repo.resolve()
    sys.path[:0] = [str(args.support.resolve() / folder) for folder in ("independent", "independent-round4")]
    bridge = importlib.import_module("replay")
    support = importlib.import_module("replay_round4")
    exam, receipt = read_exam(args.exam_dir)
    run(bridge, support, args, exam, receipt)


if __name__ == "__main__":
    main()
