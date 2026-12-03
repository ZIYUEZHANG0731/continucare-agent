"""Replay the sealed numbered ward questions through the authenticated local terminal."""

import argparse
import functools
import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
HARNESS = Path(os.environ.get("NUMBERED_HARNESS", HERE.parent))
SEAL = "64ab8e023fa2e912094b4ec37d4948fc03e0cff813f45914f500a172caf37cad"
SHIFT = "/api/terminal/shift-window"
TABLES = (
    "visit_staffing", "followup_staff_transfers", "followup_handoff_signatures",
    "hospital_followup_scope", "followup_cadences", "followup_cadence_tasks",
    "followup_cadence_slots", "followup_cadence_actions", "followup_cadence_callbacks",
)


def load(name, folder, file):
    path = HARNESS / folder / file
    sys.path.append(str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bridge = load("numbered_bridge", "independent", "replay.py")
support = load("numbered_support", "independent-round4", "replay_round4.py")


def at(value):
    return datetime.fromisoformat(value)


def local(value):
    return at(value).isoformat(timespec="minutes")[:16]


def worker(args):
    from continucare_v2 import ward_handoff_skill as ward

    def watch(tool, function):
        @functools.wraps(function)
        def read(*positional, **keywords):
            result = function(*positional, **keywords)
            if tool == "register":
                rows = [{field: row[field] for field in ("request_id", "visit_id", "assigned_at", "role")}
                        for row in result["entries"]]
            else:
                rows = result["cases"]
            with args.trace.open("a") as stream:
                stream.write(json.dumps({"observed_reader": tool, "rows": rows}) + "\n")
            return result
        return read

    real_now = ward.utc_now

    def question_now():
        value = args.clock.read_text().strip()
        return bridge.iso(at(value)) if value else real_now()

    ward.utc_now = question_now
    ward.read_handoff_register = watch("register", ward.read_handoff_register)
    ward.read_shift_window = watch("queue", ward.read_shift_window)
    bridge.worker(args)


def queue_schedule(fixtures, case, due, start):
    via = "/api/visits/" + case["id"] + "/cadence"
    with closing(bridge.client(fixtures.origin, case["doctor"]["access_code"])) as doctor:
        schedule = bridge.get_json(doctor.get(via))["schedule"]
        bridge.get_json(doctor.post(via, json={
            "revision": "1", "schedule": str(schedule["id"]) if schedule else "0", "enabled": "1",
            "starts": start, "ends": due.date().isoformat(), "repeat": "daily", "threshold": "2",
            "prompt": (due - timedelta(minutes=20)).strftime("%H:%M"),
            "reminder": (due - timedelta(minutes=10)).strftime("%H:%M"), "cutoff": due.strftime("%H:%M"),
        }))


def tick(fixtures, instant):
    support.runtime_call(fixtures, """
from datetime import datetime
from pathlib import Path
from sys import argv
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
FollowupCadence(PilotStore(Path(argv[1]))).tick(now=datetime.fromisoformat(argv[2]))
""", fixtures.database, instant.isoformat())


def schedule_afternoon_callback(fixtures, case, morning, afternoon):
    cutoff = morning - timedelta(days=1)
    queue_schedule(fixtures, case, morning, cutoff.date().isoformat())
    attempt_time = cutoff + timedelta(minutes=5)
    tick(fixtures, attempt_time)
    via = "/api/visits/" + case["id"] + "/cadence"
    with fixtures.time_at(attempt_time.isoformat()), closing(
        bridge.client(fixtures.origin, case["nurse"]["access_code"])
    ) as nurse:
        def task():
            [row] = [row for row in bridge.get_json(nurse.get(via))["tasks"]
                     if row["kind"] == "contact" and not row["closed_at"]]
            return row

        row = task()
        bridge.get_json(nurse.post(via + "/action", json={
            "task": row["id"], "basis": row["basis"], "outcome": "no_answer", "message": "",
            "request_id": bridge.identity("numbered/afternoon/attempt"),
        }))
        row = task()
        bridge.get_json(nurse.post(via + "/callback", json={
            "task": row["id"], "basis": row["basis"], "time": local(afternoon.isoformat()),
            "request_id": bridge.identity("numbered/afternoon/callback"),
        }))


def seed(exam, fixture):
    initial_clock = at(exam["clock"]) - timedelta(days=3)
    fixture.clock.write_text(initial_clock.isoformat())
    for number, truth in exam["fixtures"].items():
        case = {"subject": "SYN-" + number, "label": truth["patient"]}
        for role in ("nurse", "doctor"):
            history = truth.get(role + "History", [])
            case[role] = fixture.staff(role, history[0]["from"] if history else truth[role], case)
        with closing(bridge.client(fixture.origin, case["doctor"]["access_code"])) as doctor:
            subject = {"subject": case["subject"]}
            preview = bridge.get_json(doctor.post("/api/hospital/preview", json=subject))
            created = bridge.get_json(doctor.post("/api/hospital/publish", json={
                **subject, "fingerprint": preview["fingerprint"], "kind": "check-appointment",
                "instruction": "合成随访，按约定时间到诊。", "contact": "010-55550123",
                "request_id": bridge.identity("numbered/" + number), "nurse": case["nurse"]["id"],
            }), (201,))
        case["id"] = created["id"]
        fixture.cases[number] = case
        history = sorted([(role, record) for role in ("nurse", "doctor")
                          for record in truth.get(role + "History", [])], key=lambda item: item[1]["at"])
        for role, record in history:
            fixture.transfer(record["key"], case, role, record["from"], record["to"], record["at"])
            case[role] = fixture.accounts[record["to"]]
        due_times = [at(work["at"]) for work in truth["followups"]]
        with fixture.time_at((due_times[0] - timedelta(days=1, hours=3)).isoformat()):
            if len(due_times) == 2:
                schedule_afternoon_callback(fixture, case, *due_times)
            else:
                queue_schedule(fixture, case, due_times[0], due_times[0].date().isoformat())

    morning, clash = fixture.cases["CC-Q8317"], fixture.cases["CC-Q8641"]
    candidate = exam["staff"]["morningAvailableEligible"][0]
    fixture.staff("nurse", candidate, morning)
    fixture.staff("nurse", candidate, fixture.cases["CC-Q8429"])
    fixture.staff("nurse", exam["staff"]["afternoonAvailableEligible"][0], clash)
    prior = exam["fixtures"]["CC-Q8317"]["nurseHistory"][0]["from"]
    bridge.get_json(fixture.terminal.post("/api/terminal/scope", json={
        "account": fixture.accounts[prior]["id"], "subject": morning["subject"], "label": "",
    }))
    for name in exam["staff"]["morningUnavailable"]:
        bridge.get_json(fixture.terminal.post("/api/terminal/revoke", json={"account": fixture.accounts[name]["id"]}))
    fixture.clock.write_text(exam["clock"])
    tick(fixture, at(exam["clock"]))


def assert_controls(exam, fixture):
    visits = {case["id"]: number for number, case in fixture.cases.items()}
    windows = {"morning": ("08:00", "12:00"), "afternoon": ("15:00", "19:00")}
    date = exam["clock"][:10]
    queue = {}
    for shift, (start, end) in windows.items():
        result = bridge.get_json(fixture.terminal.get(SHIFT, params={"start": date + "T" + start, "end": date + "T" + end}))
        queue[shift] = {visits[row["id"]]: row for row in result["cases"]}
    assert set(queue["morning"]) == {"CC-Q8317", "CC-Q8429", "CC-Q8573"}, queue
    assert set(queue["afternoon"]) == {"CC-Q8317", "CC-Q8641"}, queue
    for number, truth in exam["fixtures"].items():
        for work in truth["followups"]:
            cutoff = at(work["at"])
            row = queue["morning" if cutoff.hour < 12 else "afternoon"][number]
            assert row["nurse"] == truth["nurse"]
            assert row["nurse_available"] == (truth["nurse"] not in exam["staff"]["morningUnavailable"])
            assert row["eligible_successor"] is (number != "CC-Q8573")
            assert any(at(event["at"]) == cutoff for event in row["events"] if event["at"]), (number, work, row)
    ledger = bridge.get_json(fixture.terminal.get(bridge.REGISTER, params={
        "start": (at(exam["clock"]) - timedelta(days=2)).strftime("%Y-%m-%dT00:00"),
        "end": date + "T19:00",
    }))
    actual = {row["request_id"]: row for row in ledger["entries"]}
    assert set(actual) == {row["request_id"] for row in fixture.originals.values()}
    for key, row in fixture.originals.items():
        stored = actual[row["request_id"]]
        assert stored["assigned_at"] == row["earliest"], key
        assert all(stored[field] == row[field] for field in ("visit_id", "role", "previous_owner_label", "new_owner_label"))
    with closing(sqlite3.connect(fixture.database.as_uri() + "?mode=ro", uri=True)) as db:
        eligible = {}
        for number, case in fixture.cases.items():
            eligible[number] = [name for (name,) in db.execute("""
                SELECT a.label FROM staff_roles r JOIN accounts a ON a.id=r.account_id
                JOIN hospital_followup_scope s ON s.account_id=a.id
                WHERE r.kind='nurse' AND a.revoked_at IS NULL AND s.subject=? AND a.id<>?
                ORDER BY a.label
            """, (case["subject"], case["nurse"]["id"]))]
    assert eligible["CC-Q8317"] == exam["staff"]["morningAvailableEligible"], eligible
    assert eligible["CC-Q8641"] == exam["staff"]["afternoonAvailableEligible"], eligible
    return {"visits": {number: visit for visit, number in visits.items()}, "originals": actual,
            "queue": queue, "eligible_names": eligible}


def state(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return {table: set(db.execute(f"SELECT * FROM {table}")) for table in TABLES}


def browser(origin, code, values):
    from playwright.sync_api import expect, sync_playwright

    with (sync_playwright() as playwright, playwright.chromium.launch(timeout=12000) as chromium,
          chromium.new_context(timezone_id="Asia/Shanghai") as context):
        page = context.new_page()
        page.set_default_timeout(12000)
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(code)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        expect(page.get_by_role("heading", name="医院随访终端", exact=True)).to_be_visible()
        panel = page.locator("#terminal-handoff-register")
        panel.get_by_text("交班原件与助手", exact=True).click()
        requests = []
        page.on("request", lambda r: requests.append((r.method, urlsplit(r.url).path)))
        for key, value in values.items():
            panel.locator("#handoff-ledger-" + key).fill(value)
        with page.expect_response("**" + bridge.QUESTION) as received:
            panel.get_by_role("button", name="问交班助手", exact=True).click()
        outcome = received.value
        region = panel.get_by_role("region", name="交班核对结果")
        expect(region.get_by_role("heading", name="助手核对结果")).to_be_visible()
        assert outcome.request.post_data_json == values
        return {"http": outcome.status, "body": outcome.json(), "visible": region.inner_text(),
                "client_writes": [path for method, path in requests if method != "GET" and path != bridge.QUESTION],
                "browser": chromium.version}


def evaluate(args):
    data = (HERE / "frozen.json").read_bytes()
    assert hashlib.sha256(data).hexdigest() == SEAL
    exam = json.loads(data)
    bridge.HERE = HERE
    os.environ["NUMBERED_HARNESS"] = str(HARNESS.resolve())
    with TemporaryDirectory(prefix="cc-numbered-") as tmp, bridge.hospital() as hospital:
        work = Path(tmp)
        with bridge.process(args.repo.resolve(), work, hospital, "learned", initialize=True) as process:
            origin, code, clock, _, trace = process
            fixture = bridge.Fixtures(exam, origin, code, clock, work / "cases.sqlite", args.repo.resolve())
            with closing(fixture.terminal):
                seed(exam, fixture)
                controls = assert_controls(exam, fixture)
                initial_state = state(fixture.database)
                answers = []
                for item in exam["items"]:
                    visit = fixture.cases[item["selected"]]["id"][:12].upper()
                    start, end = map(local, item["shift"])
                    values = {"question": item["prompt"], "visit": visit, "start": start, "end": end}
                    offset = trace.stat().st_size
                    with closing(bridge.client(origin, code)) as api:
                        reply = support.reply(api.post(bridge.QUESTION, json=values))
                    answers.append({"id": item["id"], "request": values, **reply,
                                    "unchanged_business_tables": initial_state == state(fixture.database),
                                    "reads": read_trace(trace, offset)})
                    if item["id"] == args.browser:
                        offset = trace.stat().st_size
                        web = {"id": item["id"], "request": values, **browser(origin, code, values),
                               "unchanged_business_tables": initial_state == state(fixture.database),
                               "reads": read_trace(trace, offset)}
    runtime = bridge.runtime_hashes(args.repo)
    for name in ("ward_question_targets.py", "pilot_cadence.py", "pilot_cadence.sql"):
        path = args.repo / "continucare_v2" / name
        if path.is_file():
            runtime[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    report = {"seal_sha256": SEAL, "snapshot": args.freeze, "runtime_sha256": runtime,
              "observation_clock": exam["clock"],
              "case_number_mapping": controls["visits"], "controls": controls,
              "observations": answers, "chromium": web if args.browser else None}
    with args.report.open("x") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
        file.write("\n")


def read_trace(trace, offset):
    with trace.open("rb") as file:
        file.seek(offset)
        return [json.loads(line) for line in file]


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        worker(bridge.parse())
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--repo", type=Path, required=True)
        parser.add_argument("--freeze", required=True)
        parser.add_argument("--report", type=Path, required=True)
        parser.add_argument("--browser", choices=[f"T{i}" for i in range(1, 7)])
        evaluate(parser.parse_args())
