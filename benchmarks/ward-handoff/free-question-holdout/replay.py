"""Serve an isolated frozen implementation and exercise its real ward terminal."""

import argparse
import functools
import hashlib
import importlib.util
import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "independent"))
bridge_spec = importlib.util.spec_from_file_location("holdout_bridge", HERE.parent / "independent" / "replay.py")
bridge = importlib.util.module_from_spec(bridge_spec)
bridge_spec.loader.exec_module(bridge)
sys.path.remove(str(HERE.parent / "independent"))
sys.path.insert(0, str(HERE.parent / "independent-round4"))
from replay_round4 import reply, runtime_call, terminal_code

sys.path.remove(str(HERE.parent / "independent-round4"))

SEAL = "d93d76c484c1abb48ee28cfa5f0bde6f4bd904a0cb694dc44b989968f65c7132"
DAY = "2026-12-03"
OBSERVED = DAY + "T14:35:00+08:00"
WINDOW = {"start": DAY + "T08:00", "end": DAY + "T14:00"}
ADJACENT = {"start": WINDOW["end"], "end": DAY + "T20:00"}
SHIFT = "/api/terminal/shift-window"
TRACKING = ContextVar("holdout_question", default=False)
TABLES = ("visits", "visit_staffing", "followup_staff_transfers", "followup_handoff_signatures",
          "followup_and_patient_actions", "followup_cadences", "followup_cadence_tasks",
          "hospital_followup_scope", "staff_roles", "accounts")
WRITES = {sqlite3.SQLITE_DELETE: "delete", sqlite3.SQLITE_INSERT: "insert", sqlite3.SQLITE_UPDATE: "update"}
CASE_CODES = {"松桥": "SONG", "柳泉": "LIU", "青禾": "QING", "榆湾": "YU"}
EVENT_CLOCK = {"N1": "09:05", "D1": "10:40", "D2": "11:20", "N9": "14:12"}
INITIAL_STAFF = {"柳泉": {"nurse": "叶真"}, "青禾": {"doctor": "梁林", "nurse": "章茹"},
                 "榆湾": {"doctor": "常乐", "nurse": "江榕"}}
BACKUP = {"松桥": "合成备岗护士薛舒", "青禾": "合成备岗护士金圆"}
CUTOFFS = {"松桥": "12:15", "柳泉": "12:30", "青禾": "12:45"}


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def emit(path, event):
    with path.open("a") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")


def traced(args):
    """Observe data crossing the production read boundary and SQLite write attempts."""
    from continucare_v2 import pilot, pilot_cadence, pilot_store, ward_handoff_skill

    original_app = pilot.create_pilot_app
    original_tx = pilot_store.PilotStore.tx

    def sql(action, table, *_):
        if action in WRITES:
            emit(args.trace, {"write": WRITES[action], "table": table})
        return sqlite3.SQLITE_OK

    @contextmanager
    def tx(*values, **options):
        with original_tx(*values, **options) as db:
            if TRACKING.get():
                db.set_authorizer(sql)
            yield db

    def observe_read(source, method, positions):
        @functools.wraps(method)
        def call(*values, **options):
            if not TRACKING.get():
                return method(*values, **options)
            scope = {**dict(zip(positions, values[2:])), **options}
            fields = ("visit", "start", "end", "role", "before", "request_id")
            evidence = {"read": source, "scope": {field: scope[field] for field in fields if field in scope}}
            try:
                result = method(*values, **options)
                if source == "handoff_register":
                    evidence["returned"] = [
                        {field: row[field] for field in ("request_id", "role", "visit_id", "assigned_at")}
                        for row in result["entries"]
                    ]
                    evidence["unknown_time_count"] = result["unknown_time_count"]
                else:
                    evidence["returned"] = [
                        {field: row[field] for field in ("id", "nurse_available", "eligible_successor")}
                        for row in result["cases"]
                    ]
                return result
            except Exception as error:
                evidence["error"] = getattr(error, "status", type(error).__name__)
                raise
            finally:
                emit(args.trace, evidence)
        return call

    def observe_write(method):
        @functools.wraps(method)
        def call(*values, **options):
            if TRACKING.get():
                emit(args.trace, {"write_call": method.__name__})
            return method(*values, **options)
        return call

    def create_app(*values, **options):
        app = original_app(*values, **options)

        async def observed(scope, receive, send):
            token = TRACKING.set(scope.get("path") == bridge.QUESTION and scope.get("method") == "POST")
            try:
                await app(scope, receive, send)
            finally:
                TRACKING.reset(token)

        return observed

    pilot_store.PilotStore.tx = tx
    pilot_store.PilotStore.terminal_reassign = observe_write(pilot_store.PilotStore.terminal_reassign)
    pilot_cadence.FollowupCadence.act = observe_write(pilot_cadence.FollowupCadence.act)
    pilot.create_pilot_app = create_app
    ward_handoff_skill.read_handoff_register = observe_read(
        "handoff_register", ward_handoff_skill.read_handoff_register, ("namespace",))
    ward_handoff_skill.read_shift_window = observe_read(
        "shift_window", ward_handoff_skill.read_shift_window, ("start", "end"))
    bridge.worker(args)


