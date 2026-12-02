"""Independent synthetic date-receipt workflows through real loopback HTTP."""

import json
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4
from zoneinfo import ZoneInfo

from continucare_v2.pilot_store import PilotStore

HERE = Path(__file__).resolve().parent
SHANGHAI = ZoneInfo("Asia/Shanghai")
SUBJECT = "SYNTH-DATE-A"
PROJECTION = {"X-Continu-View": "patient-current-plan"}
COMMON = {"kind": "check-appointment", "instruction": "合成资料袋请带纸面凭条。", "contact": "012-55550123"}


class BrowserSession:
    def __init__(self):
        self.client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        self.origin = ""

    def call(self, route, *, data=None, status=200, headers=None, **query):
        body = json.dumps(data).encode() if data is not None else None
        if query:
            route += "?" + urlencode(query)
        options = {"Origin": self.origin, **(headers or {})}
        if body is not None:
            options["Content-Type"] = "application/json"
        request = Request(self.origin + route, data=body, headers=options)
        try:
            response = self.client.open(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            actual = response.code
            raw = response.read()
        assert actual == status, f"{request.get_method()} {urlsplit(route).path} expected {status}, got {actual}"
        if status < 300:
            return json.loads(raw) if raw else None
        return None


@contextmanager
def app_server(database, clock, hospital):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        args = [sys.executable, str(HERE / "serve.py"), str(database), str(clock), origin, str(listener.fileno())]
        if hospital:
            args.append(hospital.origin)
        process = subprocess.Popen(args, pass_fds=(listener.fileno(),), stdout=subprocess.DEVNULL)
    try:
        probe = build_opener(ProxyHandler({}))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Pilot service exited at startup as {process.returncode}")
            try:
                with probe.open(origin + "/healthz", timeout=0.5) as response:
                    if response.status == 200:
                        break
            except (URLError, TimeoutError):
                time.sleep(0.04)
        else:
            raise RuntimeError("Loopback application did not become ready.")
        yield origin
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)


class HospitalFixture:
    def __init__(self):
        self.day = ""
        self.origin = ""

    @contextmanager
    def serve(self):
        def requested_day():
            return self.day

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if urlsplit(self.path).path != "/Appointment":
                    self.send_error(404)
                    return
                start = requested_day() + "T09:25:00+08:00"
                payload = {"resourceType": "Bundle", "type": "searchset", "entry": [{"resource": {
                    "resourceType": "Appointment", "id": "SYNTH-DATE-APPOINTMENT", "status": "booked",
                    "start": start, "meta": {"lastUpdated": start},
                    "participant": [{"actor": {"reference": "Patient/" + SUBJECT}},
                                    {"actor": {"reference": "Location/SYNTH-DOOR", "display": "合成门诊入口"}}],
                }}]}
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/fhir+json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            self.origin = f"http://127.0.0.1:{server.server_address[1]}"
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.04}, daemon=True)
            thread.start()
            try:
                yield self
            finally:
                server.shutdown()
                thread.join(timeout=2)


