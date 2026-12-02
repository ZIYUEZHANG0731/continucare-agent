"""Build the independently sealed callbacks through ordinary application actions."""

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


class PreparationBoundary(RuntimeError):
    """An authentic setup operation was rejected."""


@dataclass
class Booking:
    id: str
    at: str
    logged_at: str
    author: str
    tied: list = field(default_factory=list)


@dataclass
class Case:
    visit: str
    day: str
    current: str = "day"
    appointments: list = field(default_factory=list)
    index: int = 0
    initial_attempt: str | None = None
    generic_completion: bool = False
    in_backup: bool = False
    repeat_verified: bool = False
    did_patient_report: bool = False
    withdrawn: bool = False
    expect_open: bool | None = None
    paused_nurse: bool = False

    @property
    def target(self):
        return self.appointments[self.index]


def clock_time(day, time):
    return datetime.fromisoformat(f"{day}T{time}").replace(tzinfo=SHANGHAI)


def record_day(key):
    return (
        (datetime.fromisoformat("2026-10-03") + timedelta(days=int(key[1:])))
        .date()
        .isoformat()
    )


def label(role):
    return "合成" + role


def ward_type(Ward, Clock, PilotStore, FollowupCadence, stamp):
    class ExamWard(Ward):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.credentials = {}
            self.patients = {}
            self.chain = "0" * 64
            self.accepted = 0

        def staff(self, name, role):
            details = self.api(
                "terminal",
                "/api/terminal/staff",
                {"name": label(name), "role": role},
                status=201,
            )
            self.credentials[name] = details["access_code"]
            self.people[name] = details["id"], self.client(details["access_code"])

        def witness(self, operation, role, path, fields, accepted):
            # The marker is retained only in the one-way chain. It is not a score or model input.
            entry = [
                self.chain,
                operation,
                role,
                path,
                self.stamped(),
                fields,
                accepted,
            ]
            encoded = json.dumps(
                entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            self.chain = sha256(encoded.encode()).hexdigest()
            self.accepted += 1

        def write(self, op, role, path, fields, *, status=200):
            response = self.people[role][1].post(path, json=fields)
            if response.status_code != status:
                raise PreparationBoundary(f"{op}:HTTP_{response.status_code}")
            data = response.json()
            self.witness(op, role, path, fields, response.status_code)
            return data

        def stamped(self):
            return stamp(Clock.current)

        def set_time(self, time, *, tick=False, observed_day=None):
            Clock.current = clock_time(observed_day or self.day, time)
            if tick:
                FollowupCadence(PilotStore(self.database)).tick()
            return self.stamped()

        def start_case(self, *, hospital=False, nurse="day"):
            visit = self.publish(hospital=hospital, nurse=nurse)
            self.witness("publish", "doc", "/api/visits", {"visit": visit}, 201)
            route = f"/api/visits/{visit}"
            grant = self.write(
                "release",
                nurse,
                route + "/deliver",
                {"revision": "1", "request_id": uuid4().hex},
            )
            patient = self.client(grant["access_code"], invite=True)
            self.patients[visit] = patient
            opened = patient.get(route)
            if opened.status_code != 200:
                raise PreparationBoundary(f"open_patient:HTTP_{opened.status_code}")
            result = self.write(
                "schedule",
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
                    "cutoff": "17:00",
                    "threshold": "2",
                    "repeat": "daily",
                },
            )
            assert result["saved"] is True
            return Case(visit, self.day, current=nurse)

        def task(self, case, *, open_only=True, role=None):
            source = self.people[role or case.current][1]
            reply = source.get(f"/api/visits/{case.visit}/cadence")
            if reply.status_code != 200:
                raise PreparationBoundary(f"nurse_task:HTTP_{reply.status_code}")
            tasks = [
                row
                for row in reply.json()["tasks"]
                if row["kind"] == "contact" and (not open_only or not row["closed_at"])
            ]
            if len(tasks) != 1:
                raise PreparationBoundary("nurse_task:missing_or_ambiguous")
            return tasks[0]

        def booking(self, case, time, *, scheduled_day=None):
            day = scheduled_day or self.day
            task = self.task(case)
            marker = uuid4().hex
            fields = {
                "task": task["id"],
                "time": day + "T" + time,
                "request_id": marker,
                "basis": task["basis"],
            }
            result = self.write(
                "booking",
                case.current,
                f"/api/visits/{case.visit}/cadence/callback",
                fields,
            )
            expected = stamp(clock_time(day, time))
            assert (
                result["saved"] is True and self.task(case)["next_callback"] == expected
            )
            record = Booking(marker, expected, self.stamped(), case.current)
            case.appointments.append(record)
            return record

        def attempt(
            self, case, outcome, *, disposition=None, booking=None, duplicate=False
        ):
            task = self.task(case)
            route = f"/api/visits/{case.visit}/cadence/action"
            fields = {
                "task": task["id"],
                "outcome": outcome,
                "request_id": uuid4().hex,
                "basis": task["basis"],
                "message": "",
            }
            if disposition:
                fields["disposition"] = disposition
            if booking:
                fields["completed_booking"] = booking.id
            before_count = len(task["attempts"])
            label = "explicit_booking_completion" if booking else disposition or outcome
            result = self.write(label, case.current, route, fields)
            assert result["saved"] is True
            after = self.task(case, open_only=False)
            assert len(after["attempts"]) == before_count + 1
            if disposition:
                case.appointments[-1].tied.append(
                    (disposition, self.stamped(), case.current)
                )
            if booking:
                booking.tied.append(("completed", self.stamped(), case.current))
            if outcome == "contacted" and not booking:
                case.generic_completion = True
            if duplicate:
                again = self.write("replay_exact_attempt", case.current, route, fields)
                assert again == result
                assert len(self.task(case, open_only=False)["attempts"]) == len(
                    after["attempts"]
                )
                case.repeat_verified = True
            return fields

        def handoff(self, case, to):
            active = next(
                row
                for row in self.api("terminal", "/api/terminal")["visits"]
                if row["id"] == case.visit
            )
            account = self.people[to][0]
            result = self.write(
                "handoff",
                "terminal",
                "/api/terminal/reassign",
                {
                    "visit": case.visit,
                    "nurse": account,
                    "basis": active["nurse_basis"],
                    "request_id": uuid4().hex,
                },
            )
            assert result["saved"] is True
            case.current = to
            self.owner[case.visit]["nurse"] = account

        def late_report(self, case):
            response = self.patients[case.visit].get(
                f"/api/visits/{case.visit}/cadence"
            )
            assert response.status_code == 200
            snapshot = response.json()
            fields = {
                "revision": "1",
                "trend": "same",
                "body": "合成补报码表",
                "request_id": uuid4().hex,
                "schedule": str(snapshot["schedule"]["id"]),
                "day": self.day,
            }
            result = self.patients[case.visit].post(
                f"/api/visits/{case.visit}/cadence/report", json=fields
            )
            if result.status_code not in {200, 201}:
                raise PreparationBoundary(
                    f"patient_late_report:HTTP_{result.status_code}"
                )
            self.witness(
                "patient_late_report",
                "patient",
                "/cadence/report",
                fields,
                result.status_code,
            )
            refreshed = self.task(case, open_only=False)
            case.expect_open = not bool(refreshed["closed_at"])
            case.did_patient_report = True

        def revise(self, case):
            result = self.write(
                "revise",
                "doc",
                f"/api/visits/{case.visit}/revise",
                {
                    **self.fields(),
                    "appointment": self.appointment,
                    "provenance": "合成之后签发",
                    "revision": "1",
                    "was_withdrawn": "0",
                },
            )
            assert result["saved"] is True

        def recovered_client(self, path, serve):
            backup_store = PilotStore(path)
            code = backup_store.rotate_coordinator(self.people["terminal"][0])
            origin = self.stack.enter_context(serve(path, None))
            import httpx

            client = self.stack.enter_context(
                httpx.Client(
                    base_url=origin,
                    headers={"Origin": origin},
                    timeout=10,
                    trust_env=False,
                )
            )
            auth = client.post("/api/login", json={"code": code})
            auth.raise_for_status()
            client.headers["X-Continu-Actor"] = auth.json()["account"]
            return client

    return ExamWard


