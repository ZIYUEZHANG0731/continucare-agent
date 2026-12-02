"""Create new sealed ward states by the same normal HTTP operations as round 3."""

from fixtures import datestr, event, event_key, local
from runtime import Context, shift_fixture


def shift(ward, vignette):
    day = ward.day
    setup = vignette["setup"]
    if setup == "timed_callback":
        ops = vignette["operations"]
        cutoff_day = datestr(day, ops["cutoff_day"])
        booking_day = datestr(day, ops["book_day"])
        ward.move(cutoff_day, "08:00")
        case = ward.publish()
        ward.schedule_at(case, cutoff_day, ops["cutoff"])
        ward.move(cutoff_day, ops["attempt"], tick=True)
        ward.attempt(case, "no_answer")
        booked = ward.book(case, booking_day, ops["booking"])
        if ops["done"]:
            ward.move(booking_day, ops["done"])
            ward.attempt(case, "contacted")
        return case, {
            "actual_callback_at": booked,
            "actual_callback_completed": bool(ops["done"]),
            "as_of": ward.move(datestr(day, ops["observed_day"]), ops["observed"]),
            "callback_visible": not ops["done"],
        }
    if setup == "late_morning_candidates":
        first, second = ward.publish(), ward.publish()
        ward.schedule_at(first, day, "10:30")
        ward.schedule_at(second, day, "11:10")
        ward.transfer(first, "nurse", "shift")
        ward.revoke("shift")
        return None, {
            "handoff_candidates": [first],
            "as_of": ward.move(day, "11:18", tick=True),
        }
    if setup == "afternoon_mixed_events":
        yesterday = datestr(day, -1)
        ward.move(yesterday, "08:00")
        first, second = ward.publish(), ward.publish()
        ward.schedule_at(first, yesterday, "17:00")
        cutoff = ward.schedule_at(second, day, "16:10")
        ward.move(yesterday, "17:10", tick=True)
        last = ward.attempt(first, "no_answer")
        scheduled = ward.book(first, day, "12:40")
        events = [
            event(
                first,
                "carried_callback",
                scheduled,
                True,
                contact_status="not_reached",
                last_attempt=last,
            ),
            event(
                second,
                "open_contact",
                cutoff,
                True,
                contact_status="new",
                next_callback=None,
            ),
        ]
        return None, {
            "events": sorted(events, key=event_key),
            "as_of": ward.move(day, "16:30", tick=True),
        }
    return shift_fixture(ward, setup)


def staff_temporal(ward, setup):
    case = ward.publish()
    role = "doctor" if "doctor" in setup else "nurse"
    if setup == "same_name_doctor_receipt":
        ward.staff("同名医生", "doctor")
        ward.people["first_named"] = ward.people["同名医生"]
        ward.staff("同名医生", "doctor")
        ward.people["later_named"] = ward.people["同名医生"]
        first, second = "first_named", "later_named"
    else:
        first, second = (
            ("doc_next", "doc_final") if role == "doctor" else ("evening", "night")
        )
    marks = {
        "original": ward.transfer(case, role, first),
        "second": ward.transfer(case, role, second),
    }
    latest = marks["second"]
    if setup == "three_nurse_receipts":
        latest = ward.transfer(case, "nurse", "shift")
    assert marks["original"]["recipient"] != latest["recipient"]
    return case, marks, {role: latest["recipient"]}


def prepare(ward, vignette, stamp):
    inputs, wanted, window, history, owners, receipts = {}, {}, {}, {}, {}, {}
    case = None
    day, setup = ward.day, vignette["setup"]
    if setup == "manual_history":
        case = ward.publish()
        history[1] = {
            "appointment": ward.appointment,
            "published_at": ward.signed[case][0][0],
            "source": "manual",
        }
        shared = vignette.get("same_appointment_versions", [])
        for revision in range(2, vignette["versions"] + 1):
            appointment = datestr(day, 42 if revision in shared else revision + 8)
            history[revision] = ward.sign(case, revision, appointment)
        if shared:
            assert len({history[revision]["appointment"] for revision in shared}) == 1
        owners["nurse"] = ward.owner[case]["nurse"]
    elif setup.endswith("_receipt") or setup == "three_nurse_receipts":
        case, receipts, owners = staff_temporal(ward, setup)
    if planned := vignette.get("revision"):
        fields = {"revision": planned["spoken_revision"], "source": "all"}
        if planned["selection"]:
            assert case
            fields["number"] = case
        inputs["revision"] = fields
    if planned := vignette.get("ownership"):
        fields = {"role": planned["spoken_role"]}
        if planned["selection"]:
            assert case
            fields["visit"] = case
        if marker := planned["visible_marker"]:
            assert receipts[marker]["role"] == planned["spoken_role"]
            fields.update(receipts[marker])
        inputs["ownership"] = fields
    if planned := vignette.get("shift"):
        case, window = shift(ward, vignette)
        inputs["shift"] = {}
        for key in ("start", "end"):
            if key in planned:
                selected = datestr(day, planned[key + "_day"])
                inputs["shift"][key] = f"{selected}T{planned[key]}"
                window[key] = stamp(local(selected, planned[key]))
        if planned.get("selection"):
            assert case
            inputs["shift"]["visit"] = case
        if time := planned.get("callback_time"):
            at = stamp(local(datestr(day, planned["callback_day"]), time))
            assert at == window["actual_callback_at"]
            inputs["shift"]["callback_at"] = at
    for field, expected in vignette["expected"].items():
        if expected == "context_missing":
            wanted[field] = ("context_missing", None)
            continue
        if expected.startswith("tool_unsupported"):
            if expected.endswith("even_when_completed"):
                assert window["actual_callback_completed"]
            wanted[field] = ("tool_unsupported", None)
            continue
        if field in {"appointment", "published_at", "source"}:
            value = history[inputs["revision"]["revision"]][field]
        elif field == "original":
            value = inputs["ownership"]["recipient"]
        elif field == "current":
            value = owners[inputs["ownership"]["role"]]
        else:
            value = window[field]
        wanted[field] = ("ready", value)
    return Context(inputs, wanted, window)
