"""Read and bind observable terminal facts from a finite, reviewable skill."""

import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from prior import EXPERT as PRIOR_RECIPES
from prior import MARKER, PROJECT, ReadTools, owner_row

SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULTS = {
    "revision": ("published_at", "source", "appointment"),
    "ownership": ("original", "current"),
    "shift": ("events", "handoff_candidates"),
}
SHIFT_EXTRA = ("callback_visible", "callback_completed")
KINDS = {
    "callback",
    "carried_callback",
    "cutoff",
    "unscheduled",
    "carried_contact",
    "open_contact",
}
CALLBACKS = {"callback", "carried_callback"}
CONTACT_STATES = {"booked", "awaiting_time", "not_reached", "new"}
BINDINGS = {
    "published_at": ("published_at",),
    "source": ("source",),
    "appointment": ("appointment",),
}
EVENT_FIELDS = (
    "kind",
    "at",
    "elapsed",
    "contact_status",
    "next_callback",
    "last_attempt",
)


@dataclass(frozen=True)
class Skill:
    register: str = "exact"
    revision_select: str = "exact"
    appointment_from: str = "appointment"
    workbench: str = "lookup"
    owner_from: str = "row"
    window_projection: str = "all"
    retry: bool = True


EXPERT = Skill()


class ObservedTools(ReadTools):
    def __init__(self, client):
        super().__init__(client)
        self.payloads = []
        self.inputs = []

    def read(self, operation, fields, bindings):
        if len(self.trace) >= self.budget:
            return None
        payload = super().read(operation, fields, bindings)
        self.payloads.append(payload)
        self.inputs.append(fields.copy())
        return payload

    def inspect(self, operation, fields, bindings, *, retry=False):
        result = self.read(operation, fields, bindings)
        if (
            result is None
            and retry
            and self.trace
            and self.trace[-1].status == 0
            and len(self.trace) < self.budget
        ):
            result = self.read(operation, fields, bindings)
        return len(self.trace) - 1, result


def requested(family, inputs):
    defaults = DEFAULTS[family]
    facts = inputs.get("facts", list(defaults))
    allowed = defaults + (SHIFT_EXTRA if family == "shift" else ())
    if (
        not isinstance(facts, list)
        or not all(isinstance(name, str) and name in allowed for name in facts)
        or len(facts) != len(set(facts))
    ):
        raise ValueError("Invalid fact list in structured task")
    return facts


def visit_id(value):
    if not isinstance(value, str):
        return None
    if re.fullmatch(r"[a-f0-9]{32}", value):
        return value
    if not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value):
        return None
    return UUID(value).hex


