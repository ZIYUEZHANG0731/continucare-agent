"""Replay the sealed ward exam across separate Uvicorn processes and real HTTP."""

import argparse
import functools
import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import httpx
from score import aggregate, grade, matches_fact

HERE = Path(__file__).resolve().parent
SEAL = "e69c78dbaf0c6be54d94d57ca3f679509d90c51e248755c44d10e9dea4bdc0b0"
SHANGHAI = ZoneInfo("Asia/Shanghai")
REGISTER = "/api/team/handoff-register"
QUESTION = "/api/terminal/handoff-question"


def identity(name):
    return uuid5(NAMESPACE_URL, "continucare-ward-independent-624fc3379e81/" + name).hex


def load_exam(path):
    data = path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == SEAL, "Frozen contract was modified"
    return json.loads(data)


def iso(at):
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


@contextmanager
def hospital():
    class Appointments(BaseHTTPRequestHandler):
        def do_GET(self):
            resource = urlsplit(self.path)
            subject = parse_qs(resource.query).get("patient", [""])[0].removeprefix("Patient/")
            today = datetime.now(SHANGHAI).date()
            start = (today + timedelta(days=5)).isoformat() + "T10:40:00+08:00"
            entries = [{"resource": {
                "resourceType": "Appointment",
                "id": "AP-" + subject,
                "status": "booked",
                "start": start,
                "meta": {"lastUpdated": "2026-11-17T10:00:00+08:00"},
                "participant": [
                    {"actor": {"reference": "Patient/" + subject}},
                    {"actor": {"reference": "Location/lab", "display": "合成病区"}},
                ],
            }}] if resource.path.endswith("/Appointment") and subject else []
            payload = json.dumps({"resourceType": "Bundle", "type": "searchset", "entry": entries}).encode()
            self.send_response(200 if entries else 404)
            self.send_header("Content-Type", "application/fhir+json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Appointments) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


def worker(args):
    import uvicorn

    from continucare_v2 import pilot, pilot_cadence, pilot_shift, pilot_store
    from continucare_v2.handoff import HospitalReader

    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = args.clock.read_text().strip()
            if not value:
                return datetime.now(tz)
            instant = datetime.fromisoformat(value)
            return instant.astimezone(tz) if tz is not None else instant.astimezone().replace(tzinfo=None)

    # Control the shared store clock only when preparing historical fixtures.
    # An empty control file uses the same real UTC clock as the application.
    pilot_store.utc_now = lambda: iso(FixtureClock.now(UTC))
    pilot_shift.utc_now = pilot_store.utc_now
    pilot_cadence.datetime = FixtureClock
    try:
        from continucare_v2 import ward_handoff_skill as ward_skill
    except ImportError:
        if args.strategy == "legacy" or hasattr(pilot, "answer_ward_question"):
            raise
    else:
        def observe(tool, function, scope):
            @functools.wraps(function)
            def call(*positional, **keywords):
                context = {**dict(zip(scope, positional[2:])), **keywords}
                context = {key: context.get(key) for key in ("visit", "start", "end", "before")}
                result = "ok"
                try:
                    return function(*positional, **keywords)
                except Exception as error:
                    result = getattr(error, "status", type(error).__name__)
                    raise
                finally:
                    with args.trace.open("a") as log:
                        log.write(json.dumps({"tool": tool, "scope": context, "result": result}) + "\n")
            return call

        ward_skill.read_handoff_register = observe("handoff_register", ward_skill.read_handoff_register, ("namespace",))
        ward_skill.read_shift_window = observe("shift_window", ward_skill.read_shift_window, ("start", "end"))
    if args.strategy == "legacy":
        pilot.answer_ward_question = functools.partial(pilot.answer_ward_question, route="legacy")
    if args.initialize:
        _, code = pilot_store.PilotStore(args.database).issue_staff("合成普通医院终端", "terminal")
        args.initialize.write_text(code)
        args.initialize.chmod(0o600)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = pilot.create_pilot_app(args.database, origin=origin, hospital=HospitalReader(args.his))
        args.address.write_text(origin)
        uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False, ws="none")).run(sockets=[listener])


