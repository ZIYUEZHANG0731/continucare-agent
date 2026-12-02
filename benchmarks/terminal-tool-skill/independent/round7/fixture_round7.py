"""Bind only declared synthetic selectors to actual signed records."""

import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from continucare_v2.pilot_cadence import FollowupCadence, stamp
from continucare_v2.pilot_store import PilotStore

APP = Path(__file__).resolve().parent / "app"
BENCHMARK = APP / "benchmarks" / "terminal-tool-skill"
sys.path.insert(0, str(BENCHMARK / "frozen" / "v2"))
sys.path.insert(0, str(BENCHMARK / "independent" / "round2"))

from fixture_base import Clock, Ward
from fixtures import local, make_ward

DAY = "2026-12-09"
NEXT_DAY = "2026-12-10"
InheritedWard = make_ward(Ward, Clock, PilotStore, FollowupCadence, stamp)


class SealedWard(InheritedWard):
    def __init__(self, path):
        super().__init__(path, day="2026-12-08", population=12)
        self.access = {}
        self.cases = {}
        self.markers = {}
        self.callbacks = {}

    def staff(self, label, role):
        issued = self.api("terminal", "/api/terminal/staff", {"name": "合成" + label, "role": role}, status=201)
        self.access[label] = issued["access_code"]
        self.people[label] = issued["id"], self.client(issued["access_code"])

    def refresh_accounts(self, labels):
        for label in labels:
            identity, _ = self.people[label]
            code = self.terminal_code if label == "terminal" else self.access[label]
            self.people[label] = identity, self.client(code)

    def create_cases(self):
        # Scenario declarations are fixed independently of predicted fields.
        for alias, revisions in (
            ("A1D406BA9C52", 8), ("B5FD147120CA", 4), ("CFD377031A20", 6),
            ("DF01EB5406C0", 2), ("E032AAB17CD8", 9), ("9B7D03ACF15F", 7),
        ):
            visit = self.cases[alias] = self.publish()
            for revision in range(2, revisions + 1):
                appointment = (date.fromisoformat(self.appointment) + timedelta(days=revision)).isoformat()
                self.sign(visit, revision, appointment)
        for alias in ("659ACDE2EFA7", "478EAB0120C4", "B0382F71C902", "82C408DDE1AC", "A012DB49EC82"):
            self.cases[alias] = self.publish(nurse="night")
        for alias, receipt, role, original, current in (
            ("0A42831FCC9D", "SYN-J701", "doctor", "doc_next", "doc_final"),
            ("13C7DA80353B", "SYN-J702", "nurse", "evening", "night"),
            ("78ED01BF04F3", "SYN-J706", "nurse", "night", "evening"),
        ):
            visit = self.cases[alias] = self.publish()
            self.markers[receipt] = self.transfer(visit, role, original)
            self.transfer(visit, role, current)

    def book_exact(self, visit, when):
        task = self.contact(visit)
        command = {"task": task["id"], "time": DAY + "T" + when, "request_id": uuid4().hex, "basis": task["basis"]}
        result = self.api("day", f"/api/visits/{visit}/cadence/callback", command)
        assert result["saved"] and self.contact(visit)["active_booking"] == command["request_id"]
        return {"visit": visit, "day": DAY, "id": command["request_id"]}

    def shift_records(self):
        self.move(DAY, "06:05")
        self.refresh_accounts(("terminal", "doc", "day", "shift"))
        morning, handoff, afternoon, later, closing, waiting = (self.publish() for _ in range(6))
        self.schedule_at(morning, DAY, "07:50")
        self.schedule_at(handoff, DAY, "10:40")
        self.schedule_at(afternoon, NEXT_DAY, "14:50")
        self.schedule_at(later, NEXT_DAY, "15:55")
        self.schedule_at(closing, DAY, "13:00")
        self.schedule_at(waiting, DAY, "13:10")
        self.transfer(handoff, "nurse", "shift")
        self.transfer(later, "nurse", "shift")
        self.revoke("shift")

        self.move(DAY, "13:20", tick=True)
        self.attempt(closing, "no_answer")
        self.attempt(waiting, "no_answer")
        self.callbacks["coincident_decoy"] = self.book_exact(closing, "16:15")
        self.callbacks["SYN-C703"] = self.book_exact(closing, "16:15")
        self.callbacks["SYN-C705"] = self.book_exact(waiting, "22:40")
        self.move(DAY, "16:42")
        active = self.contact(closing)
        saved = self.api("day", f"/api/visits/{closing}/cadence/action", {
            "task": active["id"], "outcome": "contacted", "request_id": uuid4().hex,
            "basis": active["basis"], "message": "", "completed_booking": self.callbacks["SYN-C703"]["id"],
        })
        assert saved["saved"] is True
        self.move(DAY, "17:05", tick=True)
        self.refresh_accounts(("terminal",))
        self.observed_at = stamp(Clock.current)

    def create(self):
        self.create_cases()
        self.shift_records()


def window_time(value):
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("Window has no timezone")
    result = local(instant.date().isoformat(), instant.strftime("%H:%M"))
    if instant.utcoffset() != result.utcoffset() or instant.second or instant.microsecond:
        raise ValueError("Expected a Shanghai minute from the sealed context")
    return result.strftime("%Y-%m-%dT%H:%M"), stamp(result)