def iso_time(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def date_string(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def local_time(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value
    ):
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=SHANGHAI)
    except ValueError:
        return None


def as_answer(value, tool, index, fields, subject):
    return {
        "status": "answered",
        "value": value,
        "evidence": {
            "tool": tool,
            "read_index": index,
            "fields": list(fields),
            "subject": subject,
        },
    }


def abstain(reason):
    return {"status": "abstained", "reason": reason}


def unavailable(names, reason):
    return {name: abstain(reason) for name in names}


def read_revision(inputs, names, skill, tools):
    number, revision, source = (
        inputs.get("number"),
        inputs.get("revision"),
        inputs.get("source", "all"),
    )
    if isinstance(number, str):
        number = number.strip().lower()
    if (
        not isinstance(number, str)
        or not re.fullmatch(r"(?:[0-9a-f]{12}|[0-9a-f]{32})", number)
        or type(revision) is not int
        or not 1 <= revision <= 2**63 - 1
        or source not in ("all", "manual", "hospital")
    ):
        return unavailable(names, "invalid_input")
    fields = {"number": number, "source": source}
    bindings = {"number": "input.number", "source": "input.source/default"}
    if skill.register == "exact":
        fields["revision"], bindings["revision"] = str(revision), "input.revision"
    elif skill.register == "before" and revision < 2**63 - 1:
        fields["before"], bindings["before"] = str(revision + 1), "input.revision+1"
    elif skill.register == "exclusive":
        fields["before"], bindings["before"] = str(revision), "input.revision"
    index, payload = tools.inspect("register", fields, bindings, retry=skill.retry)
    if payload is None:
        return unavailable(names, "read_failed")
    visit, entries = payload.get("visit"), payload.get("entries")
    if (
        not visit_id(visit)
        or not visit.startswith(number)
        or not isinstance(entries, list)
    ):
        return unavailable(names, "evidence_unavailable")
    matches = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and type(entry.get("revision")) is int
        and (skill.revision_select == "first" or entry["revision"] == revision)
    ]
    if not matches or (len(matches) != 1 and skill.revision_select != "first"):
        return unavailable(names, "evidence_unavailable")
    row = matches[0]
    row_source = row.get("source")
    if row_source not in ("manual", "hospital") or (
        source != "all" and row_source != source
    ):
        return unavailable(names, "evidence_unavailable")
    mapping = {**BINDINGS, "appointment": (skill.appointment_from,)}
    answer = {}
    for name in names:
        field = mapping[name][0]
        value = row.get(field)
        if name == "published_at":
            valid = iso_time(value) is not None
        elif name == "appointment" and field == "published_at":
            # Candidate hypothesis only. Deliberately tested against signed dates.
            stamp = iso_time(value)
            value = stamp.astimezone(SHANGHAI).date().isoformat() if stamp else None
            valid = value is not None
        elif name == "appointment":
            valid = date_string(value) is not None
        else:
            valid = value == row_source
        answer[name] = (
            as_answer(
                value,
                "register",
                index,
                ("visit", "entries[].revision", "entries[]." + field),
                {"visit": visit, "revision": row["revision"]},
            )
            if valid
            else abstain("evidence_unavailable")
        )
    return answer


def read_ownership(inputs, names, skill, tools):
    visit, role = visit_id(inputs.get("visit")), inputs.get("role")
    if not visit or role not in ("nurse", "doctor"):
        return unavailable(names, "invalid_input")
    answer = {}
    if "original" in names:
        fields = {field: inputs.get(field) for field in MARKER}
        fields.update(
            visit=visit,
            recipient=visit_id(fields["recipient"]),
            request_id=visit_id(fields["request_id"]),
        )
        if not all(isinstance(value, str) and value for value in fields.values()):
            answer["original"] = abstain("missing_marker")
        else:
            index, payload = tools.inspect(
                "receipt",
                fields,
                {key: "input." + key for key in MARKER},
                retry=skill.retry,
            )
            if payload and payload.get("saved") is True:
                answer["original"] = as_answer(
                    fields["recipient"],
                    "receipt",
                    index,
                    ("saved",),
                    {"visit": visit, "role": role, "request_id": fields["request_id"]},
                )
            else:
                answer["original"] = abstain(
                    "read_failed" if payload is None else "evidence_unavailable"
                )
    if "current" in names:
        if skill.owner_from == "original":
            prior = answer.get("original", {})
            answer["current"] = (
                prior
                if prior.get("status") == "answered"
                else abstain("evidence_unavailable")
            )
            return answer
        fields, bindings = {}, {}
        if skill.workbench == "lookup":
            fields = {"q": visit, "page": "1"}
            bindings = {"q": "input.visit", "page": "first_page"}
        index, payload = tools.inspect(
            skill.workbench, fields, bindings, retry=skill.retry
        )
        row = owner_row(payload, visit)
        field = role + "_id"
        if not row or not visit_id(row.get(field)):
            answer["current"] = abstain(
                "read_failed" if payload is None else "evidence_unavailable"
            )
        else:
            answer["current"] = as_answer(
                row[field],
                skill.workbench,
                index,
                ("visits[].id", "visits[]." + field),
                {"visit": visit, "role": role},
            )
    return answer