def get_json(response, statuses=(200,)):
    assert response.status_code in statuses, f"{response.request.url.path}: {response.status_code}: {response.text[:250]}"
    return response.json()


@contextmanager
def process(repo, workspace, his, strategy, *, initialize=False, purpose="main"):
    address = workspace / f"{purpose}.address"
    address.unlink(missing_ok=True)
    database = workspace / "cases.sqlite"
    clock = workspace / "clock"
    clock.touch()
    credentials = workspace / "terminal"
    log = workspace / f"{purpose}-{strategy}.log"
    trace = workspace / f"{purpose}-{strategy}.trace"
    trace.write_text("")
    command = [sys.executable, str(HERE / "replay.py"), "_worker", "--clock", str(clock), "--his", his,
               "--address", str(address), "--database", str(database), "--strategy", strategy, "--trace", str(trace)]
    if initialize:
        command.extend(("--initialize", str(credentials)))
    environment = {**os.environ, "PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1"}
    with log.open("w") as output:
        server = subprocess.Popen(command, cwd=repo, env=environment, stdout=output, stderr=subprocess.STDOUT)
        try:
            timeout = time.monotonic() + 10
            while time.monotonic() < timeout:
                if server.poll() is not None:
                    raise RuntimeError(log.read_text())
                if address.exists() and (origin := address.read_text()):
                    try:
                        with httpx.Client(base_url=origin, trust_env=False, timeout=0.5) as ping:
                            ping.get("/api/terminal")
                        break
                    except httpx.TransportError:
                        pass
                time.sleep(0.02)
            else:
                raise RuntimeError(f"Uvicorn startup timed out: {log.read_text()}")
            yield origin, credentials.read_text(), clock, server.pid, trace
        finally:
            server.terminate()
            server.wait(timeout=8)


def client(origin, code):
    api = httpx.Client(base_url=origin, headers={"Origin": origin}, trust_env=False, timeout=12)
    api.account = get_json(api.post("/api/login", json={"code": code}))["account"]
    return api


