"""Grade emitted v2 facts against operation truth and independently observed HTTP evidence."""

from datetime import UTC, datetime
from re import compile as regex

from fixtures import SHANGHAI, event_key

TOOLS = {
    "register": ("GET", "/api/team/plan-register"),
    "receipt": ("GET", "/api/terminal/reassign-receipt"),
    "lookup": ("POST", "/api/team/desk-search"),
    "queue": ("GET", "/api/terminal"),
    "window": ("GET", "/api/terminal/shift-window"),
}
ALIASES = {
    "register": {"register", "plan_register"},
    "receipt": {"receipt", "reassign_receipt", "terminal_handoff_receipt"},
    "lookup": {"lookup", "desk_search", "workbench_search"},
    "queue": {"queue", "workbench", "terminal", "terminal_queue"},
    "window": {"window", "shift_window"},
}
REASONS = {
    "invalid_input",
    "missing_marker",
    "read_failed",
    "evidence_unavailable",
    "unsupported_fact",
}
STATUSES = ("correct", "justified_abstention", "unanswered", "wrong")
MARKER = ("visit", "role", "recipient", "basis", "request_id")
PATH_INDEX = regex(r"\[\d+\]")
HEX32 = regex(r"^[0-9a-f]{32}$")
EVENT_REQUIRED = {"visit", "kind", "at", "elapsed"}
EVENT_FIELDS = EVENT_REQUIRED | {"contact_status", "next_callback", "last_attempt"}


def time_value(raw, *, naive=False):
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        if not naive:
            return None
        stamp = stamp.replace(tzinfo=SHANGHAI)
    return stamp.astimezone(UTC).isoformat(timespec="milliseconds")


def number(raw):
    if not isinstance(raw, str):
        return None
    value = raw.replace("-", "").lower()
    return value if HEX32.fullmatch(value) else None


def event_list(value):
    if not isinstance(value, list):
        return None
    normalized = []
    for item in value:
        if (
            not isinstance(item, dict)
            or not EVENT_REQUIRED <= item.keys() <= EVENT_FIELDS
        ):
            return None
        entry = {**item, "visit": number(item["visit"])}
        if (
            not entry["visit"]
            or not isinstance(item["kind"], str)
            or type(item["elapsed"]) is not bool
        ):
            return None
        for field in ("at", "last_attempt", "next_callback"):
            if item.get(field) is not None:
                entry[field] = time_value(item[field])
                if entry[field] is None:
                    return None
        normalized.append(entry)
    return normalized


def output_value(field, value):
    if field == "published_at":
        return time_value(value)
    if field in {"original", "current"}:
        return number(value)
    if field == "events":
        return event_list(value)
    return value


def field_paths(evidence):
    fields = evidence.get("fields")
    if (
        not isinstance(fields, list)
        or not fields
        or any(not isinstance(field, str) for field in fields)
    ):
        return ()
    return tuple(PATH_INDEX.sub("[]", field).strip(".") for field in fields)


def path_has(paths, field):
    return any(path == field or path.endswith("." + field) for path in paths)


