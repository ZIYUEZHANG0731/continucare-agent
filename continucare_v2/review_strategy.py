"""Propose bounded review procedures offline. Only the reviewer can return a verdict."""

import json
from collections import defaultdict
from collections.abc import Iterable
from itertools import islice, zip_longest

from .handoff_review import Planner
from .preparation_semantics import OPERATIONS
from .semantic_lessons import _VERDICTS, _abstract

# The model composes checks, never prompt text. A diagnosis identifies the primary check.
_CHECKS = {
    "relevance": "Separate silence on the actual request from a pending answer. "
                 "Which requested relation, if any, is uncertain in the reply itself?",
    "task": "Reconstruct the requested action without completed background steps. "
            "Would the reply still be true if only a different action had been performed?",
    "stage": "Locate the exact milestone in question. Compare what was sent, what the recipient "
             "confirms on receipt and what was actually evaluated. Which transition is evidenced?",
    "actor": "Identify the actor for each verb from the speaker's perspective. "
             "Separate the responsible person from the recipient and the owner of the item.",
    "coverage": "Pair each independent request with its own evidence. Distinguish alternatives "
                "from joint obligations and check for any unpaired part.",
    "context": "Trace the scope of negations, conditions and time qualifiers. "
               "Which clauses still apply to the current request?",
    "form": "Keep each medium and version attached to its item. "
            "Check whether any substitution is actually stated.",
}
_SCOPES = {"actions", "outcomes", "actors", "multiple", "context", "forms"}
PROPOSE = """Diagnose an error pattern in synthetic reviews of signed paperwork replies.
Observed is the reviewer verdict, expected the human verdict. Compare failures with controls.
Find a contrast that explains why the review missed the actual request. Prefer the shortest
procedure that addresses that confusion without changing a correct neighboring case.
Item aliases restart per example. Select ONE transferable procedure, never a verdict or example.
Return only JSON {"scope":string,"cause":string,"checks":[string,...]}.
Pick scope from a failure's scopes. Choose the most likely missed distinction as cause.
Choose 1-3 distinct checks including that cause, in useful review order. Use only the codes below.
Avoid any scope and check set in avoid, even reordered. No extra fields, reasoning or free text.
Cause and check codes:
""" + "\n".join(f"{key}: {step}" for key, step in _CHECKS.items())


def validate(strategy: dict) -> None:
    if not isinstance(strategy, dict) or strategy.keys() != {"scope", "cause", "checks"}:
        raise ValueError("invalid review strategy")
    checks = strategy["checks"]
    if not (isinstance(strategy["scope"], str) and strategy["scope"] in _SCOPES
            and isinstance(checks, list) and 1 <= len(checks) <= 3
            and all(isinstance(c, str) and c in _CHECKS for c in checks)
            and len(set(checks)) == len(checks) and strategy["cause"] in checks):
        raise ValueError("invalid review procedure")


def _scopes(view: dict) -> list[str]:
    """Route on observable concepts, independent of the label and the document category."""
    rows = [row for reply in view["replies"] for row in reply]
    query = {word for part in view["question"] for word in part}
    words = query | {word for row in rows for word in row["concepts"] + row["signals"]}
    scopes = []
    if words & OPERATIONS.keys() or words & {"redo", "prepare", "bring", "waive"}:
        scopes.append("actions")
    if view["intent"] == "verification" or words & {"approval", "received", "accepted", "ready", "complete"}:
        scopes.append("outcomes")
    if words & {"staff", "mine", "by", "addressee", "responsible", "for_someone", "recipient"}:
        scopes.append("actors")
    if len(view["requested"]) > 1 or len({OPERATIONS[w] for w in query if w in OPERATIONS}) > 1 or len(rows) > 1:
        scopes.append("multiple")
    if words & {"conditional", "condition", "past", "invalid", "not", "withdrawn", "modifier", "completed_action"}:
        scopes.append("context")
    if words & {"original", "copy", "digital", "physical"}:
        scopes.append("forms")
    return scopes


def _balanced(cases: Iterable[dict]) -> list[dict]:
    """Round-robin by intent so a grouped fit set cannot fill the budget with one task."""
    groups = defaultdict(list)
    for case in cases:
        groups[case["intent"]].append(case)
    rounds = zip_longest(*groups.values())
    return list(islice((case for group in rounds for case in group if case is not None), 6))


def propose(reader: Planner, samples: Iterable[tuple[dict, str, str]], *,
            timeout: float = 5.0, avoid: Iterable[dict] = ()) -> dict | None:
    """Use labeled fit cases only. A suggestion still needs independent evaluation and approval."""
    previous = list(avoid)
    for strategy in previous:
        validate(strategy)
    unique = {}
    for data, observed, expected in samples:
        if observed not in _VERDICTS or expected not in _VERDICTS:
            raise ValueError("invalid review label")
        view = _abstract(data)
        key = json.dumps(view, sort_keys=True)
        if key in unique:
            if expected != unique[key]["expected"]:
                raise ValueError("conflicting review labels")
            if observed == expected:
                continue
        unique[key] = {**view, "scopes": _scopes(view), "observed": observed, "expected": expected}

    failures = _balanced(c for c in unique.values() if c["scopes"] and c["observed"] != c["expected"])
    if not failures:
        return None
    controls = [c for c in unique.values() if c["observed"] == c["expected"]
                and any(c["intent"] == f["intent"] and set(c["scopes"]).intersection(f["scopes"]) for f in failures)]
    controls.sort(key=lambda c: not any(c["question"] == f["question"] for f in failures))
    data = {"failures": failures, "controls": _balanced(controls), "avoid": previous[-8:]}
    candidate: dict = reader.complete_json(PROPOSE, data, timeout=timeout)
    validate(candidate)
    if not any(candidate["scope"] in f["scopes"] for f in failures):
        raise ValueError("no matching review failure")
    if any(candidate["scope"] == p["scope"] and set(candidate["checks"]) == set(p["checks"]) for p in previous):
        return None
    return candidate


def prompt_for(strategy: dict, observations: dict) -> str:
    """Return a bounded suffix for RELATION. No examples, case content or answer rules."""
    validate(strategy)
    if strategy["scope"] not in _scopes(_abstract(observations)):
        return ""
    return "\nBefore deciding, check silently in order:\n" + "\n".join(
        f"{n}. {_CHECKS[check]}" for n, check in enumerate(strategy["checks"], start=1)
    )
