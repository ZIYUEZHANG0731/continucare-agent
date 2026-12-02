"""Run six independent follow-up workflows on the real loopback HTTP app."""

import json
import socket
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

import uvicorn

from continucare_v2 import pilot, pilot_cadence, pilot_store, store

SHANGHAI = pilot_cadence.SHANGHAI


class Client:
    def __init__(self, origin):
        self.origin = origin
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def expect(self, status, path, fields=None):
        body = None if fields is None else json.dumps(fields).encode()
        request = Request(self.origin + path, data=body, headers={
            "Origin": self.origin, "Content-Type": "application/json",
        })
        try:
            response = self.opener.open(request, timeout=5)
        except HTTPError as problem:
            response = problem
        with response:
            assert response.code == status, f"{path.split('?')[0]} returned HTTP {response.code}, expected {status}"
            return json.load(response)


@contextmanager
def serve(database):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = pilot.create_pilot_app(database, origin=origin)
        # Drive the real worker explicitly to distinguish transfer/tick order.
        config = uvicorn.Config(app, lifespan="off", log_level="error", access_log=False, ws="none")
        server = uvicorn.Server(config)
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 6
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Follow-up server did not start")
                time.sleep(0.01)
            yield origin
        finally:
            server.should_exit = True
            thread.join(timeout=6)
            if thread.is_alive():
                raise RuntimeError("Follow-up server did not stop")


class Shift:
    def __init__(self, database):
        self.database = database
        self.clock = datetime(2026, 12, 3, 8, tzinfo=SHANGHAI)
        self.day = self.clock.date().isoformat()
        self.clients = []

    @contextmanager
    def time_control(self):
        shift = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return shift.clock.astimezone(tz) if tz else shift.clock.replace(tzinfo=None)

        with (patch.object(store, "datetime", Clock),
              patch.object(pilot_store, "datetime", Clock),
              patch.object(pilot_cadence, "datetime", Clock)):
            yield

    @contextmanager
    def online(self):
        with serve(self.database) as self.origin:
            for client in self.clients:
                client.origin = self.origin
            yield

    def client(self):
        client = Client(self.origin)
        self.clients.append(client)
        return client

    def prepare(self):
        fixture_store = pilot_store.PilotStore(self.database)
        self.worker = pilot_cadence.FollowupCadence(fixture_store)
        self.terminal = self.client()
        _, code = fixture_store.issue_staff("合成交班终端", "terminal")
        self.terminal.expect(200, "/api/login", {"code": code})
        self.doctor, self.doctor_id = self.staff("合成医生", "doctor")
        self.old, self.old_id = self.staff("合成原班护士", "nurse")
        self.new, self.new_id = self.staff("合成接班护士", "nurse")

    def staff(self, name, role):
        account = self.terminal.expect(201, "/api/terminal/staff", {"name": name, "role": role})
        client = self.client()
        client.expect(200, "/api/login", {"code": account["access_code"]})
        return client, account["id"]

    def visit(self, *, cutoff="17:00"):
        result = self.doctor.expect(201, "/api/visits", {
            "kind": "check-appointment", "label": "合成随访", "instruction": "合成说明。",
            "provenance": "合成签发", "contact": "010-55550123",
            "appointment": (self.clock.date() + timedelta(days=8)).isoformat(),
            "nurse": self.old_id, "request_id": uuid4().hex,
        })
        visit = result["id"]
        path = self.path(visit)
        invite = self.old.expect(200, path + "/deliver", {"revision": "1", "request_id": uuid4().hex})
        patient = self.client()
        patient.expect(200, "/api/invite", {"code": invite["access_code"]})
        patient.expect(200, path)
        self.doctor.expect(200, path + "/cadence", {
            "revision": "1", "schedule": "0", "enabled": "1", "starts": self.day, "ends": self.day,
            "prompt": "09:00", "reminder": "12:00", "cutoff": cutoff, "threshold": "2", "repeat": "daily",
        })
        return visit, patient

    def at(self, hour, minute=0, *, tick=False):
        self.clock = self.clock.replace(hour=hour, minute=minute)
        if tick:
            self.worker.tick()

    @staticmethod
    def path(visit):
        return "/api/visits/" + visit

    def snapshot(self):
        return self.terminal.expect(200, "/api/terminal")

    def row(self, visit):
        return next(row for row in self.snapshot()["visits"] if row["id"] == visit)

    def transfer(self, visit):
        payload = {
            "visit": visit, "nurse": self.new_id, "basis": self.row(visit)["nurse_basis"],
            "request_id": uuid4().hex,
        }
        self.retry_transfer(payload)
        return payload

    def retry_transfer(self, payload):
        assert self.terminal.expect(200, "/api/terminal/reassign", payload).get("saved") is True

    def tasks(self, visit, nurse):
        return [task for task in nurse.expect(200, self.path(visit) + "/cadence")["tasks"]
                if task["kind"] == "contact" and not task["closed_at"]]

    def pending(self, visit):
        row = self.row(visit)
        assert row["nurse_id"] == self.new_id, "incoming nurse does not own the transferred case"
        assert row["contact_due"] == 1, "terminal did not surface one due callback immediately"
        handoff = row.get("callback_handoff") or {}
        assert handoff.get("state") == "pending", "the due callback is missing from the pending handoff"
        assert handoff["assigned_at"] == pilot_cadence.stamp(self.clock), "handoff has the wrong assignment time"
        tasks = self.tasks(visit, self.new)
        assert len(tasks) == 1 and tasks[0]["missing_days"] == [self.day], "the nurse must see the missed day's single task"
        return tasks[0]

    def ledger(self, visit):
        """Verify the durable association behind the terminal view and attempt receipt."""
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(
                """SELECT s.request_id, s.new_owner, h.task_id, w.attempt_id, a.actor_id, a.outcome
                   FROM followup_staff_transfers s
                   LEFT JOIN followup_callback_handoffs h ON h.transfer_sequence=s.sequence
                   LEFT JOIN followup_callback_handoff_work w ON w.transfer_sequence=s.sequence
                   LEFT JOIN followup_cadence_actions a ON a.task_id=h.task_id
                   WHERE s.visit_id=? AND s.role='nurse'""",
                (visit,),
            ).fetchall()


