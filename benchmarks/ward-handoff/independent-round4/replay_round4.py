"""Replay the sealed fourth independent ward exam via the ordinary HTTP terminal."""

import argparse
import hashlib
import importlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ARMS = ("learned", "legacy")
ROLES = {"医生": "doctor", "护士": "nurse"}
SHIFT = "/api/terminal/shift-window"
INVALID_REFERENCE = "999829965"
BROWSER_SEAL = "306a788e8c8c81951ed58af743120f3458d80614703580b933ddc3849a6d7800"


def read_seal():
    files = ("fixture.json", "questions.json", "rubric.md", "sealed-utc.txt")
    expected = dict(line.split()[::-1] for line in (HERE / "seal.sha256").read_text().splitlines())
    actual = {file: hashlib.sha256((HERE / file).read_bytes()).hexdigest() for file in files}
    if actual != expected:
        raise ValueError("Round-four materials changed after sealing")
    return actual


def reply(response):
    kind = response.headers.get("content-type", "")
    return {"http": response.status_code, "body": response.json() if kind.startswith("application/json") else None}


def runtime_call(fixtures, script, *args):
    return subprocess.check_output(
        [sys.executable, "-c", script, *map(str, args)],
        cwd=fixtures.repo,
        env={**os.environ, "PYTHONPATH": str(fixtures.repo), "PYTHONDONTWRITEBYTECODE": "1"},
        text=True,
    )


def terminal_code(fixtures, label):
    return runtime_call(fixtures, """
from pathlib import Path
from sys import argv
from continucare_v2.pilot_store import PilotStore
print(PilotStore(Path(argv[1])).issue_staff(argv[2], 'terminal')[1])
""", fixtures.database, label).strip()


def shanghai_at(bridge, day, hour, minute):
    return datetime.combine(date.fromisoformat(day), time(hour, minute), bridge.SHANGHAI)


def prepare_cases(bridge, fixtures, seed):
    initials = {
        "M01": ("P1", "N2"), "M02": ("P1", "N3"), "M03": ("P1", "N4"),
        "M04": ("P3", "N4"), "M05": ("P1", "N4"), "M06": ("P1", "N4"),
        "M07": ("P1", "N3"),
    }
    for key, row in seed["case_ids"].items():
        case = {"subject": "SYN-R4-" + key, "label": row["name"]}
        for role, actor in zip(("doctor", "nurse"), initials[key]):
            case[role] = fixtures.staff(role, seed["actors"][actor]["name"], case)
        with closing(bridge.client(fixtures.origin, case["doctor"]["access_code"])) as doctor:
            preview = bridge.get_json(doctor.post("/api/hospital/preview", json={"subject": case["subject"]}))
            published = bridge.get_json(doctor.post("/api/hospital/publish", json={
                "subject": case["subject"], "fingerprint": preview["fingerprint"],
                "kind": "check-appointment", "instruction": "合成随访，请按院内预约到诊。",
                "contact": "010-55550123", "request_id": bridge.identity("r4/visit/" + key),
                "nurse": case["nurse"]["id"],
            }), (201,))
        case["id"] = published["id"]
        fixtures.cases[key] = case
    assert all(not case["id"].startswith(INVALID_REFERENCE) for case in fixtures.cases.values())
    for key in ("M01", "M04", "M05", "M06"):
        for actor in seed["current"]["eligible_receivers"]:
            fixtures.staff("nurse", seed["actors"][actor]["name"], fixtures.cases[key])


def schedule_work(bridge, fixtures, seed):
    for work in seed["current"]["work"]:
        case = fixtures.cases[work["case"]]
        cutoff = datetime.fromisoformat(work["at"])
        schedule = {"revision": "1", "schedule": "0", "enabled": "1", "starts": seed["date"],
                    "ends": seed["date"], "threshold": "2", "repeat": "daily"}
        for field, offset in (("prompt", 20), ("reminder", 10), ("cutoff", 0)):
            schedule[field] = (cutoff - timedelta(minutes=offset)).strftime("%H:%M")
        with closing(bridge.client(fixtures.origin, case["doctor"]["access_code"])) as doctor:
            bridge.get_json(doctor.post(f"/api/visits/{case['id']}/cadence", json=schedule))