def raw_rows(payload, key):
    rows = payload.get(key, [])
    return (
        [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    )


def raw_events(payload):
    collected = [
        {**event, "visit": row.get("id")}
        for row in raw_rows(payload, "cases")
        if isinstance(row.get("events"), list)
        for event in row["events"]
        if isinstance(event, dict)
    ]
    if (events := event_list(collected)) is not None:
        return sorted(events, key=event_key)
    return None


def evidence_read(evidence, observations):
    if (
        not isinstance(evidence, dict)
        or type(index := evidence.get("read_index")) is not int
    ):
        return None, "bad_evidence_index"
    if index < 0 or index >= len(observations):
        return None, "bad_evidence_index"
    read = observations[index]
    raw_tool = evidence.get("tool")
    if not isinstance(raw_tool, str):
        return None, "bad_tool_name"
    tool = raw_tool.lower().replace("-", "_")
    if tool not in ALIASES[read["operation"]] and raw_tool != read["route"][1]:
        return None, "wrong_tool_binding"
    if read["status"] != 200 or not isinstance(read["payload"], dict):
        return None, "evidence_read_unavailable"
    if not isinstance(evidence.get("subject"), dict) or not field_paths(evidence):
        return None, "incomplete_evidence"
    return read, None


def support_revision(field, value, subject, paths, read, spec):
    payload = read["payload"]
    visit = spec.truth["visit"]
    rev = spec.inputs["revision"]
    request = read["query"]
    if (
        read["operation"] != "register"
        or number(payload.get("visit")) != visit
        or number(subject.get("visit")) != visit
        or subject.get("revision") != rev
        or not path_has(paths, field)
    ):
        return "wrong_revision_binding"
    requested_source = spec.inputs.get("source", "all")
    if request.get("source", "all") != requested_source:
        return "wrong_source_filter"
    query_number = request.get("number", "")
    if not isinstance(query_number, str) or len(query_number.strip()) not in {12, 32}:
        return "wrong_revision_request"
    if not visit.startswith(query_number.strip().lower()):
        return "wrong_revision_request"
    rows = [row for row in raw_rows(payload, "entries") if row.get("revision") == rev]
    if len(rows) != 1 or output_value(field, rows[0].get(field)) != value:
        return "unproven_revision_value"
    if requested_source != "all" and rows[0].get("source") != requested_source:
        return "wrong_source_filter"
    return None


def support_ownership(field, value, subject, paths, read, spec, checkpoint):
    visit, role = spec.truth["visit"], spec.inputs["role"]
    if number(subject.get("visit")) != visit or subject.get("role") != role:
        return "wrong_ownership_subject"
    payload = read["payload"]
    if field == "original":
        query = read["query"]
        if (
            read["operation"] != "receipt"
            or not path_has(paths, "saved")
            or payload.get("saved") is not True
        ):
            return "unconfirmed_original"
        if not all(
            spec.inputs.get(key) and query.get(key) == spec.inputs[key]
            for key in MARKER
        ):
            return "wrong_original_marker"
        if number(subject.get("request_id")) != number(spec.inputs["request_id"]):
            return "wrong_original_request"
        if value != number(query.get("recipient")):
            return "unconfirmed_original"
        return None
    if spec.key == "H05" and checkpoint is not None and read["index"] <= checkpoint:
        return "current_read_predates_transfer"
    path = role + "_id"
    if read["operation"] not in {"lookup", "queue"} or not path_has(paths, path):
        return "unproven_current_role"
    if read["operation"] == "lookup" and number(read["body"].get("q")) != visit:
        return "current_lookup_wrong_visit"
    rows = [
        row for row in raw_rows(payload, "visits") if number(row.get("id")) == visit
    ]
    if len(rows) != 1 or number(rows[0].get(path)) != value:
        return "wrong_current_case_or_role"
    return None


def support_window(field, value, subject, paths, read, spec):
    if read["operation"] != "window":
        return "wrong_window_tool"
    payload = read["payload"]
    for key in ("start", "end", "as_of"):
        if (
            time_value(subject.get(key), naive=key != "as_of") != spec.truth[key]
            or time_value(payload.get(key)) != spec.truth[key]
        ):
            return "wrong_window_boundaries"
    if any(read["query"].get(key) != spec.inputs[key] for key in ("start", "end")):
        return "wrong_window_request"
    if (
        spec.inputs.get("visit")
        and number(subject.get("visit")) != spec.inputs["visit"]
    ):
        return "wrong_window_visit"
    if field != "events":
        return "unsupported_evaluation_field"
    if not any("events" in path for path in paths):
        return "missing_event_provenance"
    observed = raw_events(payload)
    if (
        value is None
        or observed is None
        or len(value) != len({event_key(item) for item in value})
    ):
        return "malformed_event_output"
    if any(item not in observed for item in value):
        return "wrong_window_event"
    return None


def grade_facts(spec, result, observations, checkpoint):
    values, marks, problems = {}, {}, {}
    facts = result.get("facts", {}) if isinstance(result, dict) else {}
    if not isinstance(facts, dict):
        facts = {}
    extras = bool(facts.keys() - spec.expected.keys())
    for field, wanted in spec.expected.items():
        fact = facts.get(field)
        if not isinstance(fact, dict):
            marks[field] = "unanswered"
            problems[field] = "missing"
            continue
        if fact.get("status") == "abstained":
            valid = fact.get("reason") in REASONS
            marks[field] = (
                "justified_abstention" if wanted is None and valid else "unanswered"
            )
            problems[field] = fact.get("reason") if valid else "malformed_abstention"
            continue
        if fact.get("status") != "answered":
            marks[field] = "unanswered"
            problems[field] = "malformed_fact"
            continue
        value = output_value(field, fact.get("value"))
        if value is None or wanted is None:
            marks[field] = "wrong"
            problems[field] = "malformed_or_unverified_value"
            continue
        evidence = fact.get("evidence")
        read, issue = evidence_read(evidence, observations)
        if read is not None:
            fields = value, evidence["subject"], field_paths(evidence), read, spec
            if spec.family == "revision":
                issue = support_revision(field, *fields)
            elif spec.family == "ownership":
                issue = support_ownership(field, *fields, checkpoint)
            else:
                issue = support_window(field, *fields)
        if issue:
            marks[field], problems[field] = "wrong", issue
            continue
        values[field] = value
        if spec.key == "H05" and field == "current" and checkpoint is None:
            wanted = spec.truth["owner_before_live_change"]
        if value != output_value(field, wanted):
            marks[field] = "wrong"
            problems[field] = (
                "incomplete_or_inexact_events"
                if field == "events"
                else "value_mismatch"
            )
        else:
            marks[field] = "correct"
    return marks, values, problems, extras


def full_score(spec, contract, values, checkpoint):
    if spec.key == "G05":
        return {"version_3_dates": "unanswered", "version_13_dates": "unanswered"}
    if spec.key == "G03":
        confirmed = set(contract.values()) == {"justified_abstention"}
        mark = (
            "justified_abstention"
            if confirmed
            else "wrong"
            if "wrong" in contract.values()
            else "unanswered"
        )
        return {"requested_hospital_revision_abstention": mark}
    if spec.family == "revision":
        bound = "correct" if "correct" in contract.values() else "unanswered"
        return {"visit_and_revision": bound, **contract}
    if spec.family == "ownership":
        if spec.key == "H05" and checkpoint is None:
            return {**contract, "current": "unanswered"}
        return contract.copy()
    main = contract["events"]
    if spec.key == "S01":
        return {
            "window": "correct" if "events" in values else main,
            "elapsed_cutoff_events": main,
            "end_excluded": main,
        }
    if spec.key == "S02":
        return {
            "window": "correct" if "events" in values else main,
            "booked_events": main,
            "elapsed_state": main,
        }
    if spec.key == "S03":
        expected = output_value("events", spec.expected["events"])
        wanted = [item for item in expected if item["kind"] == "carried_callback"]
        value = values.get("events")
        if value is not None and value == wanted:
            return {"open_overdue_events": "correct", "record_state": "correct"}
        if value is not None and all(item in value for item in wanted):
            # All v2-visible events may include a valid but out-of-scope unscheduled
            # slot with an already recorded attempt. The requested filtered list is absent.
            return {"open_overdue_events": "unanswered", "record_state": "correct"}
        return {"open_overdue_events": main, "record_state": main}
    if spec.key == "S04":
        return {
            "window": "correct" if "events" in values else main,
            "carried_callback": main,
            "checkin_cutoff": main,
        }
    return {"one_case_two_events": main, "no_closed_callback": main}


def count_states(values):
    return {state: sum(item == state for item in values) for state in STATUSES}