class Case:
    def __init__(self, folder, stack, hospital=None):
        self.hospital = hospital
        self.database = folder / "pilot.sqlite"
        self.clock = folder / "clock.txt"
        self.epoch = datetime.now(UTC).replace(microsecond=0)
        self.day = self.epoch.astimezone(SHANGHAI).date() + timedelta(days=7)
        self.live = stack.enter_context(ExitStack())
        self.sessions = {role: BrowserSession() for role in ("patient", "doctor", "nurse", "terminal")}
        self.patient = self.sessions["patient"]
        self.at(0)
        store = PilotStore(self.database)
        staff = {role: store.issue_staff("合成" + label, role)
                 for role, label in (("doctor", "医生"), ("nurse", "护士"), ("terminal", "终端"))}
        self.nurse_id = staff["nurse"][0]
        self.restart()
        for role, (_, code) in staff.items():
            self.sessions[role].call("/api/login", data={"code": code})
        if hospital:
            self.hospital.day = self.day.isoformat()
            for identity in (staff["doctor"][0], self.nurse_id):
                self.scope(identity, "合成门诊病例用于核对")
            preview = self.sessions["doctor"].call("/api/hospital/preview", data={"subject": SUBJECT})
            created = self.sessions["doctor"].call("/api/hospital/publish", status=201, data={
                **COMMON, "subject": SUBJECT, "fingerprint": preview["fingerprint"],
                "nurse": self.nurse_id, "request_id": uuid4().hex,
            })
        else:
            created = self.sessions["doctor"].call("/api/visits", status=201, data={
                **self.plan(self.day), "label": "合成签发历史病例", "nurse": self.nurse_id, "request_id": uuid4().hex,
            })
        self.visit = created["id"]
        self.path = "/api/visits/" + self.visit
        self.revision = 1
        self.first_sign = self.at(0)
        self.invite()

    def at(self, milliseconds):
        stamp = (self.epoch + timedelta(milliseconds=milliseconds)).isoformat(timespec="milliseconds")
        next_clock = self.clock.with_suffix(".pending")
        next_clock.write_text(stamp + "\n", encoding="ascii")
        next_clock.replace(self.clock)
        return stamp

    def restart(self):
        self.live.close()
        address = self.live.enter_context(app_server(self.database, self.clock, self.hospital))
        for client in self.sessions.values():
            client.origin = address

    @staticmethod
    def plan(day):
        return {**COMMON, "appointment": day.isoformat(), "provenance": "合成纸面签发记录"}

    def invite_code(self):
        return self.sessions["nurse"].call(self.path + "/deliver", data={
            "revision": str(self.revision), "request_id": uuid4().hex,
        })["access_code"]

    def invite(self):
        self.patient.call("/api/invite", data={"code": self.invite_code()})

    def sign(self, *, resumed=False):
        day = self.day + timedelta(days=self.revision)
        doctor = self.sessions["doctor"]
        if self.hospital:
            self.hospital.day = day.isoformat()
            preview = doctor.call(self.path + "/preview-his", data={"revision": str(self.revision)})
            doctor.call(self.path + "/refresh-his", data={
                **COMMON, "revision": str(self.revision), "fingerprint": preview["fingerprint"],
            })
        else:
            doctor.call(self.path + "/revise", data={
                **self.plan(day), "revision": str(self.revision), "was_withdrawn": "1" if resumed else "0",
            })
        self.revision += 1

    def scope(self, identity, label):
        self.sessions["terminal"].call("/api/terminal/scope", data={
            "account": identity, "subject": SUBJECT, "label": label,
        })

    def displayed(self):
        plan = self.patient.call(self.path, headers=PROJECTION)
        expected = (self.day + timedelta(days=self.revision - 1)).isoformat()
        assert plan["slot"]["day"] == expected
        return {"revision": str(self.revision), "proof": plan["plan_display_proof"]}

    def write(self, packet, status=204):
        self.patient.call(self.path + "/plan-history", data=packet, status=status)

    def entries(self):
        return self.patient.call(self.path + "/plan-history", revision=self.revision)["entries"]

    def original_entry(self):
        return {"appointment": self.day.isoformat(), "published_at": self.first_sign,
                "source": "hospital" if self.hospital else "manual"}


def current_and_unviewed(case):
    current = case.displayed()
    case.write(current)
    assert case.entries() == []
    case.at(20)
    case.sign()
    assert case.entries() == [case.original_entry()]
    # A projection without the displayed-date acknowledgement must still stay out of history.
    case.displayed()
    case.patient.call(case.path)
    case.at(40)
    case.sign()
    assert case.entries() == [case.original_entry()]


def delayed_within_window(case):
    held = case.displayed()
    case.at(1_100)
    case.sign()
    assert case.entries() == []
    case.at(2_250)
    case.write(held)
    assert case.entries() == [case.original_entry()]


def exact_first_deadline(case):
    held = case.displayed()
    case.at(4_070)
    case.sign()
    case.at(304_070)
    case.write(held)
    assert case.entries() == [case.original_entry()]


def one_millisecond_too_late(case):
    held = case.displayed()
    case.at(3_240)
    case.sign()
    case.at(303_241)
    case.write(held, 409)
    assert case.entries() == []


def consecutive_signings(case):
    held = case.displayed()
    case.at(1_310)
    case.sign()
    case.at(297_005)
    case.sign()
    case.at(301_311)
    case.write(held, 409)
    assert case.entries() == []


