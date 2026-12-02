"""Score emitted facts against synthetic action truth and bound HTTP evidence."""

from dataclasses import asdict, dataclass
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx

from facts import recorded_run
from prior import MAX_READS, TOOLS


def canonical_uuid(value):
    try:
        return UUID(value).hex
    except (TypeError, ValueError, AttributeError):
        return None


def source_matches(name, fact, case, tools):
    evidence = fact.get("evidence", {})
    index = evidence.get("read_index")
    if type(index) is not int or not 0 <= index < len(tools.trace):
        return False
    reading = tools.trace[index]
    data, query = tools.payloads[index], tools.inputs[index]
    if not data or reading.status != 200 or evidence.get("tool") != reading.operation:
        return False
    subject, fields = evidence.get("subject"), evidence.get("fields")
    if not isinstance(subject, dict) or not isinstance(fields, list):
        return False
    paths = set(fields)
    value = fact.get("value")
    inputs = case.inputs
    if case.family == "revision":
        expected_source = inputs.get("source", "all")
        target = inputs["revision"]
        visit = data.get("visit")
        rows = [row for row in data.get("entries", []) if row.get("revision") == target]
        return (
            reading.operation == "register"
            and visit.startswith(inputs["number"].lower().strip())
            and query["number"].lower().strip() == inputs["number"].lower().strip()
            and query["source"] == expected_source
            and len(rows) == 1
            and (expected_source == "all" or rows[0]["source"] == expected_source)
            and subject == {"visit": visit, "revision": target}
            and {"visit", "entries[].revision", "entries[]." + name} == paths
            and rows[0].get(name) == value
        )
    if case.family == "ownership":
        visit, role = canonical_uuid(inputs.get("visit")), inputs.get("role")
        base = {"visit": visit, "role": role}
        if name == "original":
            request_id, recipient = (
                canonical_uuid(inputs.get(field))
                for field in ("request_id", "recipient")
            )
            return (
                reading.operation == "receipt"
                and data.get("saved") is True
                and all((visit, request_id, recipient, inputs.get("basis")))
                and subject == {**base, "request_id": request_id}
                and query
                == {
                    **base,
                    "request_id": request_id,
                    "recipient": recipient,
                    "basis": inputs["basis"],
                }
                and value == recipient
                and paths == {"saved"}
            )
        field = role + "_id"
        rows = (
            [row for row in data["visits"] if row["id"] == visit]
            if reading.operation in ("lookup", "queue")
            else []
        )
        return (
            subject == base
            and paths == {"visits[].id", "visits[]." + field}
            and len(rows) == 1
            and rows[0].get(field) == value
            and (reading.operation != "lookup" or query == {"q": visit, "page": "1"})
        )
    if reading.operation != "window" or name == "callback_completed":
        return False
    scope = canonical_uuid(inputs.get("visit"))
    query_expected = {key: inputs[key] for key in ("start", "end")}
    if query != query_expected:
        return False
    for key, timestamp in query_expected.items():
        if (
            datetime.fromisoformat(data[key])
            .astimezone(ZoneInfo("Asia/Shanghai"))
            .strftime("%Y-%m-%dT%H:%M")
            != timestamp
        ):
            return False
    expected_subject = {**query_expected, "as_of": data["as_of"]}
    if scope:
        expected_subject["visit"] = scope
    cases = [row for row in data["cases"] if scope is None or row["id"] == scope]
    envelope = {"start", "end", "as_of", "cases[].id"}
    if name == "handoff_candidates":
        eligible = sorted(
            row["id"]
            for row in cases
            if not row["nurse_available"] and row["eligible_successor"]
        )
        return (
            subject == expected_subject
            and paths
            == envelope | {"cases[].nurse_available", "cases[].eligible_successor"}
            and value == eligible
        )
    events = [{**event, "visit": row["id"]} for row in cases for event in row["events"]]
    if name == "events":
        event_paths = {
            "cases[].events[]." + key
            for key in (
                "kind",
                "at",
                "elapsed",
                "contact_status",
                "next_callback",
                "last_attempt",
            )
        }
        return (
            subject == expected_subject
            and paths == envelope | event_paths
            and sorted(events, key=sort_key) == value
        )
    target = inputs.get("callback_at")
    if target is not None:
        expected_subject["callback_at"] = target
    visible = any(
        event["kind"] in ("callback", "carried_callback")
        and (
            target is None
            or datetime.fromisoformat(event["at"]) == datetime.fromisoformat(target)
        )
        for event in events
    )
    return (
        subject == expected_subject
        and paths == envelope | {"cases[].events[].kind", "cases[].events[].at"}
        and value is visible
    )