def delayed_cutoff(shift):
    with shift.online():
        shift.prepare()
        visit, _ = shift.visit()
        path = shift.path(visit) + "/cadence"
        shift.at(16, tick=True)
        # Minimized failure: cross the cutoff without a tick, then transfer.
        shift.at(17, 5)
        assert not shift.tasks(visit, shift.old), "the worker must still be delayed"
        transfer = shift.transfer(visit)
        task = shift.pending(visit)
        shift.old.expect(404, path)
        query = urlencode({"start": shift.day + "T16:00", "end": shift.day + "T18:00"})
        window = shift.terminal.expect(200, "/api/terminal/shift-window?" + query)
        case = next(case for case in window["cases"] if case["id"] == visit)
        assert case["nurse_id"] == shift.new_id and [event["kind"] for event in case["events"]] == ["open_contact"], (
            "the shift window must present open work for the incoming nurse"
        )
        shift.at(17, 6, tick=True)
        assert [item["id"] for item in shift.tasks(visit, shift.new)] == [task["id"]], "the late worker replaced or duplicated the task"
        attempt = {
            "task": task["id"], "basis": task["basis"], "outcome": "contacted",
            "request_id": uuid4().hex, "message": "",
        }
        shift.old.expect(404, path + "/action", attempt)
        shift.at(17, 7)
        assert shift.new.expect(200, path + "/action", attempt).get("saved") is True
        receipt_fields = {"task": task["id"], "request_id": attempt["request_id"], "operation": "attempt"}
        receipt_path = path + "/contact-receipt"
        receipt = shift.new.expect(200, receipt_path, {**receipt_fields, "action": "lookup"})
        assert receipt.get("saved") is True and receipt["at"] == pilot_cadence.stamp(shift.clock), "the attempt was not recorded"
        handoff = shift.row(visit).get("callback_handoff") or {}
        assert handoff.get("state") == "started" and handoff.get("first_action") == "attempt", "the actual attempt did not start this handoff"
        assert handoff.get("started_at") == receipt["at"] and shift.row(visit)["contact_due"] == 0, "the completed callback remains due"

    with shift.online():
        shift.at(17, 12)
        shift.retry_transfer(transfer)
        assert shift.new.expect(200, path + "/action", attempt).get("saved") is True
        assert shift.new.expect(200, receipt_path, {**receipt_fields, "action": "finish"}) == receipt, "retry after restart changed the original receipt"
        shift.old.expect(404, receipt_path, {**receipt_fields, "action": "lookup"})
        assert shift.row(visit).get("callback_handoff") == handoff, "retry after restart changed the handoff"
        assert shift.ledger(visit) == [(
            transfer["request_id"], shift.new_id, task["id"], attempt["request_id"], shift.new_id, "contacted",
        )], "the transfer and the incoming nurse's callback must be recorded together exactly once"