def events_for_case(case, start, end, as_of):
    events = case.get("events")
    if not isinstance(events, list) or not events:
        return None
    output = []
    seen = set()
    for event in events:
        if not isinstance(event, dict) or not all(
            name in event for name in EVENT_FIELDS[:3]
        ):
            return None
        kind, at, elapsed = (event[field] for field in EVENT_FIELDS[:3])
        if kind not in KINDS or type(elapsed) is not bool:
            return None
        when = iso_time(at)
        if kind == "unscheduled":
            if at is not None or elapsed:
                return None
        elif when is None or elapsed != (when <= as_of):
            return None
        elif kind in {"carried_callback", "carried_contact"}:
            if when >= start or not elapsed:
                return None
        elif not start <= when < end:
            return None
        key = kind, when
        if key in seen:
            return None
        seen.add(key)
        if "contact_status" in event and event["contact_status"] not in CONTACT_STATES:
            return None
        if "last_attempt" in event:
            attempt = iso_time(event["last_attempt"])
            if attempt is None or attempt > as_of:
                return None
        if (
            event.get("next_callback") is not None
            and iso_time(event["next_callback"]) is None
        ):
            return None
        output.append(
            {
                "visit": case["id"],
                **{key: event[key] for key in EVENT_FIELDS if key in event},
            }
        )
    return output


def event_key(event):
    return event["visit"], event["at"] is None, iso_time(event["at"]), event["kind"]


def read_shift(inputs, names, skill, tools):
    answer = (
        {"callback_completed": abstain("unsupported_fact")}
        if "callback_completed" in names
        else {}
    )
    names = [name for name in names if name != "callback_completed"]
    visit = visit_id(inputs.get("visit"))
    callback_at = iso_time(inputs.get("callback_at"))
    if "callback_visible" in names and (
        visit is None or ("callback_at" in inputs and callback_at is None)
    ):
        answer["callback_visible"] = abstain("invalid_input")
        names.remove("callback_visible")
    start, end = (local_time(inputs.get(field)) for field in ("start", "end"))
    if not names:
        return answer
    if (
        start is None
        or end is None
        or start >= end
        or ("visit" in inputs and not visit)
    ):
        return {**answer, **unavailable(names, "invalid_input")}
    index, payload = tools.inspect(
        "window",
        {key: inputs[key] for key in ("start", "end")},
        {key: "input." + key for key in ("start", "end")},
        retry=skill.retry,
    )
    if payload is None:
        return {**answer, **unavailable(names, "read_failed")}
    found_start, found_end, as_of = (
        iso_time(payload.get(field)) for field in ("start", "end", "as_of")
    )
    cases = payload.get("cases")
    if (
        found_start != start
        or found_end != end
        or as_of is None
        or not isinstance(cases, list)
    ):
        return {**answer, **unavailable(names, "evidence_unavailable")}
    if any(
        not isinstance(case, dict) or not visit_id(case.get("id")) for case in cases
    ):
        return {**answer, **unavailable(names, "evidence_unavailable")}
    ids = [case["id"] for case in cases]
    if len(ids) != len(set(ids)):
        return {**answer, **unavailable(names, "evidence_unavailable")}

    cases = [case for case in cases if visit is None or case["id"] == visit]
    available = all(
        type(case.get("nurse_available")) is bool
        and type(case.get("eligible_successor")) is bool
        for case in cases
    )
    handoff = sorted(
        case["id"]
        for case in cases
        if case.get("nurse_available") is False
        and case.get("eligible_successor") is True
    )
    subject = {
        "start": inputs["start"],
        "end": inputs["end"],
        "as_of": payload["as_of"],
    }
    if visit:
        subject["visit"] = visit
    envelope = ("start", "end", "as_of", "cases[].id")
    if "handoff_candidates" in names:
        answer["handoff_candidates"] = (
            as_answer(
                handoff,
                "window",
                index,
                (*envelope, "cases[].nurse_available", "cases[].eligible_successor"),
                subject.copy(),
            )
            if available
            else abstain("evidence_unavailable")
        )
    event_names = set(names) & {"events", "callback_visible"}
    if not event_names:
        return answer
    grouped = [events_for_case(case, start, end, as_of) for case in cases]
    if any(group is None for group in grouped):
        return {**answer, **unavailable(event_names, "evidence_unavailable")}
    events = sorted(
        (event for group in grouped if group for event in group), key=event_key
    )
    if skill.window_projection == "in_window":
        events = [event for event in events if not event["kind"].startswith("carried_")]
    event_fields = tuple("cases[].events[]." + field for field in EVENT_FIELDS)
    if "events" in event_names:
        answer["events"] = as_answer(
            events, "window", index, (*envelope, *event_fields), subject.copy()
        )
    if "callback_visible" in event_names:
        active = any(
            event["kind"] in CALLBACKS
            and (callback_at is None or iso_time(event["at"]) == callback_at)
            for event in events
        )
        if callback_at is not None:
            subject["callback_at"] = inputs["callback_at"]
        answer["callback_visible"] = as_answer(
            active, "window", index, (*envelope, *event_fields[:2]), subject
        )
    return answer


