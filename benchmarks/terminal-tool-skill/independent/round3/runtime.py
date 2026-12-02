"""Materialize predeclared spoken-task context with ordinary application actions."""

from dataclasses import dataclass

from fixtures import datestr, event, event_key, local


@dataclass(frozen=True)
class Context:
    inputs: dict
    wanted: dict
    window_truth: dict


def shift_fixture(ward, setup):
    day = ward.day
    yesterday = datestr(day, -1)
    next_day = datestr(day, 1)
    case = None
    truth = {}
    if setup == "morning_events":
        case_with_booking, case_with_cutoff = ward.publish(), ward.publish()
        ward.schedule_at(case_with_booking, day, "17:00")
        cutoff = ward.schedule_at(case_with_cutoff, next_day, "07:50")
        ward.move(day, "17:10", tick=True)
        first = ward.attempt(case_with_booking, "no_answer")
        time = ward.book(case_with_booking, next_day, "07:30")
        truth["as_of"] = ward.move(day, "17:20")
        truth["events"] = [
            event(
                case_with_booking,
                "callback",
                time,
                False,
                contact_status="not_reached",
                last_attempt=first,
            ),
            event(case_with_cutoff, "cutoff", cutoff, False),
        ]
    elif setup == "handoff_candidates":
        first, second = ward.publish(), ward.publish()
        ward.schedule_at(first, day, "08:30")
        ward.schedule_at(second, day, "09:15")
        ward.transfer(first, "nurse", "shift")
        ward.revoke("shift")
        truth["as_of"] = ward.move(day, "09:25", tick=True)
        truth["handoff_candidates"] = [first]
    elif setup == "midnight_events":
        ward.move(yesterday, "08:00")
        booked_case, cutoff_case = ward.publish(), ward.publish()
        ward.schedule_at(booked_case, yesterday, "17:00")
        cutoff = ward.schedule_at(cutoff_case, yesterday, "23:10")
        ward.transfer(cutoff_case, "nurse", "shift")
        ward.revoke("shift")
        ward.move(yesterday, "17:10", tick=True)
        first = ward.attempt(booked_case, "no_answer")
        time = ward.book(booked_case, yesterday, "22:00")
        truth["as_of"] = ward.move(day, "00:15", tick=True)
        truth["handoff_candidates"] = [cutoff_case]
        truth["events"] = [
            event(
                booked_case,
                "carried_callback",
                time,
                True,
                contact_status="not_reached",
                last_attempt=first,
            ),
            event(
                cutoff_case,
                "open_contact",
                cutoff,
                True,
                contact_status="new",
                next_callback=None,
            ),
        ]
    elif setup in {
        "afternoon_open_callback",
        "morning_closed_callback",
        "friday_closed_callback",
    }:
        schedule_day, cutoff, attempt_at, booked_at, completed_at, observed = {
            "afternoon_open_callback": (day, "13:00", "13:10", "14:00", None, "15:30"),
            "morning_closed_callback": (
                yesterday,
                "17:00",
                "17:10",
                "08:15",
                "08:20",
                "08:40",
            ),
            "friday_closed_callback": (
                yesterday,
                "17:00",
                "17:10",
                "17:45",
                "18:10",
                "19:15",
            ),
        }[setup]
        if schedule_day != day:
            ward.move(schedule_day, "08:00")
        case = ward.publish()
        ward.schedule_at(case, schedule_day, cutoff)
        ward.move(schedule_day, attempt_at, tick=True)
        ward.attempt(case, "no_answer")
        truth["actual_callback_at"] = ward.book(case, day, booked_at)
        if completed_at:
            ward.move(day, completed_at)
            ward.attempt(case, "contacted")
            truth["actual_callback_completed"] = True
        else:
            truth["actual_callback_completed"] = False
        truth["as_of"] = ward.move(day, observed)
        truth["callback_visible"] = not truth["actual_callback_completed"]
    else:
        assert setup == "empty"
        truth["as_of"] = ward.move(day, "22:00")
    if "events" in truth:
        truth["events"].sort(key=event_key)
    return case, truth


def prepare(ward, vignette, stamp):
    inputs, values, window = {}, {}, {}
    case, original, rows, owners = None, None, {}, {}
    day, setup = ward.day, vignette["setup"]
    if setup == "manual_history":
        case = ward.publish()
        rows[1] = {
            "appointment": ward.appointment,
            "published_at": ward.signed[case][0][0],
            "source": "manual",
        }
        for revision in range(2, vignette["versions"] + 1):
            rows[revision] = ward.sign(case, revision, datestr(day, revision + 8))
        owners["nurse"] = ward.owner[case]["nurse"]
    elif setup.endswith("_receipt"):
        case = ward.publish()
        role = setup.removesuffix("_receipt")
        first, latest = (
            ("doc_next", "doc_final") if role == "doctor" else ("evening", "night")
        )
        original = ward.transfer(case, role, first)
        last = ward.transfer(case, role, latest)
        owners[role] = last["recipient"]
        assert original["recipient"] != owners[role]
    if shift := vignette.get("shift"):
        case, window = shift_fixture(ward, setup)
        request = inputs["shift"] = {}
        for key in ("start", "end"):
            date = datestr(day, shift[key + "_day"])
            request[key] = date + "T" + shift[key]
            window[key] = stamp(local(date, shift[key]))
        if shift.get("selection"):
            assert case
            request["visit"] = case
        if time := shift.get("callback_time"):
            request["callback_at"] = stamp(
                local(datestr(day, shift["callback_day"]), time)
            )
            assert request["callback_at"] == window["actual_callback_at"]
    if revision := vignette.get("revision"):
        request = inputs["revision"] = {
            "revision": revision["spoken_revision"],
            "source": "all",
        }
        if revision["selection"]:
            assert case and revision["selection"] == "case"
            request["number"] = case
    if ownership := vignette.get("ownership"):
        request = inputs["ownership"] = {"role": ownership["spoken_role"]}
        if ownership["selection"]:
            assert case and ownership["selection"] == "case"
            request["visit"] = case
        if ownership["visible_marker"]:
            assert original and original["role"] == ownership["spoken_role"]
            request.update(original)
    for name, expected in vignette["expected"].items():
        if expected == "context_missing":
            values[name] = ("context_missing", None)
        elif expected == "tool_unsupported_even_when_completed":
            assert window["actual_callback_completed"]
            values[name] = ("tool_unsupported", None)
        elif name in {"appointment", "published_at", "source"}:
            value = rows[inputs["revision"]["revision"]][name]
            assert expected != "manual" or value == expected
            values[name] = ("ready", value)
        elif name in {"original", "current"}:
            value = (
                original["recipient"]
                if name == "original"
                else owners[inputs["ownership"]["role"]]
            )
            values[name] = ("ready", value)
        else:
            assert name in window
            values[name] = ("ready", window[name])
    return Context(inputs, values, window)
