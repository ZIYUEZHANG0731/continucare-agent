"""A failed check of the latest signed replies has its own review and feedback."""

import pytest
from test_tool_learning import _feedback, _rule
from test_tool_learning import clinic as clinic  # noqa: PLC0414

from continucare_v2.store import WorkflowError
from continucare_v2.tool_learning import (
    EARLIER_RULE,
    OPTIONAL,
    REPORT_FEEDBACK_RULE,
    recovery_tools,
)


def _lookup(learning, case, route=EARLIER_RULE, *, selected=True, found: bool | None = True):
    with learning.store.tx(write=True) as db:
        learning.observe(db, *case, *route, found, namespace="", selected=selected, context="initial")
        return learning.feedback_basis(db, *case, namespace="", context="initial", rule=route)


def test_only_a_patient_selected_hit_can_discover_the_earlier_lookup(clinic):
    _, learning, terminal, patient = clinic
    assert recovery_tools("visit", "replies_gap") == ("earlier",)
    assert "earlier" not in OPTIONAL["visit"]
    case = patient()
    before = learning.review(terminal)
    assert not _lookup(learning, case, selected=False)
    assert not _lookup(learning, case, found=False)
    with pytest.raises(WorkflowError) as unknown:
        _lookup(learning, case, found=None)
    assert unknown.value.status == 400
    for route in (("visit", "previous", "earlier"), ("followup", "replies_gap", "earlier"),
                  ("visit", "replies_gap", "clarify"), ("visit", "replies_gap", "finish")):
        with pytest.raises(WorkflowError) as invalid:
            _lookup(learning, case, route)
        assert invalid.value.status == 400
    assert learning.review(terminal) == before

    ticket = _lookup(learning, case)
    assert ticket and _lookup(learning, case) == ticket
    pending = _rule(learning, terminal, EARLIER_RULE)
    assert pending["discovered"] and (pending["positive"], pending["negative"], pending["pending"]) == (0, 0, 1)
    with pytest.raises(WorkflowError) as changed:
        _feedback(learning, case, ticket, True, context="changed-window")
    assert changed.value.status == 409
    _feedback(learning, case, ticket, True)
    with pytest.raises(WorkflowError) as duplicate:
        _feedback(learning, case, ticket, True)
    assert duplicate.value.status == 409
    assert not _lookup(learning, case)
    assert _rule(learning, terminal, EARLIER_RULE)["positive"] == 1


@pytest.mark.parametrize("stop", ["unhelpful", "miss", "pause"])
def test_terminal_approval_and_pause_are_independent_of_report_recovery(clinic, stop):
    _, learning, terminal, patient = clinic
    cases = [patient() for _ in range(3)]
    for case in cases:
        _feedback(learning, case, _lookup(learning, case, REPORT_FEEDBACK_RULE), True)
    report = _rule(learning, terminal, REPORT_FEEDBACK_RULE)
    learning.decide(terminal, *REPORT_FEEDBACK_RULE, "approve", report["basis"])
    active_report = _rule(learning, terminal, REPORT_FEEDBACK_RULE)

    first, second, third = cases
    for case in (first, second):
        _feedback(learning, case, _lookup(learning, case), True)
    ticket = _lookup(learning, third)
    candidate = _rule(learning, terminal, EARLIER_RULE)
    assert (candidate["state"], candidate["positive"], candidate["pending"]) == ("candidate", 2, 1)
    assert not candidate["can_approve"]
    _feedback(learning, third, ticket, True)
    verified = _rule(learning, terminal, EARLIER_RULE)
    assert verified["can_approve"] and verified["consecutive_positive"] == 3
    assert learning.approved(*EARLIER_RULE[:2]) is None
    with pytest.raises(WorkflowError) as stale:
        learning.decide(terminal, *EARLIER_RULE, "approve", candidate["basis"])
    assert stale.value.status == 409
    with pytest.raises(WorkflowError) as forbidden:
        learning.decide(first[0], *EARLIER_RULE, "approve", verified["basis"])
    assert forbidden.value.status == 403
    learning.decide(terminal, *EARLIER_RULE, "approve", verified["basis"])
    assert learning.approved(*EARLIER_RULE[:2]) == "earlier"

    fourth = patient()
    pending = _lookup(learning, fourth, selected=False)
    assert pending and _rule(learning, terminal, EARLIER_RULE)["pending"] == 1
    if stop == "unhelpful":
        _feedback(learning, fourth, pending, False)
    elif stop == "miss":
        # A prior confirmation cannot mask a subsequent failure for this patient.
        assert not _lookup(learning, first, selected=False, found=False)
    else:
        active = _rule(learning, terminal, EARLIER_RULE)
        learning.decide(terminal, *EARLIER_RULE, "pause", active["basis"])

    paused = _rule(learning, terminal, EARLIER_RULE)
    assert paused["last_decision"] == ("pause" if stop == "pause" else "counterexample")
    assert (paused["state"], paused["positive"], paused["pending"]) == ("paused", 0, 0)
    assert (paused["helpful"], paused["unhelpful"]) == (3, int(stop == "unhelpful"))
    assert learning.approved(*EARLIER_RULE[:2]) is None
    with pytest.raises(WorkflowError) as previous_round:
        _feedback(learning, fourth, pending, True)
    assert previous_round.value.status == 409
    assert _rule(learning, terminal, REPORT_FEEDBACK_RULE) == active_report