def prepare(ward, key):
    if key == "Q07":
        ward.staff("同名", "nurse")
        ward.people["historical_equivalent"] = ward.people["同名"]
        ward.staff("同名", "nurse")
        ward.people["day"] = ward.people["historical_equivalent"]
    case = ward.start_case()
    other = ward.start_case() if key == "Q03" else None
    ward.set_time("17:05", tick=True)
    ward.attempt(case, "no_answer")
    case.initial_attempt = ward.stamped()
    if other:
        ward.attempt(other, "no_answer")
    ward.set_time("17:10")
    ward.booking(case, "18:00")
    if other:
        ward.booking(other, "18:00")
    if key in {"Q01", "Q04", "Q16"}:
        ward.set_time("17:20")
        ward.booking(case, "19:20")
    if key == "Q01":
        ward.set_time("17:30")
        ward.booking(case, "20:40")
    if key in {"Q06", "Q09", "Q11"}:
        ward.set_time("17:30")
        ward.attempt(case, "no_answer", disposition="keep", duplicate=key == "Q11")
    if key == "Q11":
        ward.set_time("17:35")
        ward.attempt(case, "no_answer", disposition="keep")
    if key in {"Q05", "Q06", "Q07"}:
        ward.set_time("17:40")
        ward.handoff(case, "同名" if key == "Q07" else "evening")
    if key in {"Q02", "Q05", "Q10"}:
        ward.set_time("18:01")
        ward.attempt(case, "no_answer", disposition="due")
    if key == "Q02":
        ward.booking(case, "19:20")
        ward.set_time("19:21")
        ward.attempt(case, "reached")
    if key == "Q03":
        ward.set_time("18:01")
        ward.attempt(other, "no_answer", disposition="due")
    if key == "Q05":
        ward.set_time("18:10")
        ward.handoff(case, "night")
    if key == "Q12":
        ward.set_time("18:10")
        ward.late_report(case)
    if key == "Q13":
        ward.set_time("18:10")
        ward.revise(case)
    if key == "Q14":
        ward.set_time("18:10")
        saved = ward.write(
            "revoke",
            "terminal",
            "/api/terminal/revoke",
            {"account": ward.people[case.current][0]},
        )
        assert saved["saved"] is True
        case.paused_nurse = True
    if key == "Q16":
        ward.set_time("19:30")
        ward.attempt(case, "contacted")
    return case
