"""Exercise two synthetic history questions against the frozen hospital HTTP app."""

import json
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from test_browser import voice_browser_server
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle

from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence, stamp
from continucare_v2.pilot_store import PilotStore

REVISION = "28de4a01c1c22874e37ab39110856cbc01a12b07"
DAY = date(2026, 12, 3)
SUBJECT = "TEST-A"
at = datetime(2026, 12, 3, 8, 0, tzinfo=SHANGHAI)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return at.astimezone(tz) if tz else at.replace(tzinfo=None)


def move(hour, minute):
    global at
    at = at.replace(hour=hour, minute=minute)
    return stamp(at)


def read_payload(response, expected):
    assert response.status_code == expected, (
        response.request.method, response.status_code, response.json().get("code")
    )
    return response.json()


def history(*, bind_completion):
    move(8, 0)
    appointment = (DAY + timedelta(days=4)).isoformat()
    day = DAY.isoformat()

    def now():
        return stamp(at)

    def hospital(method, path, _payload, _headers):
        if method == "GET" and path.split("?", 1)[0].endswith("/Appointment"):
            return 200, hospital_bundle(appointment)
        return 404, {}

    with ExitStack() as sessions:
        workspace = Path(sessions.enter_context(TemporaryDirectory(prefix="cc-synthetic-history-")))
        for module in ("pilot_store", "pilot_cadence"):
            sessions.enter_context(patch(f"continucare_v2.{module}.datetime", Clock))
        for module in ("pilot_store", "pilot_shift"):
            sessions.enter_context(patch(f"continucare_v2.{module}.utc_now", now))
        store = PilotStore(workspace / "case.sqlite")
        _, terminal_code = store.issue_staff("合成普通终端", "terminal")
        scheduler = FollowupCadence(store)
        his = sessions.enter_context(stub_api(hospital))
        origin = sessions.enter_context(voice_browser_server(store.path, None, hospital=HospitalReader(his)))

        def client():
            return sessions.enter_context(httpx.Client(base_url=origin, headers={"Origin": origin}, trust_env=False))

        def post(api, route, payload, expected=200):
            return read_payload(api.post(route, json=payload), expected)

        def get(api, route, params=None, expected=200):
            return read_payload(api.get(route, params=params), expected)

        desk = client()
        post(desk, "/api/login", {"code": terminal_code})

        def provision(role, label):
            account = post(desk, "/api/terminal/staff", {"role": role, "name": label}, 201)
            post(desk, "/api/terminal/scope", {"account": account["id"], "subject": SUBJECT, "label": "合成病人"})
            api = client()
            post(api, "/api/login", {"code": account["access_code"]})
            return account["id"], api

        _, doctor = provision("doctor", "合成签发医生")
        original, nurse = provision("nurse", "合成首班护士")
        first_recipient, successor = provision("nurse", "合成接班护士")
        last_recipient, closer = provision("nurse", "合成办结护士")
        unsigned = post(doctor, "/api/hospital/preview", {"subject": SUBJECT})
        issued = post(doctor, "/api/hospital/publish", {
            "subject": SUBJECT, "fingerprint": unsigned["fingerprint"], "kind": "check-appointment",
            "contact": "010-55550123", "instruction": "请带上合成出院小结。",
            "request_id": uuid4().hex, "nurse": original,
        }, 201)
        visit = issued["id"]
        path = "/api/visits/" + visit
        invite = post(nurse, path + "/deliver", {"revision": "1", "request_id": uuid4().hex})
        patient = client()
        post(patient, "/api/invite", {"code": invite["access_code"]})
        get(patient, path)
        post(doctor, path + "/cadence", {
            "revision": "1", "schedule": "0", "enabled": "1", "starts": day, "ends": day,
            "prompt": "09:00", "reminder": "12:00", "cutoff": "17:00", "threshold": "2", "repeat": "daily",
        })

        def current_staff():
            listing = get(desk, "/api/terminal")
            assert listing["hospital_configured"]
            return next(row for row in listing["visits"] if row["id"] == visit)

        def transfer(recipient):
            request = {"visit": visit, "nurse": recipient, "basis": current_staff()["nurse_basis"],
                       "request_id": uuid4().hex}
            assert post(desk, "/api/terminal/reassign", request) == {"saved": True}
            return {**request, "role": "nurse", "recipient": request["nurse"]}

        def active_task(api):
            [task] = [row for row in get(api, path + "/cadence")["tasks"]
                      if row["kind"] == "contact" and not row["closed_at"]]
            return task

        def act(api, outcome, **details):
            task = active_task(api)
            return post(api, path + "/cadence/action", {
                "task": task["id"], "outcome": outcome, "basis": task["basis"],
                "request_id": uuid4().hex, "message": "", **details,
            })

        def book(api, time):
            cmd = uuid4().hex
            task = active_task(api)
            assert post(api, path + "/cadence/callback", {
                "task": task["id"], "time": day + "T" + time, "request_id": cmd, "basis": task["basis"],
            }) == {"saved": True}
            assert active_task(api)["active_booking"] == cmd
            return cmd

        cutoff = move(17, 0)
        scheduler.tick()  # Advance the normal worker once immediately at the fixture's cutoff.
        active_task(nurse)
        first_transfer_time = move(17, 17)
        original_transfer = transfer(first_recipient)
        assert current_staff()["callback_handoff"]["assigned_at"] == first_transfer_time
        move(17, 21)
        act(successor, "no_answer")
        move(17, 23)
        replaced_booking = book(successor, "18:05")
        move(17, 25)
        target_booking = book(successor, "18:10")
        later_transfer_time = move(17, 50)
        transfer(last_recipient)
        move(17, 51)

        window_params = {"start": day + "T16:55", "end": day + "T17:30"}
        window = get(desk, "/api/terminal/shift-window", window_params)
        [window_case] = [row for row in window["cases"] if row["id"] == visit]
        [open_contact] = window_case["events"]
        assert open_contact["kind"] == "open_contact" and open_contact["at"] == cutoff
        latest = current_staff()["callback_handoff"]
        assert latest["assigned_at"] == later_transfer_time
        search = post(desk, "/api/team/desk-search", {"q": visit, "page": "1"})
        [found] = search["visits"]
        assert found["id"] == visit and found["callback_handoff"]["assigned_at"] == later_transfer_time
        confirmed = get(desk, "/api/terminal/reassign-receipt", {
            key: original_transfer[key] for key in ("role", "visit", "recipient", "basis", "request_id")
        })
        assert confirmed == {"saved": True}

        appointment_completed = move(18, 12)
        assert active_task(closer)["active_booking"] == target_booking
        completion = {"completed_booking": target_booking} if bind_completion else {}
        assert act(closer, "contacted", **completion) == {"saved": True}
        register = get(desk, "/api/team/callback-register", {"visit": visit, "day": day})
        items = {row["id"]: row for row in register["entries"]}
        assert set(items) == {target_booking, replaced_booking} and register["next_before"] is None
        slot = stamp(datetime.combine(DAY, datetime.min.time(), SHANGHAI).replace(hour=18, minute=10))
        [original_booking] = [item for item in register["entries"] if item["scheduled_for"] == slot]
        assert original_booking["id"] == target_booking
        predecessor = items[replaced_booking]
        assert original_booking["plan_revision"] == 1
        assert original_booking["completed_at"] == (appointment_completed if bind_completion else None)
        assert original_booking["completed_by_id"] == (last_recipient if bind_completion else None)
        assert original_booking["linked_attempt_count"] == int(bind_completion)
        assert original_booking["replaces"] == replaced_booking
        assert predecessor["replaced_by"] == target_booking
        assert not predecessor["completed_at"]
        assert get(desk, "/api/team/callback-register", {
            "visit": visit, "day": (DAY + timedelta(days=1)).isoformat(),
        })["entries"] == []

        return {
            "release": REVISION, "transport": "real loopback HTTP", "reader": "ordinary hospital terminal",
            "window_handoff_time": {
                "shift_window_status": 200, "case_count": 1, "event_kinds": [open_contact["kind"]],
                "event_at_is_cutoff": open_contact["at"] == cutoff,
                "event_at_is_original_handoff": open_contact["at"] == first_transfer_time,
                "current_workbench_assign_time_is_second_handoff": latest["assigned_at"] == later_transfer_time,
                "exact_case_search_assign_time_is_second_handoff": found["callback_handoff"]["assigned_at"] == later_transfer_time,
                "exact_original_request_receipt_status": 200, "exact_receipt_fields": sorted(confirmed),
                "can_verify_original_request_saved": confirmed["saved"],
                "can_recover_original_handoff_time_after_later_handoff": False,
            },
            "original_booking_completion": {
                "callback_register_status": 200, "number_of_same_day_bookings": len(items),
                "exact_original_booking_matched": original_booking["id"] == target_booking,
                "unique_original_time_matches_booking": original_booking["scheduled_for"] == slot,
                "plan_revision": original_booking["plan_revision"],
                "contact_submission_saved": True,
                "completion_at_matches_action_clock": original_booking["completed_at"] == appointment_completed,
                "completion_actor_matches_closing_nurse": original_booking["completed_by_id"] == last_recipient,
                "linked_attempt_count": original_booking["linked_attempt_count"],
                "replaced_booking_has_separate_chain_and_no_completion": not predecessor["completed_at"],
                "different_day_empty": True,
            },
        }


if __name__ == "__main__":
    bound = history(bind_completion=True)
    unbound = history(bind_completion=False)["original_booking_completion"]
    bound["original_booking_completion"]["unlinked_completion_control"] = unbound
    print(json.dumps(bound, ensure_ascii=False, indent=2))
