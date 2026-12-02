"""Select short terminal procedures from supervised, redacted HTTP outcomes."""

from dataclasses import asdict, dataclass, field
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

TOOLS = {
    "register": ("GET", "/api/team/plan-register"),
    "receipt": ("GET", "/api/terminal/reassign-receipt"),
    "queue": ("GET", "/api/terminal"),
    "lookup": ("POST", "/api/team/desk-search"),  # Read-only filtered workbench.
    "window": ("GET", "/api/terminal/shift-window"),
}
MAX_READS = 8
MARKER = ("visit", "role", "recipient", "basis", "request_id")


@dataclass
class Observation:
    operation: str
    bindings: dict
    status: int
    response_bytes: int


class ReadTools:
    def __init__(self, client, *, budget=MAX_READS):
        base = urlparse(str(client.base_url))
        if base.scheme != "http" or base.hostname not in {"127.0.0.1", "::1"}:
            raise ValueError(
                "Synthetic experiment requires a local loopback application"
            )
        self.client = client
        self.budget = budget
        self.trace = []

    def read(self, operation, fields, bindings):
        if set(fields) != set(bindings):
            raise ValueError("Trace slots must describe every field without its value")
        if len(self.trace) >= self.budget:
            return None
        method, path = TOOLS[operation]
        options = {"params": fields} if method == "GET" else {"json": fields}
        try:
            response = self.client.request(
                method, path, follow_redirects=False, **options
            )
        except httpx.TransportError:
            self.trace.append(Observation(operation, bindings, 0, 0))
            return None
        self.trace.append(
            Observation(
                operation, bindings, response.status_code, len(response.content)
            )
        )
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None


@dataclass(frozen=True)
class Recipe:
    goal: str
    operations: tuple[str, ...]
    cursor: str = "none"
    offset: int = 0


UI = {
    "revision": Recipe("revision", ("register",), "server"),
    "ownership": Recipe("ownership", ("receipt", "queue")),
    "shift": Recipe("shift", ("window",)),
}
EXPERT = {
    "revision": Recipe("revision", ("register",), "target", 1),
    "ownership": Recipe("ownership", ("receipt", "lookup")),
    "shift": Recipe("shift", ("window",)),
}


def select_exact_revision(payload, revision):
    if not payload or not isinstance(payload.get("entries"), list):
        return None
    matches = [
        row
        for row in payload["entries"]
        if isinstance(row, dict) and row.get("revision") == revision
    ]
    if len(matches) != 1:
        return None
    result = matches[0]
    at, source = result.get("published_at"), result.get("source")
    if not isinstance(at, str) or source not in {"manual", "hospital"}:
        return None
    try:
        if datetime.fromisoformat(at).tzinfo is None:
            return None
    except ValueError:
        return None
    return at, source


def check_registration(recipe, inputs, tools):
    number, target = inputs.get("number"), inputs.get("revision")
    if not isinstance(number, str) or type(target) is not int or target < 1:
        return None
    fields = {"number": number, "source": inputs.get("source", "all")}
    bindings = {"number": "input.number", "source": "input.source/default"}
    if recipe.cursor == "target":
        fields["before"] = str(target + recipe.offset)
        bindings["before"] = f"input.revision{recipe.offset:+}"
    payload = tools.read("register", fields, bindings.copy())
    seen = set()
    while payload:
        visit = payload.get("visit")
        if not isinstance(visit, str) or not visit.startswith(number.strip().lower()):
            return None
        answer = select_exact_revision(payload, target)
        if answer:
            source = fields["source"]
            return answer if source == "all" or source == answer[1] else None
        before = payload.get("next_before")
        if (
            recipe.cursor != "server"
            or type(before) is not int
            or not target < before
            or before in seen
        ):
            return None
        seen.add(before)
        fields = {**fields, "number": visit, "before": str(before)}
        bindings = {
            **bindings,
            "number": "register.visit",
            "before": "register.next_before",
        }
        payload = tools.read("register", fields, bindings)
    return None


def owner_row(payload, visit):
    if not payload or not isinstance(payload.get("visits"), list):
        return None
    matches = [
        row
        for row in payload["visits"]
        if isinstance(row, dict) and row.get("id") == visit
    ]
    return matches[0] if len(matches) == 1 else None


def check_ownership(recipe, inputs, tools):
    if not all(isinstance(inputs.get(key), str) and inputs[key] for key in MARKER):
        return None
    if inputs["role"] not in {"nurse", "doctor"}:
        return None
    values = {}
    for operation in recipe.operations:
        if operation == "receipt":
            receipt = tools.read(
                "receipt",
                {key: inputs[key] for key in MARKER},
                {key: f"input.{key}" for key in MARKER},
            )
            if not receipt or receipt.get("saved") is not True:
                return None
            values["original"] = inputs["recipient"]
        else:
            fields = (
                {"q": inputs["visit"], "page": "1"} if operation == "lookup" else {}
            )
            bindings = (
                {"q": "input.visit", "page": "first_page"}
                if operation == "lookup"
                else {}
            )
            row = owner_row(tools.read(operation, fields, bindings), inputs["visit"])
            if not row or not isinstance(row.get(inputs["role"] + "_id"), str):
                return None
            values["current"] = row[inputs["role"] + "_id"]
    if "original" in values and "current" in values:
        return values["original"], values["current"]
    return None


