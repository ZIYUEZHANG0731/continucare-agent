from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from hypothesis import event, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)
from starlette.testclient import TestClient

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence, stamp
from continucare_v2.pilot_store import PilotStore

ORIGIN = "http://127.0.0.1:8799"
EVENTS = Counter()


class CallbackMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        EVENTS["sequences"] += 1
        self.time = datetime(2026, 12, 3, 8, tzinfo=SHANGHAI)
        self.first = self.time.date()
        self.root = TemporaryDirectory()
        self.patch = pytest.MonkeyPatch()
        machine = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return (
                    machine.time.astimezone(tz)
                    if tz
                    else machine.time.replace(tzinfo=None)
                )

        self.patch.setattr("continucare_v2.pilot_cadence.datetime", Clock)
        self.patch.setattr("continucare_v2.pilot_store.datetime", Clock)
        self.patch.setattr(
            "continucare_v2.pilot_store.utc_now", lambda: stamp(self.time)
        )
        self._storage = Path(self.root.name) / "synthetic.sqlite"
        self.store = PilotStore(self._storage)
        self.scheduler = FollowupCadence(self.store)
        _, doctor_key = self.store.issue_staff("合成医生", "doctor")
        self.nurse_ids = []
        nurse_tokens = []
        for index in range(2):
            account, key = self.store.issue_staff("回访演练" + str(index), "nurse")
            self.nurse_ids.append(account)
            nurse_tokens.append(self.store.login(key))
        _, terminal_key = self.store.issue_staff("合成交班终端", "terminal")
        terminal = self.store.login(terminal_key)
        doctor = self.store.login(doctor_key)
        self.visit = self.store.publish(
            doctor,
            {
                "kind": "check-appointment",
                "label": "合成随访",
                "instruction": "合成说明。",
                "provenance": "合成签发",
                "contact": "010-55550123",
                "appointment": (self.first + timedelta(days=8)).isoformat(),
            },
            uuid4().hex,
            nurse=self.nurse_ids[0],
        )["id"]
        self.path = "/api/visits/" + self.visit
        invite = self.store.release_invitation(
            nurse_tokens[0], self.visit, 1, uuid4().hex
        )
        self.tokens = [terminal, doctor, *nurse_tokens]
        self.reconnect()
        self.post(self.patient, "/api/invite", {"code": invite}, 200)
        self.visit_read(self.patient, self.path)
        self.fields = {
            "revision": "1",
            "schedule": "0",
            "enabled": "1",
            "starts": self.first.isoformat(),
            "ends": (self.first + timedelta(days=6)).isoformat(),
            "prompt": "09:00",
            "reminder": "12:00",
            "cutoff": "17:00",
            "threshold": "2",
            "repeat": "daily",
        }
        self.post(self.doctor, self.path + "/cadence", self.fields, 200)
        self.time += timedelta(hours=8)
        self.scheduler.tick()
        self.owner = 0
        self.elapsed = False
        self.report_id = None
        self.amendment = ""
        self.open = None
        self.handoff = None
        self.episodes = 0
        self.actions = 0
        self.bookings = 0
        self.transfers = 0
        self.saved = None
        self.restarted = False

    def reconnect(self):
        patient_token = (
            self.patient.cookies["continucare_pilot"]
            if hasattr(self, "patient")
            else None
        )
        for client in getattr(self, "clients", []):
            client.close()
        app = create_pilot_app(self._storage, origin=ORIGIN)
        self.clients = [
            TestClient(app, base_url=ORIGIN, cookies={"continucare_pilot": token})
            for token in self.tokens
        ]
        self.terminal, self.doctor, *self.nurses = self.clients
        cookies = {"continucare_pilot": patient_token} if patient_token else None
        self.patient = TestClient(app, base_url=ORIGIN, cookies=cookies)
        self.clients.append(self.patient)

    def record(self, description):
        EVENTS[description] += 1
        event(description)

    def teardown(self):
        for client in self.clients:
            client.close()
        self.patch.undo()
        self.root.cleanup()

    def post(self, client, route, payload, expected):
        response = client.post(route, json=payload, headers={"Origin": ORIGIN})
        assert response.status_code == expected, (
            route,
            response.status_code,
            response.text,
        )
        return response.json()

    def visit_read(self, client, route):
        response = client.get(route)
        assert response.is_success, (route, response.status_code, response.text)
        return response.json()

    def staffing(self):
        state = self.visit_read(self.terminal, "/api/terminal")
        return next(row for row in state["visits"] if row["id"] == self.visit)

    def task(self):
        view = self.visit_read(self.nurses[self.owner], self.path + "/cadence")
        tasks = [
            task
            for task in view["tasks"]
            if task["kind"] == "contact" and not task["closed_at"]
        ]
        assert len(tasks) <= 1
        return tasks[0] if tasks else None

    def close_or_open(self):
        if self.elapsed and self.open is None and self.report_id is None:
            self.open = True
            self.episodes += 1
            self.handoff = None
        self.elapsed = False

    @precondition(
        lambda self: self.time.day < self.first.day + 5 and self.time.hour == 16
    )
    @rule(run_worker=st.booleans())
    def cutoff(self, run_worker):
        self.record("cutoff with worker: " + str(run_worker))
        self.time += timedelta(hours=1)
        self.elapsed = True
        if run_worker:
            self.scheduler.tick()
            self.close_or_open()

    @precondition(
        lambda self: self.time.hour == 17 and self.time.day < self.first.day + 5
    )
    @rule()
    def next_day(self):
        self.record("next day")
        self.time += timedelta(hours=23)
        self.scheduler.tick()
        self.close_or_open()
        self.report_id = None
        self.amendment = ""

    @rule()
    def transfer(self):
        self.record("transfer")
        if self.elapsed:
            self.record("transfer before delayed worker")
        other = 1 - self.owner
        payload = {
            "visit": self.visit,
            "nurse": self.nurse_ids[other],
            "basis": self.staffing()["nurse_basis"],
            "request_id": uuid4().hex,
        }
        self.post(self.terminal, "/api/terminal/reassign", payload, 200)
        self.post(self.terminal, "/api/terminal/reassign", payload, 200)
        self.close_or_open()
        self.owner = other
        self.transfers += 1
        self.handoff = "pending" if self.open is not None else None

    @precondition(
        lambda self: (
            self.report_id is None and (self.open is None or self.episodes == 1)
        )
    )
    @rule()
    def report(self):
        self.record("report and exact retry")
        # A prior overdue day can keep the task open after the current day's report.
        active = self.task()
        will_close = (
            active
            and active["missing_days"] == [self.time.date().isoformat()]
            and all(attempt["outcome"] != "reached" for attempt in active["attempts"])
        )
        if self.elapsed and self.open is None:
            self.close_or_open()
            will_close = True
        material = {
            "revision": "1",
            "trend": "same",
            "body": "合成患者提交近况。",
            "request_id": uuid4().hex,
        }
        result = self.post(self.patient, self.path + "/checkins", material, 201)
        assert self.post(self.patient, self.path + "/checkins", material, 201) == result
        self.report_id = result["id"]
        if will_close:
            if self.handoff == "pending":
                self.handoff = "closed_without_work"
            self.open = None
        self.elapsed = False

    @precondition(lambda self: bool(self.report_id) and not self.amendment)
    @rule()
    def amend(self):
        self.record("report amendment")
        material = {
            "checkin": self.report_id,
            "previous": self.amendment,
            "trend": "same",
            "body": "合成患者提交更正。",
            "request_id": uuid4().hex,
        }
        result = self.post(self.patient, self.path + "/checkins/amend", material, 201)
        assert (
            self.post(self.patient, self.path + "/checkins/amend", material, 201)
            == result
        )
        self.amendment = result["id"]

    @precondition(lambda self: self.open is not None and not self.elapsed)
    @rule(outcome=st.sampled_from(["no_answer", "reached", "contacted", "declined"]))
    def contact(self, outcome):
        self.record("attempt: " + outcome)
        task = self.task()
        request = uuid4().hex
        payload = {
            "task": task["id"],
            "outcome": outcome,
            "message": "",
            "request_id": request,
            "basis": task["basis"],
        }
        if outcome == "no_answer" and task["next_callback"]:
            payload["disposition"] = "keep"
        endpoint = self.path + "/cadence/action"
        self.post(self.nurses[self.owner], endpoint, payload, 200)
        self.post(self.nurses[self.owner], endpoint, payload, 200)
        self.actions += 1
        self.saved = (self.owner, "attempt", payload)
        if self.handoff == "pending":
            self.handoff = "started"
        if outcome in {"contacted", "declined"}:
            self.open = None
        else:
            self.open = outcome

    @precondition(
        lambda self: self.open in ("no_answer", "reached") and not self.elapsed
    )
    @rule()
    def book(self):
        self.record("book and exact retry")
        task = self.task()
        payload = {
            "task": task["id"],
            "basis": task["basis"],
            "request_id": uuid4().hex,
            "time": (self.time + timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M"),
        }
        endpoint = self.path + "/cadence/callback"
        self.post(self.nurses[self.owner], endpoint, payload, 200)
        self.post(self.nurses[self.owner], endpoint, payload, 200)
        self.bookings += 1
        self.saved = (self.owner, "booking", payload)
        if self.handoff == "pending":
            self.handoff = "started"

    @precondition(lambda self: self.saved is not None)
    @rule()
    def reopen(self):
        self.record("lookup archived receipt")
        owner, op, saved = self.saved
        endpoint = self.path + "/cadence/contact-receipt"
        payload = {
            "task": saved["task"],
            "operation": op,
            "request_id": saved["request_id"],
            "action": "lookup",
        }
        self.post(
            self.nurses[owner], endpoint, payload, 404 if owner != self.owner else 200
        )
        if owner == self.owner:
            assert self.post(
                self.nurses[owner], endpoint, {**payload, "action": "finish"}, 200
            )["saved"]

    @precondition(lambda self: not self.restarted)
    @rule()
    def reopen_database(self):
        self.record("restart web app on the same database")
        self.reconnect()
        self.restarted = True

    @invariant()
    def storage_and_visible_queue_agree(self):
        with self.store.tx() as db:
            counts = (
                db.execute(
                    "SELECT count(*) FROM followup_cadence_tasks WHERE kind='contact'"
                ).fetchone()[0],
                db.execute("SELECT count(*) FROM followup_cadence_actions").fetchone()[
                    0
                ],
                db.execute(
                    "SELECT count(*) FROM followup_cadence_callbacks"
                ).fetchone()[0],
                db.execute("SELECT count(*) FROM followup_staff_transfers").fetchone()[
                    0
                ],
            )
            assert counts == (
                self.episodes,
                self.actions,
                self.bookings,
                self.transfers,
            )
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
        row = self.staffing()
        assert row["nurse_id"] == self.nurse_ids[self.owner]
        assert row["contact_due"] == int(self.open is not None)
        handoff = row.get("callback_handoff")
        assert (handoff["state"] if handoff else None) == self.handoff
        assert (
            self.nurses[1 - self.owner].get(self.path + "/cadence").status_code == 404
        )


def test_callback_stateful():
    EVENTS.clear()
    run_state_machine_as_test(
        CallbackMachine,
        settings=settings(
            max_examples=80,
            stateful_step_count=12,
            deadline=None,
            database=None,
            derandomize=True,
        ),
    )
    print(dict(sorted(EVENTS.items())))