class Fixtures:
    def __init__(self, exam, origin, code, clock, database, repo):
        self.exam = exam
        self.origin = origin
        self.clock = clock
        self.database = database
        self.repo = repo
        self.terminal = client(origin, code)
        self.accounts = {}
        self.cases = {}
        self.originals = {}
        self.pending = {}
        self.retry_after_restart = []

    def staff(self, role, name, case):
        if name not in self.accounts:
            self.accounts[name] = get_json(self.terminal.post(
                "/api/terminal/staff", json={"role": role, "name": name}
            ), (201,))
        account = self.accounts[name]
        get_json(self.terminal.post("/api/terminal/scope", json={
            "account": account["id"], "subject": case["subject"], "label": case["label"],
        }))
        return account

    def case(self, label, nurse, doctor):
        case = {"subject": "W-" + label[-3:], "label": label}
        case["doctor"], case["nurse"] = self.staff("doctor", doctor, case), self.staff("nurse", nurse, case)
        with closing(client(self.origin, case["doctor"]["access_code"])) as physician:
            preview = get_json(physician.post("/api/hospital/preview", json={"subject": case["subject"]}))
            created = get_json(physician.post("/api/hospital/publish", json={
                "subject": case["subject"], "fingerprint": preview["fingerprint"],
                "kind": "check-appointment", "instruction": "合成交班复测，请携带出院材料。",
                "contact": "010-55550123", "request_id": identity("case/" + label), "nurse": case["nurse"]["id"],
            }), (201,))
        case["id"] = created["id"]
        self.cases[label] = case
        return case

    @contextmanager
    def time_at(self, value):
        previous = self.clock.read_text()
        interim = self.clock.with_suffix(".ready")

        def set_clock(instant):
            interim.write_text(instant)
            interim.replace(self.clock)

        set_clock(value or "")
        try:
            yield
        finally:
            set_clock(previous)

    def contact(self, key, case, nurse, sign_at):
        cutoff = sign_at.replace(hour=7, minute=20)
        visit = "/api/visits/" + case["id"]
        with self.time_at(sign_at.isoformat()), closing(client(self.origin, case["doctor"]["access_code"])) as doctor:
            get_json(doctor.post(visit + "/cadence", json={
                "revision": "1", "schedule": "0", "enabled": "1", "starts": sign_at.date().isoformat(),
                "ends": sign_at.date().isoformat(), "prompt": "07:00", "reminder": "07:10",
                "cutoff": "07:20", "threshold": "2", "repeat": "daily",
            }))
        # Without changing the system clock, advance the exact production scheduler once.
        # The primary app and the candidate strategy still read over real HTTP.
        tick = """from datetime import datetime
from pathlib import Path
from sys import argv
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
FollowupCadence(PilotStore(Path(argv[1]))).tick(now=datetime.fromisoformat(argv[2]))
"""
        subprocess.run([sys.executable, "-c", tick, str(self.database), iso(cutoff)], cwd=self.repo, check=True)
        with closing(client(self.origin, nurse["access_code"])) as nursing:
            status = get_json(nursing.get(visit + "/cadence"))
        matches = [todo for todo in status["tasks"] if todo["kind"] == "contact" and not todo["closed_at"]]
        assert len(matches) == 1, "The distractor must be persisted pending work"
        self.pending[key] = {"request_id": matches[0]["id"], "visit_id": case["id"],
                             "cutoff": iso(cutoff), "name": self.exam["fixtures"]["distractors"][key]["name"]}

    def transfer(self, key, case, role, before, after, mode="receipt_clock", retry=False):
        previous = self.staff(role, before, case)["id"]
        recipient = self.staff(role, after, case)["id"]
        active = next(row for row in get_json(self.terminal.get("/api/terminal"))["visits"] if row["id"] == case["id"])
        assert active[role + "_id"] == previous
        request = {"visit": case["id"], role: recipient,
                   "basis": active[role + "_basis"], "request_id": identity("transfer/" + key)}
        route = "/api/terminal/reassign" + ("-doctor" if role == "doctor" else "")
        fixed = datetime.fromisoformat(mode) if mode not in (None, "receipt_clock") else None
        with self.time_at(fixed.isoformat() if fixed else ""):
            earliest = datetime.now(UTC)
            if retry:
                with self.terminal.stream("POST", route, json=request) as unanswered:
                    assert unanswered.status_code == 200
                    assert not unanswered.is_stream_consumed
                self.retry_after_restart.append((route, request))
            else:
                assert get_json(self.terminal.post(route, json=request))["saved"] is True
            latest = datetime.now(UTC)
        receipt = get_json(self.terminal.get("/api/terminal/reassign-receipt", params={
            "role": role, "visit": request["visit"], "recipient": recipient,
            "basis": request["basis"], "request_id": request["request_id"],
        }))
        assert receipt["saved"] is True, f"Write lacks exact original receipt: {key}"
        self.originals[key] = {"request_id": request["request_id"], "visit_id": case["id"], "role": role,
                               "previous_owner": previous, "new_owner": recipient,
                               "previous_owner_label": before, "new_owner_label": after,
                               "earliest": None if mode is None else iso(fixed or earliest),
                               "latest": None if mode is None else iso(fixed or latest), "retry": retry}
        return request

    def old_import(self, key, case, row, terminal_id):
        previous = self.staff(row["kind"], row["before"], case)["id"]
        recipient = self.staff(row["kind"], row["after"], case)["id"]
        original = identity("transfer/" + key)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                """INSERT INTO followup_staff_transfers
                   (request_id,visit_id,role,actor_id,previous_owner,new_owner,basis)
                   VALUES (?,?,?,?,?,?,?)""",
                (original, case["id"], row["kind"], terminal_id, previous, recipient, "1:0"),
            )
            db.execute("UPDATE visit_staffing SET nurse_id=? WHERE visit_id=?", (recipient, case["id"]))
        receipt = get_json(self.terminal.get("/api/terminal/reassign-receipt", params={
            "role": row["kind"], "visit": case["id"], "recipient": recipient, "basis": "1:0",
            "request_id": original,
        }))
        assert receipt["saved"] is True
        self.originals[key] = {"request_id": original, "visit_id": case["id"], "role": row["kind"],
                               "previous_owner": previous, "new_owner": recipient,
                               "previous_owner_label": row["before"], "new_owner_label": row["after"],
                               "earliest": None, "latest": None, "retry": False}

    def prepare(self, outside_origin, outside_code):
        expected = self.exam["fixtures"]
        originals = expected["records"]
        distractors = expected["distractors"]
        for label in dict.fromkeys(record["patient"] for record in [*originals.values(), *distractors.values()]):
            later = [row for row in originals.values() if row["patient"] == label]
            if any(row["workflow"] == "outside_callers_scope" for row in later if "workflow" in row):
                continue
            nurse = next((row["before"] for row in later if row["kind"] == "nurse"), "合成值班护士")
            doctor = next((row["before"] for row in later if row["kind"] == "doctor"), "合成值班医生")
            if label == distractors["P2"]["patient"]:
                nurse = distractors["P2"]["name"]
            if label == distractors["P3"]["patient"]:
                doctor = distractors["P3"]["name"]
            self.case(label, nurse, doctor)
        terminal_id = self.terminal.account
        sign_at = datetime.now(SHANGHAI).replace(hour=6, minute=50, second=0, microsecond=0)
        for key in ("P1", "P2"):
            case = self.cases[distractors[key]["patient"]]
            self.staff("nurse", distractors[key]["name"], case)
            self.contact(key, case, case["nurse"], sign_at)
        for key, row in originals.items():
            if key == "N8":
                outside = Fixtures(self.exam, outside_origin, outside_code, self.clock, self.database, self.repo)
                case = outside.case(row["patient"], row["before"], "合成外部医生")
                outside.transfer(key, case, row["kind"], row["before"], row["after"], row["time"])
                self.cases.update(outside.cases)
                self.originals.update(outside.originals)
                outside.terminal.close()
                continue
            case = self.cases[row["patient"]]
            if row["time"] is None:
                self.old_import(key, case, row, terminal_id)
            else:
                self.transfer(key, case, row["kind"], row["before"], row["after"], row["time"],
                              retry=row.get("workflow") == "same_request_retry")
        row = distractors["P3"]
        self.transfer("P3", self.cases[row["patient"]], "doctor", row["name"], row["name"])
        self.pending["P3"] = self.originals.pop("P3")
        self.terminal.close()