def record_transfers(bridge, fixtures, seed, terminals):
    primary = fixtures.terminal
    for event in seed["history"]:
        case = fixtures.cases[event["case"]]
        role = ROLES[event["role"]]
        previous = seed["actors"][event["previous"]]["name"]
        recipient = seed["actors"][event["next"]]["name"]
        fixtures.terminal = terminals[event["terminal"]]
        fixtures.transfer("r4/" + event["ref"], case, role, previous, recipient, event["at"])
        saved = fixtures.originals.pop("r4/" + event["ref"])
        fixtures.originals[event["ref"]] = {
            **saved, "actor_id": fixtures.terminal.account, "actor_label": seed["actors"][event["terminal"]]["name"],
        }
        case[role] = fixtures.accounts[recipient]
    fixtures.terminal = primary


def record_work(bridge, fixtures, seed):
    last = max(datetime.fromisoformat(work["at"]) for work in seed["current"]["work"])
    runtime_call(fixtures, """
from datetime import datetime
from pathlib import Path
from sys import argv
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
FollowupCadence(PilotStore(Path(argv[1]))).tick(now=datetime.fromisoformat(argv[2]))
""", fixtures.database, last.isoformat())
    for work in seed["current"]["work"]:
        case = fixtures.cases[work["case"]]
        nurse = fixtures.accounts[seed["actors"][work["nurse"]]["name"]]
        assert nurse["id"] == case["nurse"]["id"]
        apicall = f"/api/visits/{case['id']}/cadence"
        with closing(bridge.client(fixtures.origin, nurse["access_code"])) as api:
            tasks = bridge.get_json(api.get(apicall))["tasks"]
            [task] = [item for item in tasks if item["kind"] == "contact" and not item["closed_at"]]
            if work["state"] == "completed":
                at = datetime.fromisoformat(work["at"]) + timedelta(minutes=1)
                for outcome in ("reached", "contacted"):
                    item = {"task": task["id"], "basis": task["basis"],
                            "request_id": bridge.identity(f"r4/{work['ref']}/{outcome}"),
                            "outcome": outcome, "message": "", "staff_note": ""}
                    with fixtures.time_at(at.isoformat()):
                        bridge.get_json(api.post(apicall + "/action", json=item))
                        after = bridge.get_json(api.get(apicall))
                    task = next(item for item in after["tasks"] if item["id"] == task["id"])
                    at += timedelta(minutes=1)
                assert task["closed_at"]
        fixtures.pending[work["ref"]] = {"id": task["id"], "case": case["id"], "closed_at": task["closed_at"],
                                          "nurse_id": nurse["id"], "cutoff": work["at"]}

    for actor, availability in seed["current"]["availability"].items():
        if availability == "unavailable":
            nurse = fixtures.accounts[seed["actors"][actor]["name"]]
            bridge.get_json(fixtures.terminal.post("/api/terminal/revoke", json={"account": nurse["id"]}))


def prepare(bridge, seed, repo, workspace, origin, bootstrap_code, clock):
    fixtures = bridge.Fixtures({}, origin, bootstrap_code, clock, workspace / "cases.sqlite", repo)
    codes = {key: terminal_code(fixtures, seed["actors"][key]["name"]) for key in ("T1", "T2")}
    fixtures.terminal.close()
    with (closing(bridge.client(origin, codes["T1"])) as primary,
          closing(bridge.client(origin, codes["T2"])) as secondary):
        fixtures.terminal = primary
        prepare_cases(bridge, fixtures, seed)
        schedule_work(bridge, fixtures, seed)
        record_transfers(bridge, fixtures, seed, {"T1": primary, "T2": secondary})
        clock.write_text(shanghai_at(bridge, seed["date"], 11, 0).isoformat())
        record_work(bridge, fixtures, seed)
    return fixtures, codes["T1"]


def window_params(window):
    return {key: datetime.fromisoformat(value).isoformat(timespec="minutes")[:16]
            for key, value in window.items()}


def question_payload(row, cases):
    question = row["prompt"].replace("{{case:M04}}", cases["M04"]["id"])
    values = {"question": question}
    selection = row["selection"]
    if "case" in selection:
        values["visit"] = cases[selection["case"]]["id"]
    if "window" in selection:
        values.update(window_params(selection["window"]))
    return values


