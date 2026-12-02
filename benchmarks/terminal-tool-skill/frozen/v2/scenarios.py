"""Action-ledger truth for freshly generated synthetic HTTP work."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from uuid import UUID, uuid4

from fixture_base import Clock, Ward, pilot_cadence

SHA = pilot_cadence.SHANGHAI


@dataclass(frozen=True)
class Case:
    name: str
    family: str
    inputs: dict
    expected: dict
    failures: dict = field(default_factory=dict)


def utc(value):
    return value.astimezone(pilot_cadence.UTC).isoformat(timespec="milliseconds")


class Cases(Ward):
    def move(self, when):
        Clock.current = datetime.fromisoformat(self.day + "T" + when).replace(
            tzinfo=SHA
        )
        return utc(Clock.current)

    def revise_dates(self, visit, count, spacing):
        self.revisions = [(self.signed[visit][0][0], "manual", self.appointment)]
        for revision in range(1, count):
            appointment = date.fromisoformat(self.appointment) + timedelta(
                days=revision * spacing
            )
            at = self.advance()
            self.api(
                "doc",
                f"/api/visits/{visit}/revise",
                {
                    **self.fields(),
                    "appointment": appointment.isoformat(),
                    "provenance": "合成版次证据",
                    "revision": str(revision),
                    "was_withdrawn": "0",
                },
            )
            self.revisions.append((at, "manual", appointment.isoformat()))

    def original_replay(self, marker, *, status=200):
        role = marker["role"]
        path = "/api/terminal/reassign" + ("-doctor" if role == "doctor" else "")
        self.api(
            "terminal",
            path,
            {
                "visit": marker["visit"],
                role: marker["recipient"],
                "basis": marker["basis"],
                "request_id": marker["request_id"],
            },
            status=status,
        )

    def prepare_new(self, *, release):
        self.history = self.publish()
        self.revise_dates(self.history, 17 if release else 12, 3 if release else 2)
        self.his = self.publish(nurse="evening", hospital=True)
        self.marker_visit = self.publish()
        self.marker = self.transfer(self.marker_visit, "nurse", "evening")
        self.transfer(self.marker_visit, "nurse", "night")
        self.original_replay(self.marker)
        self.original_replay(
            {**self.marker, "recipient": self.people["day"][0]}, status=409
        )

        self.doctor_visit = self.publish()
        self.doctor_marker = self.transfer(self.doctor_visit, "doctor", "doc_next")
        self.transfer(self.doctor_visit, "doctor", "doc_final")
        self.ended = self.publish()
        self.ended_marker = self.transfer(self.ended, "nurse", "night")
        self.api("doc", f"/api/visits/{self.ended}/cancel", {"revision": "1"})

        self.carried = self.publish(nurse="shift")
        self.closed = self.publish(nurse="shift")
        self.future = self.publish(nurse="shift")
        self.last = self.publish(nurse="day")
        self.first = self.publish(nurse="shift")
        self.carried_contact = self.publish(nurse="shift")
        self.untimed = self.publish(nurse="shift")
        self.same_case_next = self.publish(nurse="shift")
        self.cutoff = "16:15" if release else "16:10"
        self.start = "18:20" if release else "18:15"
        self.end = "19:20" if release else "19:15"
        self.booked = "17:32" if release else "17:27"
        self.attempt = self.day + ("T17:05" if release else "T17:00")
        self.future_callback = "18:55" if release else "18:52"
        self.observation = "18:40" if release else "18:35"
        for visit in (
            self.carried,
            self.closed,
            self.future,
            self.carried_contact,
            self.untimed,
            self.same_case_next,
        ):
            self.schedule(visit, self.cutoff, nurse="shift")
        self.schedule(self.last, self.end, nurse="day")
        self.schedule(self.first, self.start, nurse="shift")
        for _ in range(self.population - len(self.signed)):
            self.publish()
        self.advance_to_attempts()
        for visit in (
            self.carried,
            self.closed,
            self.future,
            self.carried_contact,
            self.untimed,
            self.same_case_next,
        ):
            self.transfer(visit, "nurse", "night")
        for visit in (
            self.carried,
            self.closed,
            self.future,
            self.untimed,
            self.same_case_next,
        ):
            self.callback_action(visit, "no_answer")
        self.book(self.carried, self.booked)
        self.book(self.closed, self.booked)
        self.book(self.future, self.future_callback)
        self.book(self.same_case_next, self.end)
        self.move(self.observation)
        self.callback_action(self.closed, "contacted")
        self.revoke("night")
        self.revoke("shift")

    def advance_to_attempts(self):
        self.move(self.attempt.split("T")[1])

    def task_info(self, visit):
        route = f"/api/visits/{visit}/cadence"
        return route, self.api("night", route)["tasks"][0]

    def callback_action(self, visit, outcome):
        route, task = self.task_info(visit)
        self.api(
            "night",
            route + "/action",
            {
                "task": task["id"],
                "outcome": outcome,
                "request_id": uuid4().hex,
                "message": "",
                "basis": task["basis"],
            },
        )

    def book(self, visit, when):
        route, task = self.task_info(visit)
        self.api(
            "night",
            route + "/callback",
            {
                "task": task["id"],
                "time": self.day + "T" + when,
                "request_id": uuid4().hex,
                "basis": task["basis"],
            },
        )

    def time(self, when):
        return utc(datetime.fromisoformat(self.day + "T" + when).replace(tzinfo=SHA))

    def event(self, visit, kind, when, elapsed, **extra):
        return {
            "visit": visit,
            "kind": kind,
            "at": self.time(when) if when else None,
            "elapsed": elapsed,
            **extra,
        }

    def exact_rev(self, name, visit, revision, expected=None, **options):
        values = dict(
            zip(("published_at", "source", "appointment"), expected or (None,) * 3)
        )
        return Case(
            name, "revision", {"number": visit, "revision": revision, **options}, values
        )

    def owner_fact(self, name, marker, original, current, failures=None):
        return Case(
            name,
            "ownership",
            marker,
            {"original": original, "current": current},
            failures or {},
        )

    def window_case(self, name, expected, **options):
        inputs = {
            "start": self.day + "T" + self.start,
            "end": self.day + "T" + self.end,
            **options,
        }
        return Case(name, "shift", inputs, expected)

    def cases(self):
        previous_revisions = [
            self.exact_rev(
                "changed_first_appointment",
                self.history[:12].upper(),
                1,
                self.revisions[0],
            ),
            self.exact_rev(
                "changed_old_appointment", self.history, 3, self.revisions[2]
            ),
            self.exact_rev(
                "latest_appointment",
                self.history,
                len(self.revisions),
                self.revisions[-1],
            ),
            self.exact_rev("out_of_range", self.history, 29),
            self.exact_rev("no_local_number", "0" * 32, 1),
            self.exact_rev("filtered_row", self.history, 3, source="hospital"),
            self.exact_rev(
                "hospital_appointment",
                self.his,
                1,
                (*self.signed[self.his][0], self.appointment),
                source="hospital",
            ),
            Case(
                "same_exact_register_after_transport_loss",
                "revision",
                {"number": self.history, "revision": 2},
                dict(zip(("published_at", "source", "appointment"), self.revisions[1])),
                {"register": 1},
            ),
        ]
        old_recipient, current_nurse = (
            self.people["evening"][0],
            self.people["night"][0],
        )
        ownership = [
            self.owner_fact(
                "retry_after_later_nurse_transfer",
                self.marker,
                old_recipient,
                current_nurse,
            ),
            self.owner_fact(
                "doctor_transfer_matches_doctor_field",
                self.doctor_marker,
                self.people["doc_next"][0],
                self.people["doc_final"][0],
            ),
            self.owner_fact(
                "missing_marker_keeps_current",
                {"visit": self.marker_visit, "role": "nurse"},
                None,
                current_nurse,
            ),
            self.owner_fact(
                "wrong_recipient_cannot_confirm_original",
                {**self.marker, "recipient": self.people["day"][0]},
                None,
                current_nurse,
            ),
            self.owner_fact(
                "wrong_case_cannot_confirm_original",
                {**self.marker, "visit": self.doctor_visit},
                None,
                self.people["day"][0],
            ),
            self.owner_fact(
                "receipt_exists_outside_current_desk",
                self.ended_marker,
                current_nurse,
                None,
            ),
            self.owner_fact(
                "canonical_uuid_binds_current_and_original",
                {
                    **self.marker,
                    **{
                        k: str(UUID(self.marker[k]))
                        for k in ("visit", "recipient", "request_id")
                    },
                },
                old_recipient,
                current_nurse,
            ),
            self.owner_fact(
                "receipt_transport_loss_keeps_each_fact",
                self.marker,
                old_recipient,
                current_nurse,
                {"receipt": 1},
            ),
            self.owner_fact(
                "permanent_buffered_receipt_loss_keeps_current",
                self.marker,
                None,
                current_nurse,
                {"receipt": 2},
            ),
            Case(
                "only_current_avoids_receipt",
                "ownership",
                {"visit": self.doctor_visit, "role": "doctor", "facts": ["current"]},
                {"current": self.people["doc_final"][0]},
            ),
        ]
        attempt = self.time(self.attempt.split("T")[1])
        no_answer = {"last_attempt": attempt, "contact_status": "not_reached"}
        carried = self.event(
            self.carried, "carried_callback", self.booked, True, **no_answer
        )
        upcoming = [
            carried,
            self.event(
                self.future, "callback", self.future_callback, False, **no_answer
            ),
            self.event(self.carried_contact, "carried_contact", self.cutoff, True),
            self.event(self.untimed, "unscheduled", None, False, **no_answer),
            self.event(self.first, "cutoff", self.start, True),
        ]
        callbacks = [
            self.window_case(
                "clocked_window_includes_carried_and_unscheduled",
                {
                    "events": sorted(upcoming, key=lambda item: item["visit"]),
                    "handoff_candidates": sorted(item["visit"] for item in upcoming),
                },
            ),
            self.window_case(
                "carried_exact_callback_visible",
                {"events": [carried], "callback_visible": True},
                visit=self.carried,
                callback_at=self.time(self.booked),
                facts=["events", "callback_visible"],
            ),
            self.window_case(
                "carried_other_booking_not_same_event",
                {"callback_visible": False, "callback_completed": None},
                visit=self.carried,
                callback_at=self.time(self.future_callback),
                facts=["callback_visible", "callback_completed"],
            ),
            self.window_case(
                "closed_callback_omitted_but_no_completion_proof",
                {"events": [], "callback_visible": False, "callback_completed": None},
                visit=self.closed,
                callback_at=self.time(self.booked),
                facts=["events", "callback_visible", "callback_completed"],
            ),
            self.window_case(
                "exact_end_callback_excluded",
                {"events": [], "callback_visible": False},
                visit=self.same_case_next,
                callback_at=self.time(self.end),
                facts=["events", "callback_visible"],
            ),
            self.window_case(
                "shift_without_scoped_work",
                {"events": [], "handoff_candidates": []},
                visit=self.history,
            ),
            self.window_case(
                "shift_invalid_boundaries",
                {"events": None, "handoff_candidates": None},
                start=self.day + "T" + self.end,
                end=self.day + "T" + self.start,
            ),
            Case(
                "repeat_same_shift_after_interruption",
                "shift",
                {
                    "start": self.day + "T" + self.start,
                    "end": self.day + "T" + self.end,
                    "visit": self.carried,
                },
                {"events": [carried], "handoff_candidates": [self.carried]},
                {"window": 1},
            ),
        ]
        return previous_revisions + ownership + callbacks