def check_shift(recipe, inputs, tools):
    if not all(
        isinstance(inputs.get(key), str) and inputs[key] for key in ("start", "end")
    ):
        return None
    payload = tools.read(
        "window",
        {key: inputs[key] for key in ("start", "end")},
        {"start": "input.start", "end": "input.end"},
    )
    if not payload or not isinstance(payload.get("cases"), list):
        return None
    for key in ("start", "end", "as_of"):
        try:
            boundary = datetime.fromisoformat(payload.get(key, ""))
        except (TypeError, ValueError):
            return None
        if boundary.tzinfo is None:
            return None
        if (
            key != "as_of"
            and boundary.astimezone(ZoneInfo("Asia/Shanghai")).strftime(
                "%Y-%m-%dT%H:%M"
            )
            != inputs[key]
        ):
            return None
    cases = payload["cases"]
    if any(
        not isinstance(case, dict)
        or not isinstance(case.get("id"), str)
        or type(case.get("nurse_available")) is not bool
        or type(case.get("eligible_successor")) is not bool
        for case in cases
    ):
        return None
    eligible = [
        case["id"]
        for case in cases
        if not case["nurse_available"] and case["eligible_successor"]
    ]
    if len(set(eligible)) != len(eligible):
        return None
    if "queue" in recipe.operations:
        queue = tools.read("queue", {}, {})
        if not all(owner_row(queue, visit) for visit in eligible):
            return None
    return tuple(sorted(eligible))


PROJECT = {
    "revision": check_registration,
    "ownership": check_ownership,
    "shift": check_shift,
}


def run_recipe(client, recipe, inputs, *, budget=MAX_READS):
    """Return the typed answer (None indicates insufficient evidence) and redacted trace."""
    tools = ReadTools(client, budget=budget)
    answer = PROJECT[recipe.goal](recipe, inputs, tools)
    return answer, [asdict(item) for item in tools.trace]


def hypotheses():
    register = [
        Recipe("revision", ("register",), cursor) for cursor in ("none", "server")
    ]
    register.extend(
        Recipe("revision", ("register",), "target", offset) for offset in (-1, 0, 1, 2)
    )
    ownership = [
        Recipe("ownership", order)
        for read in ("queue", "lookup")
        for order in (("receipt", read), (read, "receipt"))
    ]
    shift = [Recipe("shift", plan) for plan in (("window",), ("window", "queue"))]
    return register + ownership + shift


@dataclass
class Score:
    tasks: int = 0
    exact: int = 0
    expected_answers: int = 0
    correct_answers: int = 0
    expected_abstentions: int = 0
    correct_abstentions: int = 0
    requests: int = 0
    response_bytes: int = 0
    maximum_reads: int = 0
    budget_violations: int = 0
    statuses: dict = field(default_factory=dict)

    def record(self, expected, result, trace):
        self.tasks += 1
        self.exact += expected == result
        if expected is None:
            self.expected_abstentions += 1
            self.correct_abstentions += result is None
        else:
            self.expected_answers += 1
            self.correct_answers += expected == result
        self.requests += len(trace)
        self.maximum_reads = max(self.maximum_reads, len(trace))
        self.budget_violations += len(trace) > MAX_READS
        for observation in trace:
            self.response_bytes += observation["response_bytes"]
            status = str(observation["status"])
            self.statuses[status] = self.statuses.get(status, 0) + 1


def train(ward, tasks):
    ledger = []
    winners = {}
    for recipe in hypotheses():
        score = Score()
        feedback = []
        client = ward.client(ward.terminal_code)
        for task in tasks:
            if task.goal != recipe.goal:
                continue
            result, trace = run_recipe(client, recipe, task.inputs)
            score.record(task.expected, result, trace)
            feedback.append({"exact": result == task.expected, "trace": trace})
        ledger.append(
            {"recipe": asdict(recipe), "score": asdict(score), "feedback": feedback}
        )
        if (
            score.correct_answers != score.expected_answers
            or score.correct_abstentions != score.expected_abstentions
        ):
            continue
        cost = score.requests, score.response_bytes
        if recipe.goal not in winners or cost < winners[recipe.goal][0]:
            winners[recipe.goal] = cost, recipe
    if set(winners) != set(PROJECT):
        raise RuntimeError(
            "At least one task family failed the frozen training requirements"
        )
    return {goal: winner for goal, (_, winner) in winners.items()}, ledger


def restore_skill(record):
    skill = {
        goal: Recipe(goal, tuple(raw["operations"]), raw["cursor"], raw["offset"])
        for goal, raw in record.items()
    }
    if skill.keys() != PROJECT.keys() or not all(
        recipe in hypotheses() for recipe in skill.values()
    ):
        raise ValueError("Skill must contain one permitted recipe per task family")
    return skill