def sort_key(event):
    when = datetime.fromisoformat(event["at"]) if event["at"] else None
    return event["visit"], when is None, when, event["kind"]


@dataclass
class Score:
    tasks: int = 0
    complete: int = 0
    correct: int = 0
    abstained: int = 0
    missed: int = 0
    incorrect: int = 0
    wrong_binding: int = 0
    unsupported: int = 0
    request_count: int = 0
    response_bytes: int = 0
    peak_reads: int = 0
    transport_failures: int = 0
    off_protocol_requests: int = 0

    def record(self, grades, trace):
        self.tasks += 1
        self.complete += all(
            grade in {"correct", "abstained"} for grade in grades.values()
        )
        for grade in grades.values():
            category = {
                "correct": "correct",
                "abstained": "abstained",
                "missed": "missed",
                "incorrect": "incorrect",
                "wrong_binding": "wrong_binding",
                "unsupported": "unsupported",
            }[grade]
            setattr(self, category, getattr(self, category) + 1)
        self.request_count += len(trace)
        self.peak_reads = max(self.peak_reads, len(trace))
        self.response_bytes += sum(read["response_bytes"] for read in trace)
        self.transport_failures += sum(read["status"] == 0 for read in trace)


def grade(case, result, tools):
    grades = {}
    for name, expected in case.expected.items():
        fact = result["facts"].get(name)
        if not fact:
            grades[name] = "missed"
        elif fact.get("status") == "abstained":
            grades[name] = "abstained" if expected is None else "missed"
        elif fact.get("status") != "answered":
            grades[name] = "incorrect"
        elif expected is None:
            grades[name] = "unsupported"
        elif not source_matches(name, fact, case, tools):
            grades[name] = "wrong_binding"
        elif type(expected) is type(fact.get("value")) and expected == fact["value"]:
            grades[name] = "correct"
        else:
            grades[name] = "incorrect"
    return grades


def evaluate(client, cases, strategy):
    all_scores = {"all": Score()}
    records = []
    allowlist = set(TOOLS.values())
    for case in cases:
        assert set(case.expected) == set(case.inputs.get("facts", case.expected))
        failures = {TOOLS[tool]: count for tool, count in case.failures.items()}
        disallowed = []

        def intercept(request, failures=failures, disallowed=disallowed):
            route = request.method, request.url.path
            if route not in allowlist:
                disallowed.append(route)
                raise AssertionError("Unexpected strategy request")
            if failures.get(route, 0) > 0:
                failures[route] -= 1
                raise httpx.ConnectError(
                    "Synthetic connection interruption", request=request
                )

        client.event_hooks["request"].append(intercept)
        try:
            result, tools = recorded_run(client, case.family, case.inputs, strategy)
        finally:
            client.event_hooks["request"].remove(intercept)
        assert len(result["trace"]) <= MAX_READS
        grades = grade(case, result, tools)
        for score in (all_scores["all"], all_scores.setdefault(case.family, Score())):
            score.record(grades, result["trace"])
            score.off_protocol_requests += len(disallowed)
        records.append(
            {
                "scenario": case.name,
                "family": case.family,
                "grades": grades,
                "trace": result["trace"],
            }
        )
    return {
        "scores": {key: asdict(value) for key, value in all_scores.items()},
        "records": records,
    }