def exact_proof_and_invitation(case):
    held = case.displayed()
    case.at(50)
    case.sign()
    case.write({**held, "revision": "2"}, 409)
    assert case.entries() == []
    invite = case.invite_code()
    case.write(held, 401)
    case.patient.call("/api/invite", data={"code": invite})
    case.write(held, 409)
    assert case.entries() == []


def restart_and_idempotence(case):
    held = case.displayed()
    case.at(55)
    case.sign()
    case.restart()
    first_receipt = case.at(70)
    case.write(held)
    assert case.entries() == [case.original_entry()]
    case.at(310_500)
    case.restart()
    case.write(held)
    assert case.entries() == [case.original_entry()]
    with closing(sqlite3.connect(case.database)) as db:
        rows = db.execute("SELECT displayed_at FROM followup_plan_displays WHERE visit_id=?", (case.visit,)).fetchall()
    assert rows == [(first_receipt,)], "A repeat must keep the initial persisted server receipt"


def stopped_then_resumed(case):
    held = case.displayed()
    case.sessions["doctor"].call(case.path + "/cancel", data={"revision": "1"})
    case.write(held, 409)
    case.at(10_550)
    case.sign(resumed=True)
    assert case.entries() == []
    case.write(held)
    assert case.entries() == [case.original_entry()]


def hospital_current_authorization(case):
    held = case.displayed()
    case.at(300)
    case.sign()
    case.scope(case.nurse_id, "")
    case.write(held, 409)
    assert case.entries() == []
    case.scope(case.nurse_id, "合成授权恢复")
    case.at(575)
    case.write(held)
    assert case.entries() == [case.original_entry()]


def hospital_historical_subject(case):
    held = case.displayed()
    case.at(900)
    case.sign()

    # Simulate inconsistent imported signed history in the throwaway fixture.
    def replace_historical_source(namespace, subject):
        with closing(sqlite3.connect(case.database)) as db, db:
            trigger = "frozen_hospital_plan_sources_update"
            old = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (trigger,)).fetchone()[0]
            db.execute("BEGIN IMMEDIATE")
            db.execute("DROP TRIGGER " + trigger)
            db.execute(
                """UPDATE hospital_plan_sources
                   SET namespace=?, subject=?, data=json_set(data,'$.namespace',?,'$.subject',?)
                   WHERE visit_id=? AND revision=1""",
                (namespace, subject, namespace, subject, case.visit),
            )
            db.execute(old)

    with closing(sqlite3.connect(case.database)) as db:
        current_namespace = db.execute(
            "SELECT namespace FROM hospital_plan_sources WHERE visit_id=? AND revision=2", (case.visit,),
        ).fetchone()[0]
    case.at(1_200)
    replace_historical_source("other-synthetic-hospital", SUBJECT)
    case.write(held, 409)
    assert case.entries() == []
    replace_historical_source(current_namespace, "SYNTH-DATE-B")
    case.write(held, 409)
    assert case.entries() == []


WORKFLOWS = (
    (current_and_unviewed, False),
    (delayed_within_window, False),
    (exact_first_deadline, False),
    (one_millisecond_too_late, False),
    (consecutive_signings, False),
    (exact_proof_and_invitation, False),
    (restart_and_idempotence, False),
    (stopped_then_resumed, False),
    (hospital_current_authorization, True),
    (hospital_historical_subject, True),
)


def main():
    passed = 0
    for workflow, needs_hospital in WORKFLOWS:
        with TemporaryDirectory(prefix="synthetic-display-") as folder, ExitStack() as stack:
            hospital = stack.enter_context(HospitalFixture().serve()) if needs_hospital else None
            case = Case(Path(folder), stack, hospital)
            try:
                workflow(case)
            except AssertionError as problem:
                print(f"FAIL {workflow.__name__} {problem}", flush=True)
            else:
                passed += 1
                print(f"PASS {workflow.__name__}", flush=True)
    print(f"workflows={passed}/{len(WORKFLOWS)}", flush=True)
    raise SystemExit(0 if passed == len(WORKFLOWS) else 1)


if __name__ == "__main__":
    main()