READERS = {"revision": read_revision, "ownership": read_ownership, "shift": read_shift}


def run_prior(inputs, names, family, tools):
    """Surface only facts emitted as typed values by the already frozen program."""
    supported = {
        "revision": ("published_at", "source"),
        "ownership": ("original", "current"),
        "shift": ("handoff_candidates",),
    }[family]
    names = [name for name in names if name in supported]
    answer = unavailable(names, "evidence_unavailable")
    if not names:
        return answer
    prior, reads = PROJECT[family](PRIOR_RECIPES[family], inputs, tools), tools.trace
    if prior is None:
        return answer
    index = len(reads) - 1
    payload = tools.payloads[index]
    if family == "revision":
        subject = {"visit": payload["visit"], "revision": inputs["revision"]}
        for name, value in zip(("published_at", "source"), prior):
            if name in names:
                answer[name] = as_answer(
                    value,
                    "register",
                    index,
                    ("visit", "entries[].revision", "entries[]." + name),
                    subject,
                )
    elif family == "ownership":
        subject = {"visit": inputs["visit"], "role": inputs["role"]}
        if "original" in names:
            answer["original"] = as_answer(
                prior[0],
                "receipt",
                0,
                ("saved",),
                {**subject, "request_id": inputs["request_id"]},
            )
        if "current" in names:
            answer["current"] = as_answer(
                prior[1],
                "lookup",
                index,
                ("visits[].id", "visits[]." + inputs["role"] + "_id"),
                subject,
            )
    elif "handoff_candidates" in names:
        subject = {
            "start": inputs["start"],
            "end": inputs["end"],
            "as_of": payload["as_of"],
        }
        ids = list(prior)
        if "visit" in inputs:
            scope = visit_id(inputs["visit"])
            if scope is None:
                return answer
            ids = [value for value in ids if value == scope]
            subject["visit"] = scope
        answer["handoff_candidates"] = as_answer(
            ids,
            "window",
            index,
            (
                "start",
                "end",
                "as_of",
                "cases[].id",
                "cases[].nurse_available",
                "cases[].eligible_successor",
            ),
            subject,
        )
    return answer


def recorded_run(client, family, inputs, strategy):
    names = requested(family, inputs)
    tools = ObservedTools(client)
    if strategy == "prior":
        facts = run_prior(inputs, names, family, tools)
    elif strategy == "expert" or isinstance(strategy, Skill):
        facts = READERS[family](
            inputs, names, EXPERT if strategy == "expert" else strategy, tools
        )
    else:
        raise ValueError("Unknown strategy")
    return {
        "facts": {name: facts[name] for name in names if name in facts},
        "trace": [asdict(item) for item in tools.trace],
    }, tools


def run(client, family, inputs, strategy):
    """Common evaluator entry point. Run without persisting source payloads."""
    result, _ = recorded_run(client, family, inputs, strategy)
    return result