def moment(clock):
    return DAY + "T" + clock + ":00+08:00"


def prepare(exam, repo, persistence, origin, code, clock):
    fixture = bridge.Fixtures({}, origin, code, clock, persistence, repo)
    seeded = {}
    actor_codes = {}
    try:
        for entry in exam["fixture"]["cases"]:
            alias = entry["alias"]
            case = {"subject": "SYN-HOLDOUT-" + CASE_CODES[alias], "label": "合成病例" + alias}
            history = entry["selected_shift_history"] + entry.get("other_shift_history", [])
            initials = {**INITIAL_STAFF.get(alias, {})}
            for event in history:
                role = {"医生": "doctor", "护士": "nurse"}[event["role"]]
                initials.setdefault(role, event["prior"])
            for role, name in initials.items():
                case[role] = fixture.staff(role, name, case)
            with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                subject = {"subject": case["subject"]}
                preview = bridge.get_json(doctor.post("/api/hospital/preview", json=subject))
                publication = bridge.get_json(doctor.post("/api/hospital/publish", json={
                    **subject, "fingerprint": preview["fingerprint"], "kind": "check-appointment",
                    "instruction": "合成随访，请按预约到诊。", "contact": "010-55550123",
                    "request_id": bridge.identity(f"sealed-holdout/visit/{alias}"), "nurse": case["nurse"]["id"],
                }), (201,))
            case["id"] = publication["id"]
            fixture.cases[alias] = case
            seeded[alias] = {"visit": case["id"], "subject": case["subject"], "open_task": None,
                             "nurse_available": True, "qualified_alternate": bool(BACKUP.get(alias))}
            if alias in BACKUP:
                fixture.staff("nurse", BACKUP[alias], case)
            if alias in CUTOFFS:
                cutoff = datetime.fromisoformat(moment(CUTOFFS[alias]))
                schedule = {"revision": "1", "schedule": "0", "enabled": "1", "starts": DAY,
                            "ends": DAY, "repeat": "daily", "threshold": "2"}
                for field, offset in (("prompt", 20), ("reminder", 10), ("cutoff", 0)):
                    schedule[field] = (cutoff - timedelta(minutes=offset)).strftime("%H:%M")
                with closing(bridge.client(origin, case["doctor"]["access_code"])) as doctor:
                    bridge.get_json(doctor.post(f"/api/visits/{case['id']}/cadence", json=schedule))

        root_terminal = fixture.terminal
        actors = {}
        events = sorted(
            ((alias, event) for entry in exam["fixture"]["cases"] for alias in (entry["alias"],)
             for event in entry["selected_shift_history"] + entry.get("other_shift_history", [])),
            key=lambda item: EVENT_CLOCK[item[1]["event"]])
        for alias, event in events:
            case = fixture.cases[alias]
            role = {"医生": "doctor", "护士": "nurse"}[event["role"]]
            name = event["operator"]
            if name not in actor_codes:
                actor_codes[name] = terminal_code(fixture, name)
            with closing(bridge.client(origin, actor_codes[name])) as terminal:
                fixture.terminal = terminal
                identifier = event["event"]
                fixture.transfer(f"sealed-holdout/{identifier}", case, role, event["prior"], event["new"],
                                 moment(EVENT_CLOCK[identifier]))
                actors[identifier] = (terminal.account, name, alias)
            fixture.terminal = root_terminal
            case[role] = fixture.accounts[event["new"]]

        clock.write_text(OBSERVED)
        runtime_call(fixture, """
from datetime import datetime
from pathlib import Path
from sys import argv
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
FollowupCadence(PilotStore(Path(argv[1]))).tick(now=datetime.fromisoformat(argv[2]))
""", persistence, OBSERVED)
        for alias, cutoff in CUTOFFS.items():
            case = fixture.cases[alias]
            nurse = case["nurse"]
            with closing(bridge.client(origin, nurse["access_code"])) as account:
                [task] = [item for item in bridge.get_json(account.get(f"/api/visits/{case['id']}/cadence"))["tasks"]
                          if item["kind"] == "contact" and not item["closed_at"]]
                seeded[alias]["open_task"] = task["id"]
                seeded[alias]["cutoff"] = moment(cutoff)
            if alias in BACKUP:
                bridge.get_json(root_terminal.post("/api/terminal/revoke", json={"account": nurse["id"]}))
                seeded[alias]["nurse_available"] = False
            else:
                assert alias == "柳泉"

        named_receipts = {}
        windows = [bridge.get_json(root_terminal.get(bridge.REGISTER, params=window))["entries"]
                   for window in (WINDOW, ADJACENT)]
        assert [len(rows) for rows in windows] == [3, 1]
        rows_by_id = {row["request_id"]: row for rows in windows for row in rows}
        for identifier, (actor_id, label, alias) in actors.items():
            saved = fixture.originals[f"sealed-holdout/{identifier}"]
            row = rows_by_id[saved["request_id"]]
            match_keys = ("request_id", "visit_id", "role", "previous_owner", "new_owner",
                          "previous_owner_label", "new_owner_label")
            assert all(row[key] == saved[key] for key in match_keys)
            assert row["actor_id"] == actor_id and row["actor_label"] == label
            assert datetime.fromisoformat(row["assigned_at"]) == datetime.fromisoformat(moment(EVENT_CLOCK[identifier]))
            named_receipts[identifier] = {"alias": alias, **{
                key: row[key] for key in (*match_keys, "sequence", "actor_id", "actor_label", "assigned_at")}}
        works = {row["id"]: row for row in bridge.get_json(root_terminal.get(SHIFT, params=WINDOW))["cases"]}
        assert set(works) == {seeded[alias]["visit"] for alias in CUTOFFS}
        for alias, case in seeded.items():
            work = works.get(case["visit"])
            case["candidate"] = bool(case["open_task"] and not case["nurse_available"] and case["qualified_alternate"])
            if work is not None:
                assert work["nurse_available"] == case["nurse_available"]
                assert work["eligible_successor"] == case["qualified_alternate"]
                assert any(event["kind"] == "open_contact"
                           and datetime.fromisoformat(event["at"]) == datetime.fromisoformat(case["cutoff"])
                           for event in work["events"])
        with closing(sqlite3.connect(persistence.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT kind FROM staff_roles WHERE account_id=?", (root_terminal.account,)).fetchone() == ("terminal",)
            assert db.execute("SELECT count(DISTINCT namespace), count(DISTINCT visit_id) FROM hospital_plan_sources"
                              ).fetchone() == (1, len(seeded))
        return {"cases": seeded, "receipts": named_receipts, "target_window": WINDOW, "adjacent_window": ADJACENT}
    finally:
        fixture.terminal.close()


def payload(question, controls):
    values = {"question": question["question"]}
    if question["case"] is not None:
        values["visit"] = controls["cases"][question["case"]]["visit"][:12].upper()
    if question["mode"] == "bound target":
        values.update(WINDOW)
    return values


def snapshot(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {table: sorted(map(repr, db.execute(f"SELECT * FROM {table}")))
                for table in TABLES if table in tables}


def transcript(path, offset):
    with path.open("rb") as stream:
        stream.seek(offset)
        return [entry for line in stream if ((entry := json.loads(line)).get("read") or "write" in entry
                                              or "write_call" in entry)]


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
        requests = []
        page.on("request", lambda req: requests.append([req.method, urlsplit(req.url).path]))
        panel = page.locator("#terminal-handoff-register")
        panel.get_by_text("交班原件与助手", exact=True).click()
        for key, value in values.items():
            panel.locator(f"#handoff-ledger-{key}").fill(value)
        region = panel.get_by_role("region", name="交班核对结果")
        expect(region).to_be_empty()
        before_click = list(requests)
        with page.expect_response("**" + bridge.QUESTION) as exchange:
            panel.get_by_role("button", name="问交班助手", exact=True).click()
        response = exchange.value
        expect(region.get_by_role("heading", name="助手核对结果")).to_be_visible()
        request = response.request.post_data_json
        write_paths = [path for method, path in requests if method != "GET"]
        return {"http": response.status, "body": response.json(), "request": request, "visible": region.inner_text(),
                "browser_flow_complete": request == values and not any(method == "POST" for method, _ in before_click)
                and write_paths == [bridge.QUESTION], "client_write_requests": [
                    path for path in write_paths if path != bridge.QUESTION]}


def run(args):
    if fingerprint(args.exam) != SEAL:
        raise SystemExit("Frozen exam digest differs")
    if args.report.exists():
        raise SystemExit("Use an unused report path")
    exam = json.loads(args.exam.read_text())
    repo = args.repo.resolve()
    with TemporaryDirectory(prefix="continucare-second-holdout-") as temporary, bridge.hospital() as his:
        workspace = Path(temporary)
        (workspace / "clock").write_text(moment("07:05"))
        bridge.HERE = HERE
        db = workspace / "cases.sqlite"
        with bridge.process(repo, workspace, his, "learned", initialize=True) as (origin, code, clock, _, trace):
            controls = prepare(exam, repo, db, origin, code, clock)
            observations = []
            for question in exam["questions"]:
                values = payload(question, controls)
                with closing(bridge.client(origin, code)) as terminal:
                    before = snapshot(db)
                    offset = trace.stat().st_size
                    response = reply(terminal.post(bridge.QUESTION, json=values))
                    observations.append({"id": question["id"], "request": values, **response, "trace": transcript(trace, offset),
                                         "business_state_unchanged": snapshot(db) == before})
            browser_question = next(row for row in exam["questions"] if row["id"] == exam["protocol"]["browser_question"])
            before = snapshot(db)
            offset = trace.stat().st_size
            browser_result = browser(origin, code, payload(browser_question, controls))
            browser_result.update(id=browser_question["id"], trace=transcript(trace, offset),
                                  business_state_unchanged=snapshot(db) == before)
    runtime = {file.name: fingerprint(file) for pattern in ("ward_*.py", "pilot_handoff_register.py", "pilot_shift.py")
               for file in sorted((repo / "continucare_v2").glob(pattern))}
    report = {"seal_sha256": SEAL, "runtime_sha256": runtime, "harness_sha256": fingerprint(Path(__file__)),
              "observed": OBSERVED, "freeze": args.freeze, "entry": bridge.QUESTION, "actor_role": "terminal",
              "controls": controls, "observations": observations, "browser": browser_result}
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        traced(bridge.parse())
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--repo", type=Path, required=True)
        parser.add_argument("--freeze", required=True)
        parser.add_argument("--exam", type=Path, default=HERE / "frozen.json")
        parser.add_argument("--report", type=Path, required=True)
        run(parser.parse_args())
