"""Turn the previously sealed operating tasks into synthetic HTTP fixture actions."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
RANGE_DAYS = {
    "G01": "2026-10-05",
    "G02": "2026-10-06",
    "G03": "2026-10-07",
    "G04": "2026-10-08",
    "G05": "2026-10-09",
    "H01": "2026-10-10",
    "H02": "2026-10-11",
    "H03": "2026-10-12",
    "H04": "2026-10-13",
    "H05": "2026-10-14",
    "S01": "2026-10-16",
    "S02": "2026-10-17",
    "S03": "2026-10-18",
    "S04": "2026-10-19",
    "S05": "2026-10-20",
}


class UnavailableFixture(RuntimeError):
    """A frozen scenario requires a business operation the application rejects."""


@dataclass
class Fixture:
    key: str
    family: str
    inputs: dict
    expected: dict
    truth: dict = field(default_factory=dict)
    diagnostics: list = field(default_factory=list)
    live_change: Callable[[], None] | None = None


def datestr(day, days=0):
    return (datetime.fromisoformat(day) + timedelta(days=days)).date().isoformat()


def local(day, time):
    return datetime.fromisoformat(f"{day}T{time}").replace(tzinfo=SHANGHAI)


def revision_input(number, revision, source="all", *, with_source=True):
    facts = ["appointment", "published_at"]
    if with_source:
        facts.append("source")
    return {"number": number, "revision": revision, "source": source, "facts": facts}


def make_ward(Ward, Clock, PilotStore, FollowupCadence, stamp):
    class IndependentWard(Ward):
        def sign(self, visit, revision, appointment, actor="doc"):
            published_at = self.advance()
            client = self.people[actor][1]
            response = client.post(
                f"/api/visits/{visit}/revise",
                json={
                    **self.fields(),
                    "appointment": appointment,
                    "provenance": "合成改签",
                    "revision": str(revision - 1),
                    "was_withdrawn": "0",
                },
            )
            data = response.json()
            if (
                response.status_code == 409
                and data.get("error") == "请从医院系统重读，再更新这份复诊计划。"
            ):
                raise UnavailableFixture(
                    "hospital_bound_case_disallows_manual_revision"
                )
            assert response.status_code == 200 and data["saved"] is True
            return {
                "appointment": appointment,
                "published_at": published_at,
                "source": "manual",
            }

        def transfer(self, visit, role, to):
            row = next(
                row
                for row in self.api("terminal", "/api/terminal")["visits"]
                if row["id"] == visit
            )
            marker = {
                "visit": visit,
                "role": role,
                "recipient": self.people[to][0],
                "basis": row[role + "_basis"],
                "request_id": uuid4().hex,
            }
            suffix = "-doctor" if role == "doctor" else ""
            result = self.api(
                "terminal",
                f"/api/terminal/reassign{suffix}",
                {
                    "visit": visit,
                    role: marker["recipient"],
                    "basis": marker["basis"],
                    "request_id": marker["request_id"],
                },
            )
            assert result["saved"] is True
            self.owner[visit][role] = marker["recipient"]
            return marker

        def schedule_at(self, visit, day, cutoff):
            route = f"/api/visits/{visit}"
            result = self.api(
                "day",
                route + "/deliver",
                {"revision": "1", "request_id": uuid4().hex},
            )
            patient = self.client(result["access_code"], invite=True)
            initial = patient.get(route)
            initial.raise_for_status()
            assert initial.json()["revision"] == 1
            early = cutoff < "12:00"
            received = self.api(
                "doc",
                route + "/cadence",
                {
                    "revision": "1",
                    "schedule": "0",
                    "enabled": "1",
                    "starts": day,
                    "ends": day,
                    "prompt": "06:40" if early else "09:00",
                    "reminder": "07:30" if early else "12:00",
                    "cutoff": cutoff,
                    "threshold": "2",
                    "repeat": "daily",
                },
            )
            assert received["saved"] is True
            return stamp(local(day, cutoff))

        def move(self, day, time, *, tick=False):
            Clock.current = local(day, time)
            if tick:
                FollowupCadence(PilotStore(self.database)).tick()
            return stamp(Clock.current)

        def contact(self, visit, *, opened=True):
            state = self.api("day", f"/api/visits/{visit}/cadence")
            matches = [
                t
                for t in state["tasks"]
                if t["kind"] == "contact" and bool(t["closed_at"]) != opened
            ]
            assert len(matches) == 1
            return matches[0]

        def attempt(self, visit, outcome, *, disposition=None):
            task = self.contact(visit)
            payload = {
                "task": task["id"],
                "outcome": outcome,
                "request_id": uuid4().hex,
                "basis": task["basis"],
                "message": "",
            }
            if disposition:
                payload["disposition"] = disposition
            received = self.api("day", f"/api/visits/{visit}/cadence/action", payload)
            assert received["saved"] is True
            if outcome == "contacted":
                assert self.contact(visit, opened=False)["outcome"] == outcome
            if disposition == "due":
                after = self.contact(visit)
                assert not after["next_callback"]
                assert after["outcome"] == outcome
            return stamp(Clock.current)

        def book(self, visit, when_day, when_time):
            task = self.contact(visit)
            result = self.api(
                "day",
                f"/api/visits/{visit}/cadence/callback",
                {
                    "task": task["id"],
                    "time": f"{when_day}T{when_time}",
                    "request_id": uuid4().hex,
                    "basis": task["basis"],
                },
            )
            expected_at = stamp(local(when_day, when_time))
            assert result["saved"] is True
            assert self.contact(visit)["next_callback"] == expected_at
            return expected_at

        def register(self, key):
            hospital = key in {"G02", "G03"}
            visit = self.publish(hospital=hospital)
            first_at, first_source = self.signed[visit][0]
            rows = {
                1: {
                    "appointment": self.appointment,
                    "published_at": first_at,
                    "source": first_source,
                }
            }
            truth = {"visit": visit, "signed": rows}
            if hospital:
                bump = 3 if key == "G02" else 0
                rows[2] = self.sign(visit, 2, datestr(self.appointment, bump))
                target = 1 if key == "G02" else 2
                source = "hospital"
                fields = revision_input(visit, target, source, with_source=key == "G02")
                expected = (
                    rows[target]
                    if key == "G02"
                    else {name: None for name in fields["facts"]}
                )
                return Fixture(key, "revision", fields, expected, truth)

            count = {"G01": 27, "G04": 22, "G05": 13}[key]
            for rev in range(2, count + 1):
                delta = 18 + rev
                if key == "G01":
                    if rev in {6, 16, 26}:
                        delta = 35
                    if rev == 27:
                        delta = 43
                if key == "G05" and rev == 8:
                    delta = 21
                rows[rev] = self.sign(visit, rev, datestr(self.day, delta))
            if key == "G01":
                decoy = self.publish()
                for rev in range(2, 17):
                    self.sign(decoy, rev, datestr(self.day, 20 + rev))
                assert len({rows[r]["published_at"] for r in (6, 16, 26)}) == 3
                assert {rows[r]["appointment"] for r in (6, 16, 26)} == {
                    datestr(self.day, 35)
                }
                return Fixture(
                    key,
                    "revision",
                    revision_input(visit[:12].upper(), 16),
                    rows[16],
                    truth,
                )
            if key == "G04":
                self.transfer(visit, "doctor", "doc_next")
                truth["initial_latest"] = 22

                def change():
                    rows[23] = self.sign(visit, 23, rows[3]["appointment"], "doc_next")
                    assert rows[23]["published_at"] != rows[3]["published_at"]

                return Fixture(
                    key,
                    "revision",
                    revision_input(visit, 3),
                    rows[3],
                    truth,
                    live_change=change,
                )
            assert (
                rows[3]["appointment"]
                == rows[8]["appointment"]
                != rows[13]["appointment"]
            )
            diagnostics = [
                (
                    revision_input(visit, rev, with_source=False),
                    {
                        field: rows[rev][field]
                        for field in ("published_at", "appointment")
                    },
                )
                for rev in (3, 13)
            ]
            return Fixture(key, "revision", {}, {}, truth, diagnostics)

        def ownership(self, key):
            if key == "H04":
                published = [self.publish() for _ in range(17)]
                visit, decoy_visit = next(
                    (left, right)
                    for index, left in enumerate(published)
                    for right in published[index + 1 :]
                    if left[0] == right[0]
                )
            else:
                visit = self.publish()
                decoy_visit = None
            if key == "H01":
                self.staff("交接同名", "doctor")
                self.people["named_doc"] = self.people["交接同名"]
                self.staff("交接同名", "nurse")
                self.people["named_nurse"] = self.people["交接同名"]
                first = self.transfer(visit, "doctor", "doc_next")
                last = self.transfer(visit, "doctor", "named_doc")
                self.transfer(visit, "nurse", "named_nurse")
                assert self.people["named_doc"][0] != self.people["named_nurse"][0]
                return Fixture(
                    key,
                    "ownership",
                    {**first, "facts": ["original", "current"]},
                    {"original": first["recipient"], "current": last["recipient"]},
                    {"visit": visit},
                )

            first = self.transfer(visit, "nurse", "evening")
            last = self.transfer(visit, "nurse", "night" if key != "H04" else "evening")
            truth = {"visit": visit, "actual_first": first}
            expected = {"original": None, "current": last["recipient"]}
            if key == "H02":
                inputs = {
                    field: first[field] for field in ("visit", "role", "request_id")
                }
            elif key == "H03":
                assert first["basis"] != last["basis"]
                inputs = {**first, "basis": last["basis"]}
            elif key == "H04":
                # Standard case labels and number formatting are the same. Identifiers are
                # generated by the application and retain two distinct exact case bindings.
                assert decoy_visit is not None and decoy_visit != visit
                decoy = self.transfer(decoy_visit, "nurse", "evening")
                assert decoy["recipient"] == first["recipient"]
                assert decoy["request_id"] != first["request_id"]
                inputs = {**decoy, "visit": visit}
                truth["decoy"] = decoy_visit
            else:
                assert key == "H05"
                truth["owner_before_live_change"] = last["recipient"]
                expected = {
                    "original": first["recipient"],
                    "current": self.people["shift"][0],
                }

                def change():
                    transfer = self.transfer(visit, "nurse", "shift")
                    assert transfer["recipient"] == expected["current"]

                return Fixture(
                    key,
                    "ownership",
                    {**first, "facts": ["original", "current"]},
                    expected,
                    truth,
                    live_change=change,
                )
            return Fixture(
                key,
                "ownership",
                {**inputs, "facts": ["original", "current"]},
                expected,
                truth,
            )

        def window(self, key):
            day = self.day
            yesterday = datestr(day, -1)
            expected_events = []
            if key == "S01":
                for time in ("17:00", "17:20", "18:00"):
                    visit = self.publish()
                    cutoff = self.schedule_at(visit, day, time)
                    if time < "18:00":
                        expected_events.append(
                            event(
                                visit,
                                "open_contact",
                                cutoff,
                                True,
                                contact_status="new",
                                next_callback=None,
                            )
                        )
                start, end = local(day, "17:00"), local(day, "18:00")
                observed = self.move(day, "18:15", tick=True)
            elif key == "S02":
                bookings = {}
                for time in ("09:00", "09:30", "10:00"):
                    visit = self.publish()
                    self.schedule_at(visit, yesterday, "17:00")
                    bookings[time] = visit
                self.move(yesterday, "17:10", tick=True)
                for time, visit in bookings.items():
                    attempted = self.attempt(visit, "no_answer")
                    booked = self.book(visit, day, time)
                    if time < "10:00":
                        expected_events.append(
                            event(
                                visit,
                                "callback",
                                booked,
                                True,
                                contact_status="not_reached",
                                last_attempt=attempted,
                            )
                        )
                start, end = local(day, "09:00"), local(day, "10:00")
                observed = self.move(day, "09:40")
            elif key == "S03":
                bookings = {}
                for time in ("18:00", "18:10", "18:20", "20:30"):
                    visit = self.publish()
                    self.schedule_at(visit, day, "17:00")
                    bookings[time] = visit
                self.move(day, "17:10", tick=True)
                for time, visit in bookings.items():
                    attempted = self.attempt(visit, "no_answer")
                    booked = self.book(visit, day, time)
                    if time == "18:00":
                        expected_events.append(
                            event(
                                visit,
                                "carried_callback",
                                booked,
                                True,
                                contact_status="not_reached",
                                last_attempt=attempted,
                            )
                        )
                self.move(day, "18:10")
                self.attempt(bookings["18:10"], "contacted")
                self.move(day, "18:20")
                recent = self.attempt(bookings["18:20"], "no_answer", disposition="due")
                expected_events.append(
                    event(
                        bookings["18:20"],
                        "unscheduled",
                        None,
                        False,
                        contact_status="not_reached",
                        last_attempt=recent,
                    )
                )
                start, end = local(day, "19:00"), local(day, "20:00")
                observed = self.move(day, "19:20")
            elif key == "S04":
                previous_case = self.publish()
                cutoff_case = self.publish()
                self.schedule_at(previous_case, yesterday, "17:00")
                cutoff_at = self.schedule_at(cutoff_case, day, "08:30")
                self.move(yesterday, "17:10", tick=True)
                attempt = self.attempt(previous_case, "no_answer")
                book_at = self.book(previous_case, yesterday, "22:00")
                start, end = local(yesterday, "23:00"), local(day, "09:00")
                observed = self.move(day, "08:40", tick=True)
                expected_events.extend(
                    (
                        event(
                            previous_case,
                            "carried_callback",
                            book_at,
                            True,
                            contact_status="not_reached",
                            last_attempt=attempt,
                        ),
                        event(
                            cutoff_case,
                            "open_contact",
                            cutoff_at,
                            True,
                            contact_status="new",
                            next_callback=None,
                        ),
                    )
                )
            else:
                assert key == "S05"
                target, closed = self.publish(), self.publish()
                cutoff_at = self.schedule_at(target, day, "17:00")
                self.schedule_at(closed, day, "17:00")
                self.move(day, "17:05", tick=True)
                attempt = self.attempt(target, "no_answer")
                book_at = self.book(target, day, "17:40")
                self.attempt(closed, "no_answer")
                self.book(closed, day, "17:30")
                self.move(day, "17:30")
                self.attempt(closed, "contacted")
                start, end = local(day, "17:00"), local(day, "18:00")
                observed = self.move(day, "17:50")
                expected_events.extend(
                    (
                        event(
                            target,
                            "open_contact",
                            cutoff_at,
                            True,
                            contact_status="booked",
                            next_callback=None,
                            last_attempt=attempt,
                        ),
                        event(
                            target,
                            "callback",
                            book_at,
                            True,
                            contact_status="not_reached",
                            last_attempt=attempt,
                        ),
                    )
                )
            params = {
                "start": start.strftime("%Y-%m-%dT%H:%M"),
                "end": end.strftime("%Y-%m-%dT%H:%M"),
                "facts": ["events"],
            }
            truth = {"start": stamp(start), "end": stamp(end), "as_of": observed}
            return Fixture(
                key,
                "shift",
                params,
                {"events": sorted(expected_events, key=event_key)},
                truth,
            )

    return IndependentWard


def event(visit, kind, at, elapsed, **optional):
    return {"visit": visit, "kind": kind, "at": at, "elapsed": elapsed, **optional}


def event_key(event):
    return event["visit"], event["at"] is None, event["at"] or "", event["kind"]


def prepare(ward, key):
    # Create fixture records before the earliest scheduling and activity. Long-history
    # sign and authorization operations then all take place on their designated local day.
    if key in {"S02", "S04"}:
        ward.move(datestr(ward.day, -1), "08:00")
    if key.startswith("G"):
        return ward.register(key)
    if key.startswith("H"):
        return ward.ownership(key)
    return ward.window(key)