def cutoff_at_boundary(shift, *, tick_first):
    with shift.online():
        shift.prepare()
        visit, _ = shift.visit()
        shift.at(16, tick=True)
        shift.at(17, tick=tick_first)
        prior = shift.tasks(visit, shift.old)
        assert len(prior) == int(tick_first), "fixture must control whether the worker ran"
        shift.transfer(visit)
        task = shift.pending(visit)
        if tick_first:
            assert task["id"] == prior[0]["id"], "transfer must retain the callback opened by the worker"
        shift.worker.tick()
        assert shift.pending(visit)["id"] == task["id"], "a tick at the same cutoff must preserve the handoff"


def before_cutoff(shift):
    with shift.online():
        shift.prepare()
        visit, _ = shift.visit()
        shift.at(16, 59, tick=True)
        transfer = shift.transfer(visit)
        assert not shift.tasks(visit, shift.new) and not shift.row(visit).get("callback_handoff"), "future callback assigned early"
        shift.at(17, 5)
        shift.retry_transfer(transfer)
        assert not shift.tasks(visit, shift.new), "retry must not make an earlier transfer settle later work"
        shift.worker.tick()
        assert len(shift.tasks(visit, shift.new)) == 1 and not shift.row(visit).get("callback_handoff"), "the worker must open the later task for the new nurse without backdating the handoff"


def completed_checkin(shift):
    with shift.online():
        shift.prepare()
        visit, patient = shift.visit()
        shift.at(16, tick=True)
        schedule = patient.expect(200, shift.path(visit) + "/cadence")["schedule"]
        patient.expect(201, shift.path(visit) + "/cadence/report", {
            "revision": "1", "schedule": str(schedule["id"]), "day": shift.day,
            "trend": "same", "body": "合成签到。", "request_id": uuid4().hex,
        })
        shift.at(17, 5)
        shift.transfer(visit)
        shift.worker.tick()
        row = shift.row(visit)
        assert row["nurse_id"] == shift.new_id and row["contact_due"] == 0, "an on-time check-in yielded a callback"
        assert not row.get("callback_handoff") and not shift.tasks(visit, shift.new), "the completed check-in yielded a handoff"


def isolated_case(shift):
    with shift.online():
        shift.prepare()
        target, _ = shift.visit()
        unrelated, _ = shift.visit(cutoff="16:50")
        shift.at(16, tick=True)
        health = shift.snapshot()["cadence_health"]["last_tick"]
        shift.at(17, 5)
        shift.transfer(target)
        row = shift.row(unrelated)
        assert row["nurse_id"] == shift.old_id and row["contact_due"] == 0, "transfer advanced an unrelated overdue case"
        assert shift.snapshot()["cadence_health"]["last_tick"] == health, "transfer marked the periodic worker current"
        shift.pending(target)
        shift.worker.tick()
        row = shift.row(unrelated)
        assert row["contact_due"] == 1 and not row.get("callback_handoff"), "the worker must open the other case's callback independently"


def main():
    cases = {
        "delayed cutoff through restart and receipts": delayed_cutoff,
        "transfer first at the exact cutoff": lambda shift: cutoff_at_boundary(shift, tick_first=False),
        "worker first at the exact cutoff": lambda shift: cutoff_at_boundary(shift, tick_first=True),
        "early transfer and late retry": before_cutoff,
        "on-time check-in": completed_checkin,
        "case isolation and worker health": isolated_case,
    }
    passed = 0
    for label, run in cases.items():
        with TemporaryDirectory() as folder:
            shift = Shift(Path(folder) / "shift.sqlite")
            try:
                with shift.time_control():
                    run(shift)
            except (AssertionError, KeyError, StopIteration, RuntimeError) as problem:
                print(f"FAIL {label}: {problem}")
            else:
                print(f"PASS {label}")
                passed += 1
    print(f"workflows={passed}/{len(cases)}")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
