"""Prepare separate synthetic terminal environments via the live application."""

import json
import socket
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import httpx
import uvicorn
from continucare_v2 import handoff, pilot_cadence, pilot_store, store
from continucare_v2.handoff import HospitalReader
from continucare_v2.handoff_bench import appointment, bundle
from continucare_v2.pilot import create_pilot_app


@contextmanager
def local_hospital(day):
    class Fhir(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            if not self.path.startswith("/r4/Appointment?"):
                self.send_error(404)
                return
            record = appointment(
                "AP-SYNTHETIC", patient="TEST-A", start=day + "T09:40:00+08:00"
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/fhir+json")
            self.end_headers()
            self.wfile.write(json.dumps(bundle(record)).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Fhir) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield HospitalReader(f"http://127.0.0.1:{server.server_port}/r4")
        finally:
            server.shutdown()
            worker.join()


@contextmanager
def serve(database, hospital):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_pilot_app(database, origin=origin, hospital=hospital)
        # Deterministic clock and no worker interference while preparing fixtures.
        server = uvicorn.Server(
            uvicorn.Config(
                app, lifespan="off", ws="none", log_level="error", access_log=False
            )
        )
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 6
            while not server.started:
                if not worker.is_alive() or monotonic() >= deadline:
                    raise RuntimeError("Synthetic pilot did not start")
                sleep(0.01)
            yield origin
        finally:
            server.should_exit = True
            worker.join(timeout=6)
            if worker.is_alive():
                raise RuntimeError("Synthetic pilot did not stop")


class Clock(datetime):
    current: datetime | None = None

    @classmethod
    def now(cls, tz=None):
        current = cls.current
        if current is None:
            raise RuntimeError("Synthetic clock was not initialized")
        return current.astimezone(tz) if tz else current.replace(tzinfo=None)


@dataclass(frozen=True)
class Task:
    name: str
    goal: str
    inputs: dict
    expected: tuple | None


class Ward:
    def __init__(self, directory, *, day, population):
        self.database = directory / "synthetic.sqlite"
        self.day = day
        self.population = population
        self.appointment = (
            (datetime.fromisoformat(day) + timedelta(days=8)).date().isoformat()
        )
        self.people = {}
        self.owner = {}
        self.signed = {}
        self.shift_entries = {}
        self.revoked = set()

    def api(self, role, path, fields=None, *, status=200):
        client = self.people[role][1]
        response = (
            client.get(path) if fields is None else client.post(path, json=fields)
        )
        if response.status_code != status:
            raise RuntimeError(
                f"Fixture {path.split('?')[0]} returned HTTP {response.status_code}, expected {status}"
            )
        return response.json()

    def client(self, code, *, invite=False):
        api = self.stack.enter_context(
            httpx.Client(
                base_url=self.origin,
                headers={"Origin": self.origin},
                timeout=10,
                trust_env=False,
            )
        )
        response = api.post(
            "/api/invite" if invite else "/api/login", json={"code": code}
        )
        response.raise_for_status()
        if not invite:
            api.headers["X-Continu-Actor"] = response.json()["account"]
        return api

    def staff(self, label, role):
        account = self.api(
            "terminal",
            "/api/terminal/staff",
            {"name": "合成" + label, "role": role},
            status=201,
        )
        self.people[label] = account["id"], self.client(account["access_code"])

    @contextmanager
    def online(self, *, seed=True):
        Clock.current = datetime.fromisoformat(self.day + "T08:00").replace(
            tzinfo=pilot_cadence.SHANGHAI
        )
        bootstrap = pilot_store.PilotStore(self.database)
        terminal_id, self.terminal_code = bootstrap.issue_staff(
            "合成普通终端", "terminal"
        )
        with ExitStack() as self.stack:
            for module in (store, pilot_store, pilot_cadence, handoff):
                self.stack.enter_context(patch.object(module, "datetime", Clock))
            hospital = self.stack.enter_context(local_hospital(self.appointment))
            self.origin = self.stack.enter_context(serve(self.database, hospital))
            self.people["terminal"] = terminal_id, self.client(self.terminal_code)
            for label, role in (
                ("doc", "doctor"),
                ("doc_next", "doctor"),
                ("doc_final", "doctor"),
                ("day", "nurse"),
                ("evening", "nurse"),
                ("night", "nurse"),
                ("shift", "nurse"),
            ):
                self.staff(label, role)
            if seed:
                self.prepare()
            yield self

    def fields(self):
        return {
            "kind": "check-appointment",
            "instruction": "合成随访安排。",
            "contact": "合成门诊科室",
        }

    def advance(self):
        current = Clock.current
        if current is None:
            raise RuntimeError("Synthetic clock was not initialized")
        Clock.current = current + timedelta(seconds=30)
        return pilot_cadence.stamp(Clock.current)

    def publish(self, *, nurse="day", hospital=False):
        nurse_id = self.people[nurse][0]
        mode = "hospital" if hospital else "manual"
        if hospital:
            payload = {"subject": "TEST-A", "label": "合成院内预约"}
            for role in ("doc", nurse):
                self.api(
                    "terminal",
                    "/api/terminal/scope",
                    {**payload, "account": self.people[role][0]},
                )
            preview = self.api(
                "doc", "/api/hospital/preview", {"subject": payload["subject"]}
            )
            fields = {
                "subject": payload["subject"],
                "fingerprint": preview["fingerprint"],
            }
            route = "/api/hospital/publish"
        else:
            fields = {
                "appointment": self.appointment,
                "label": "合成随访",
                "provenance": "合成签发",
            }
            route = "/api/visits"
        at = self.advance()
        visit = self.api(
            "doc",
            route,
            {**self.fields(), **fields, "nurse": nurse_id, "request_id": uuid4().hex},
            status=201,
        )["id"]
        self.owner[visit] = {"doctor": self.people["doc"][0], "nurse": nurse_id}
        self.signed[visit] = [(at, mode)]
        return visit

    def revise(self, visit, until):
        existing = self.signed[visit]
        for revision in range(len(existing), until):
            at = self.advance()
            self.api(
                "doc",
                f"/api/visits/{visit}/revise",
                {
                    **self.fields(),
                    "appointment": self.appointment,
                    "provenance": "另一次合成签发",
                    "revision": str(revision),
                    "was_withdrawn": "0",
                },
            )
            existing.append((at, "manual"))

    def schedule(self, visit, cutoff, *, nurse):
        route = f"/api/visits/{visit}"
        result = self.api(
            nurse, route + "/deliver", {"revision": "1", "request_id": uuid4().hex}
        )
        self.client(result["access_code"], invite=True).get(route).raise_for_status()
        self.api(
            "doc",
            route + "/cadence",
            {
                "revision": "1",
                "schedule": "0",
                "enabled": "1",
                "starts": self.day,
                "ends": self.day,
                "prompt": "09:00",
                "reminder": "12:00",
                "cutoff": cutoff,
                "threshold": "2",
                "repeat": "daily",
            },
        )
        self.shift_entries[visit] = cutoff

    def transfer(self, visit, role, to):
        row = next(
            item
            for item in self.api("terminal", "/api/terminal")["visits"]
            if item["id"] == visit
        )
        marker = {
            "visit": visit,
            "role": role,
            "recipient": self.people[to][0],
            "basis": row[role + "_basis"],
            "request_id": uuid4().hex,
        }
        fields = {
            "visit": visit,
            role: marker["recipient"],
            "basis": marker["basis"],
            "request_id": marker["request_id"],
        }
        route = "/api/terminal/reassign" + ("-doctor" if role == "doctor" else "")
        self.api("terminal", route, fields)
        self.owner[visit][role] = marker["recipient"]
        return marker

    def revoke(self, label):
        account = self.people[label][0]
        self.api("terminal", "/api/terminal/revoke", {"account": account})
        self.revoked.add(account)

    def prepare(self):
        self.history = self.publish()
        self.revise(self.history, 19 if self.population == 12 else 39)
        self.external = self.publish(nurse="evening", hospital=True)
        self.nurse_case = self.publish()
        self.nurse_marker = self.transfer(self.nurse_case, "nurse", "evening")
        self.transfer(self.nurse_case, "nurse", "night")
        self.doctor_case = self.publish()
        self.doctor_marker = self.transfer(self.doctor_case, "doctor", "doc_next")
        self.closing_case = self.publish()
        self.closing_marker = self.transfer(self.closing_case, "nurse", "evening")
        self.shift_start = None
        for cutoff, nurse in (
            ("16:30", "shift"),
            ("17:00", "shift"),
            ("17:30", "day"),
            ("18:00", "shift"),
        ):
            visit = self.publish(nurse=nurse)
            self.schedule(visit, cutoff, nurse=nurse)
            if cutoff == "17:00":
                self.shift_start = visit
        for _ in range(self.population - len(self.signed)):
            self.publish()
        self.revoke("shift")

    def tasks(self, *, train=False, second=False):
        history_target = (
            (4 if not second else 3) if train else (2 if not second else 11)
        )
        history_latest = len(self.signed[self.history])
        inputs = {"number": self.history[:12].upper(), "source": "all"}
        history = [
            Task(
                "history_old",
                "revision",
                {**inputs, "revision": history_target},
                self.signed[self.history][history_target - 1],
            ),
            Task(
                "history_latest",
                "revision",
                {**inputs, "revision": history_latest},
                self.signed[self.history][-1],
            ),
            Task(
                "history_hospital",
                "revision",
                {"number": self.external, "source": "hospital", "revision": 1},
                self.signed[self.external][0],
            ),
            Task(
                "history_wrong_source",
                "revision",
                {**inputs, "source": "hospital", "revision": history_target},
                None,
            ),
            Task(
                "history_missing_revision",
                "revision",
                {**inputs, "revision": history_latest + 5},
                None,
            ),
            Task(
                "history_unknown_case",
                "revision",
                {**inputs, "number": "0" * 12, "revision": 1},
                None,
            ),
        ]
        if not train:
            extra = 21
            history.append(
                Task(
                    "history_middle",
                    "revision",
                    {**inputs, "revision": extra},
                    self.signed[self.history][extra - 1],
                )
            )
        receipts = [
            self.receipt("nurse_receipt", self.nurse_marker),
            self.receipt("doctor_receipt", self.doctor_marker),
            self.receipt("closing_receipt", self.closing_marker, current=not second),
            self.receipt(
                "unconfirmed_receipt",
                {**self.nurse_marker, "request_id": uuid4().hex},
                confirmed=False,
            ),
            self.receipt(
                "partial_receipt",
                {"request_id": self.doctor_marker["request_id"]},
                confirmed=False,
            ),
        ]
        windows = [
            self.window("shift_boundary_start", "17:00", "18:00"),
            self.window("shift_before", "16:30", "17:00"),
            self.window("shift_boundary_end", "18:00", "18:30"),
            self.window("shift_empty", "13:00", "13:30"),
            self.window("shift_invalid", "18:00", "17:00"),
        ]
        return history + receipts + windows

    def receipt(self, name, marker, *, confirmed=True, current=True):
        expected = (
            (marker["recipient"], self.owner[marker["visit"]][marker["role"]])
            if confirmed and current
            else None
        )
        return Task(name, "ownership", marker, expected)

    def window(self, name, first, last):
        expected = None
        if first < last:
            available = {
                self.people[role][0] for role in ("day", "evening", "night", "shift")
            } - self.revoked
            expected = tuple(
                sorted(
                    visit
                    for visit, cutoff in self.shift_entries.items()
                    if first <= cutoff < last
                    and self.owner[visit]["nurse"] in self.revoked
                    and available
                )
            )
        return Task(
            name,
            "shift",
            {"start": self.day + "T" + first, "end": self.day + "T" + last},
            expected,
        )

    def change(self):
        self.revise(self.history, len(self.signed[self.history]) + 3)
        self.transfer(self.nurse_case, "nurse", "day")
        self.transfer(self.doctor_case, "doctor", "doc_final")
        self.transfer(self.shift_start, "nurse", "evening")
        self.api("doc", f"/api/visits/{self.closing_case}/cancel", {"revision": "1"})