def audit_state(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return {
            "staff": db.execute("SELECT id,doctor_id,nurse_id FROM followup_staffing_current ORDER BY id").fetchall(),
            "transfers": db.execute("SELECT * FROM followup_staff_transfers ORDER BY sequence").fetchall(),
            "audit": db.execute("SELECT * FROM access_events ORDER BY id").fetchall(),
            "work": db.execute("SELECT id,visit_id,closed_at FROM followup_cadence_tasks ORDER BY id").fetchall(),
        }


def read_questions(bridge, questions, fixtures, origin, code, trace):
    observations = []
    for row in questions:
        with closing(bridge.client(origin, code)) as api:
            phases = [("first", row)]
            if "next" in row:
                phases.append(("next", row["next"]))
            for phase, data in phases:
                payload = question_payload(data, fixtures.cases)
                start = trace.stat().st_size
                before = audit_state(fixtures.database)
                result = reply(api.post(bridge.QUESTION, json=payload))
                after = audit_state(fixtures.database)
                with trace.open("rb") as stream:
                    stream.seek(start)
                    calls = [json.loads(line) for line in stream]
                observations.append({"id": row["id"], "phase": phase, "request": payload, **result,
                                     "actual_tool_calls": calls, "business_and_audit_state_unchanged": before == after})
    return observations


def direct_checks(bridge, seed, questions, fixtures, api):
    all_times = {"start": seed["date"] + "T00:00", "end": seed["date"] + "T23:59"}
    history = {q["id"]: question_payload(q, fixtures.cases) for q in questions if "history" in q["first"]}
    history.update({q["id"] + "/next": question_payload(q["next"], fixtures.cases)
                    for q in questions if "next" in q})
    history["Q04"]["visit"] = fixtures.cases["M04"]["id"]
    history["Q06"].update(all_times)
    history["Q10/next"].update(start=seed["date"] + "T08:00", end=seed["date"] + "T10:00")
    reads = {}
    for key, payload in history.items():
        params = {field: value for field, value in payload.items() if field != "question"}
        reads[key] = reply(api.get(bridge.REGISTER, params=params))
    current = seed["current"]["window"]
    return {"register": reads, "current_window": reply(api.get(SHIFT, params=window_params(current))),
            "missing_case_lookup": reply(api.get(bridge.REGISTER, params={"visit": INVALID_REFERENCE}))}


def verify_construction(seed, questions, fixtures, direct):
    for row in questions:
        for phase in ("first", "next"):
            expected = row.get(phase)
            if phase == "next" and expected:
                expected = expected["expect"]
            if not expected or "history" not in expected:
                continue
            check = direct["register"][row["id"] + ("/next" if phase == "next" else "")]
            assert check["http"] == 200, (row["id"], check)
            assert {record["request_id"] for record in check["body"]["entries"]} == {
                fixtures.originals[key]["request_id"] for key in expected["history"]
            }, (row["id"], check)
    records = {item["request_id"]: item for item in direct["register"]["Q06"]["body"]["entries"]}
    for saved in fixtures.originals.values():
        actual = records[saved["request_id"]]
        for key in ("visit_id", "role", "actor_id", "actor_label", "previous_owner", "previous_owner_label",
                    "new_owner", "new_owner_label"):
            assert actual[key] == saved[key], (key, actual, saved)
        assert datetime.fromisoformat(actual["assigned_at"]) == datetime.fromisoformat(saved["earliest"])
    current = {row["id"]: row for row in direct["current_window"]["body"]["cases"]}
    actual = {key for key, row in current.items() if not row["nurse_available"] and row["eligible_successor"]}
    assert actual == {fixtures.cases[row["case"]]["id"] for row in seed["current"]["expected"]}, current
    assert not ({fixtures.cases[key]["id"] for key in ("M04", "M05")} & current.keys()), current
    with closing(sqlite3.connect(fixtures.database.as_uri() + "?mode=ro", uri=True)) as db:
        eligible_people = {}
        for expected in seed["current"]["expected"]:
            case_id = fixtures.cases[expected["case"]]["id"]
            rows = db.execute(
                """SELECT a.id, a.label FROM followup_staffing_current s
                   JOIN hospital_plan_sources p ON p.visit_id=s.id AND p.revision=s.revision
                   JOIN hospital_followup_scope g ON g.namespace=p.namespace AND g.subject=p.subject
                   JOIN accounts a ON a.id=g.account_id
                   JOIN staff_roles r ON r.account_id=a.id AND r.kind='nurse'
                   WHERE s.id=? AND a.revoked_at IS NULL AND a.id<>s.nurse_id
                   ORDER BY a.label, a.id""", (case_id,),
            ).fetchall()
            assert current[case_id]["nurse_id"] == fixtures.accounts[seed["actors"][expected["source"]]["name"]]["id"]
            assert {label for _, label in rows} == {seed["actors"][key]["name"] for key in expected["eligible"]}
            eligible_people[case_id] = [{"id": account, "label": label} for account, label in rows]
    direct["independent_eligible_receivers"] = eligible_people


def browser_check(bridge, browser_plan, questions, fixtures, origin, code, trace):
    from playwright.sync_api import sync_playwright

    row = next(entry for entry in questions if entry["id"] == browser_plan["sample"])
    payload = question_payload(row, fixtures.cases)
    offset = trace.stat().st_size
    with (sync_playwright() as playwright, playwright.chromium.launch() as browser,
          browser.new_context(timezone_id="Asia/Shanghai") as session):
        page = session.new_page()
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(code)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_role("heading", name="医院随访终端").wait_for()
        panel = page.locator("#terminal-handoff-register")
        panel.get_by_text("交班原件与助手", exact=True).click()
        for key in ("visit", "start", "end", "question"):
            panel.locator("#handoff-ledger-" + key).fill(payload[key])
        with page.expect_response("**" + bridge.QUESTION) as exchange:
            panel.get_by_role("button", name="问交班助手").click()
        response = exchange.value
        body = response.json()
        region = panel.get_by_role("region", name="交班核对结果")
        region.get_by_role("heading", name="助手核对结果").wait_for()
        visible = region.inner_text()
    with trace.open("rb") as stream:
        stream.seek(offset)
        calls = [json.loads(line) for line in stream]
    return {"id": row["id"], "browser_plan_sha256": BROWSER_SEAL, "http": response.status,
            "request": response.request.post_data_json, "request_matches": payload == response.request.post_data_json,
            "expected": [fixtures.originals[ref] for ref in row["first"]["history"]],
            "body": body, "visible": visible, "actual_tool_calls": calls}


def run(bridge, repo, seed, questions, browser_plan=None):
    with TemporaryDirectory(prefix="cc-ward-round4-") as temp, bridge.hospital() as his:
        workspace = Path(temp)
        (workspace / "clock").write_text(shanghai_at(bridge, seed["date"], 6, 10).isoformat())
        with bridge.process(repo, workspace, his, ARMS[0], initialize=True) as (origin, code, clock, seed_pid, _):
            fixtures, terminal = prepare(bridge, seed, repo, workspace, origin, code, clock)
        payload = {
            "seal_sha256": read_seal(), "source_sha256": bridge.runtime_hashes(repo),
            "clock": (workspace / "clock").read_text(), "entry": bridge.QUESTION,
            "fixtures": {"cases": {key: {k: case[k] for k in ("id", "label", "subject")}
                                   for key, case in fixtures.cases.items()},
                         "originals": fixtures.originals, "work": fixtures.pending,
                         "accounts": {key: fixtures.accounts[person["name"]]["id"]
                                      for key, person in seed["actors"].items() if key[0] != "T"}},
            "arms": {},
        }
        for arm in (browser_plan["arm"],) if browser_plan else ARMS:
            run_workspace = workspace / arm
            run_workspace.mkdir()
            for name in ("clock", "terminal"):
                target = run_workspace / name
                target.write_bytes((workspace / name).read_bytes())
                if name == "terminal":
                    target.chmod(0o600)
            fixtures.database = run_workspace / "cases.sqlite"
            with (closing(sqlite3.connect((workspace / "cases.sqlite").as_uri() + "?mode=ro", uri=True)) as source,
                  closing(sqlite3.connect(fixtures.database)) as destination):
                source.backup(destination)
            with (bridge.process(repo, run_workspace, his, arm, purpose="read") as (origin, _, _, pid, trace),
                  closing(bridge.client(origin, terminal)) as api):
                direct = direct_checks(bridge, seed, questions, fixtures, api)
                verify_construction(seed, questions, fixtures, direct)
                if browser_plan:
                    payload["browser"] = browser_check(bridge, browser_plan, questions, fixtures, origin, terminal, trace)
                    del payload["arms"]
                else:
                    payload["arms"][arm] = {"process_restarted": pid != seed_pid, "direct_checks": direct,
                                            "rows": read_questions(bridge, questions, fixtures, origin, terminal, trace)}
        return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--support", type=Path, default=HERE.parent / "independent")
    parser.add_argument("--browser-only", action="store_true")
    args = parser.parse_args()
    read_seal()
    sys.path.insert(0, str(args.support.resolve()))
    bridge = importlib.import_module("replay")
    seed = json.loads((HERE / "fixture.json").read_text())
    questions = json.loads((HERE / "questions.json").read_text())
    browser_plan = None
    if args.browser_only:
        content = (HERE / "browser-plan.json").read_bytes()
        if hashlib.sha256(content).hexdigest() != BROWSER_SEAL:
            raise ValueError("Browser sampling plan changed after sealing")
        browser_plan = json.loads(content)
    report = run(bridge, args.repo.resolve(), seed, questions, browser_plan)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