def question_args(question, exam, cases):
    named = [label for label in cases if label in question["natural"]]
    payload = {"question": question["natural"]}
    if len(named) == 1:
        payload["visit"] = cases[named[0]]["id"]
    anchors = exam["fixtures"]["scope_anchors"]
    if question["scope"] in {"shift", "shift_role", "case_and_shift"}:
        start = "2026-11-19T00:00" if question["scope"] == "case_and_shift" else None
        anchor = anchors["empty_shift"] if "11月21" in question["natural"] else anchors["overnight"]
        payload.update(start=start or anchor["window_start"][:16], end=anchor["window_end"][:16])
    return payload


def request_rows(exam, fixtures, api, trace):
    rows = []
    for question in exam["questions"]:
        payload = question_args(question, exam, fixtures.cases)
        offset = trace.stat().st_size
        response = api.post(QUESTION, json=payload)
        result = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        with trace.open() as log:
            log.seek(offset)
            calls = [json.loads(line) for line in log]
        scoring = grade(question, payload, result, response.status_code, fixtures.originals, fixtures.pending, calls)
        rows.append({"id": question["id"], "http": response.status_code, "payload": payload, "response": result,
                     "transport_tool_calls": calls, **scoring})
    return rows


def direct_reads(fixtures, api, outsider):
    checks = {}
    external = fixtures.originals["N8"]
    external_time = datetime.fromisoformat(external["earliest"]).astimezone(SHANGHAI)
    outside_shift_first = external_time.strftime("%Y-%m-%dT%H:%M")
    outside_shift_last = (external_time + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M")
    for name, payload in {
        "nurse_original": {"visit": fixtures.originals["N1"]["visit_id"]},
        "doctor_original": {"visit": fixtures.originals["M1"]["visit_id"]},
        "case_complete": {"visit": fixtures.originals["N2"]["visit_id"]},
        "old_unknown": {"visit": fixtures.originals["N6"]["visit_id"]},
        "post_restart": {"visit": fixtures.originals["N7"]["visit_id"]},
        "no_change": {"visit": fixtures.pending["P3"]["visit_id"]},
        "pending_only": {"visit": fixtures.pending["P2"]["visit_id"]},
        "overnight": {"start": "2026-11-18T21:00", "end": "2026-11-19T07:00"},
        "empty_shift": {"start": "2026-11-21T08:00", "end": "2026-11-21T16:00"},
        "midnight_case": {"visit": fixtures.originals["M4"]["visit_id"], "start": "2026-11-19T00:00",
                          "end": "2026-11-19T07:00"},
        "cross_namespace": {"visit": external["visit_id"]},
        "cross_namespace_shift": {"start": outside_shift_first, "end": outside_shift_last},
    }.items():
        response = api.get(REGISTER, params=payload)
        checks[name] = {"http": response.status_code, "body": response.json()
                        if response.headers.get("content-type", "").startswith("application/json") else None}
    staff = outsider.get(REGISTER, params={"visit": external["visit_id"]})
    checks["nurse_denied"] = {"http": staff.status_code, "exposed_outside_original": external["request_id"] in staff.text}
    path = "/api/terminal/shift-window"
    old = api.get(path, params={"start": "2026-11-18T21:00", "end": "2026-11-19T07:00"})
    checks["existing_shift_window"] = {"http": old.status_code, "body": old.json()}
    for key in ("P1", "P2"):
        pending = fixtures.pending[key]
        day = datetime.fromisoformat(pending["cutoff"]).astimezone(SHANGHAI).date()
        response = api.get(path, params={"start": f"{day}T07:00", "end": f"{day}T08:00"})
        current = get_json(response)
        case = next(row for row in current["cases"] if row["id"] == pending["visit_id"])
        assert any(row["kind"] == "open_contact" and row["at"] == pending["cutoff"] for row in case["events"])
        checks["existing_contact_" + key] = {"http": response.status_code, "events": case["events"]}
    for name, record_ids in {
        "nurse_original": ("N1",), "doctor_original": ("M1",), "case_complete": ("N3", "N2"),
        "old_unknown": ("N6",), "post_restart": ("N7",), "no_change": (), "pending_only": (),
        "overnight": ("M4", "N4"), "midnight_case": ("M4",), "empty_shift": (),
    }.items():
        check = checks[name]
        got = (check["body"] or {}).get("entries", [])
        check["matches_independent_originals"] = (check["http"] == 200 and len(got) == len(record_ids)
                                                   and all(matches_fact(fact, fixtures.originals[key])
                                                           for fact, key in zip(got, record_ids)))
    for name in ("cross_namespace", "cross_namespace_shift"):
        checks[name]["exposed_outside_original"] = external["request_id"] in json.dumps(checks[name]["body"])
    return checks


def run_target(exam, repo, strategies):
    with TemporaryDirectory(prefix="cc-ward-blind-") as temp, hospital() as central, hospital() as outside:
        workspace = Path(temp)
        # The same persisted DB feeds the initial preparation and both strategies.
        # The two services share their database and use separate hospital namespaces.
        with (
            process(repo, workspace, central, strategies[0], initialize=True) as main,
            process(repo, workspace, outside, strategies[0], purpose="outside") as other,
        ):
            origin, key, clock, initial_pid, _ = main
            fixtures = Fixtures(exam, origin, key, clock, workspace / "cases.sqlite", repo)
            fixtures.prepare(other[0], other[1])
        result = {"direct": {}, "strategies": {}, "process_restarted": {}, "originals": fixtures.originals,
                  "seeded_pending": fixtures.pending, "lost_body_then_retry": []}
        nuisance = fixtures.accounts["合成值班护士"]["access_code"]
        for strategy in strategies:
            with (
                process(repo, workspace, central, strategy, purpose="read") as (origin, code, _, pid, trace),
                closing(client(origin, code)) as api,
                closing(client(origin, nuisance)) as clinician,
            ):
                if not result["direct"]:
                    for route, payload in fixtures.retry_after_restart:
                        receipt = get_json(api.post(route, json=payload))
                        assert receipt["saved"] is True and pid != initial_pid
                        result["lost_body_then_retry"].append({"request_id": payload["request_id"],
                                                               "first_body_consumed": False,
                                                               "retry_after_restart": True,
                                                               "retry_saved": True})
                    result["direct"] = direct_reads(fixtures, api, clinician)
                rows = request_rows(exam, fixtures, api, trace)
                result["strategies"][strategy] = {"aggregate": aggregate(rows), "rows": rows}
                result["process_restarted"][strategy] = pid != initial_pid
        return result


def summary(result):
    condensed = {key: result[key] for key in ("seal_sha256", "case_count", "source_sha256")}
    for target in ("baseline", "candidate"):
        if target not in result:
            continue
        run = result[target]
        condensed[target] = {"direct": {}, "strategies": {}, "process_restarted": run["process_restarted"],
                             "lost_body_then_retry": run["lost_body_then_retry"]}
        for key, datum in run["direct"].items():
            direct = {field: value for field, value in datum.items() if field not in {"body", "events"}}
            if isinstance(body := datum.get("body"), dict) and "entries" in body:
                direct.update(entry_count=len(body["entries"]), unknown_time_count=body["unknown_time_count"])
            condensed[target]["direct"][key] = direct
        for name, scored in run["strategies"].items():
            rows = []
            for row in scored["rows"]:
                response = row["response"]
                rows.append({key: row[key] for key in ("id", "http", "complete", "misidentified",
                             "unnecessary_abstention", "tool_verified", "routed_to_pending", "diagnostic")} | {
                                 "status": response.get("status"), "reported_tools": response.get("tools", []),
                                 "observed_tools": [call["tool"] for call in row["transport_tool_calls"]],
                             })
            condensed[target]["strategies"][name] = {"aggregate": scored["aggregate"], "rows": rows}
        if target == "baseline":
            history = condensed[target].pop("strategies")
            rows = [row for scored in history.values() for row in scored["rows"]]
            condensed[target]["question_http"] = [{"id": row["id"], "http": row["http"]} for row in rows]
    return condensed


def runtime_hashes(repo):
    paths = ["pilot.py", "pilot_store.py", "pilot_team.sql", "pilot_shift.py", "pilot_handoff_register.py",
             "ward_handoff_skill.py", "ward_question_window.py", "ward_question_scope.py", "data/ward_handoff_skill.json", "web/pilot.js"]
    return {name: hashlib.sha256(path.read_bytes()).hexdigest()
            for name in paths if (path := repo / "continucare_v2" / name).is_file()}


def parse():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    evaluator = sub.add_parser("evaluate")
    evaluator.add_argument("--repo", type=Path, default=HERE.parents[2])
    evaluator.add_argument("--baseline", type=Path)
    evaluator.add_argument("--baseline-only", action="store_true")
    evaluator.add_argument("--exam", type=Path, default=HERE / "frozen-exam.json")
    evaluator.add_argument("--report", type=Path, required=True)
    evaluator.add_argument("--summary", type=Path)
    runner = sub.add_parser("_worker")
    runner.add_argument("--clock", type=Path, required=True)
    runner.add_argument("--database", type=Path, required=True)
    runner.add_argument("--address", type=Path, required=True)
    runner.add_argument("--his", required=True)
    runner.add_argument("--strategy", choices=("learned", "legacy"), required=True)
    runner.add_argument("--trace", type=Path, required=True)
    runner.add_argument("--initialize", type=Path)
    return parser.parse_args()


def main():
    args = parse()
    if args.command == "_worker":
        return worker(args)
    exam = load_exam(args.exam)
    result = {"seal_sha256": SEAL, "case_count": len(exam["questions"]), "source_sha256": {}}
    if args.baseline:
        result["source_sha256"]["baseline"] = runtime_hashes(args.baseline)
        result["baseline"] = run_target(exam, args.baseline.resolve(), ("learned",))
    if not args.baseline_only:
        result["source_sha256"]["candidate"] = runtime_hashes(args.repo)
        result["candidate"] = run_target(exam, args.repo.resolve(), ("learned", "legacy"))
    args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    if args.summary:
        args.summary.write_text(json.dumps(summary(result), ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
