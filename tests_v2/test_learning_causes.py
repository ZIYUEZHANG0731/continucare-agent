"""An inconclusive reading is not evidence against the earlier-reply lookup."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from test_earlier_learning import _lookup
from test_tool_learning import _feedback, _rule
from test_tool_learning import clinic as clinic  # noqa: PLC0414

from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError
from continucare_v2.tool_learning import (
    EARLIER_RULE,
    REPORT_FEEDBACK_RULE,
    ToolLearning,
)


def _miss(learning, case, cause, *, selected=True, route=EARLIER_RULE, found=False):
    with learning.store.tx(write=True) as db:
        learning.observe(db, *case, *route, found, namespace="", selected=selected,
                         cause=cause, context="合成待核对原文")


def _verify(learning, terminal, patient):
    for _ in range(3):
        case = patient()
        _feedback(learning, case, _lookup(learning, case), True)
    verified = _rule(learning, terminal, EARLIER_RULE)
    assert verified["can_approve"] and "causes" not in verified
    return verified


def test_inconclusive_checks_do_not_consume_votes_or_invalidate_review_and_feedback(clinic):
    _, learning, terminal, patient = clinic
    verified = _verify(learning, terminal, patient)
    case = patient()
    _miss(learning, case, "reading")
    learning.decide(terminal, *EARLIER_RULE, "approve", verified["basis"])
    active = _rule(learning, terminal, EARLIER_RULE)
    with ThreadPoolExecutor(max_workers=4) as workers:
        checks = [workers.submit(_miss, learning, case, why, selected=False)
                  for why in ("reading", "uncertain", "uncertain", "unavailable")]
        for check in checks:
            check.result()
    _miss(learning, patient(), "reading", selected=False)
    counts = {"source": 0, "reading": 2, "uncertain": 1, "unavailable": 1}
    assert _rule(learning, terminal, EARLIER_RULE) == {**active, "causes": counts}
    assert learning.approved(*EARLIER_RULE[:2]) == "earlier"

    ticket = _lookup(learning, case, selected=False)
    assert ticket
    _miss(learning, case, "uncertain", selected=False)
    _feedback(learning, case, ticket, False)
    paused = _rule(learning, terminal, EARLIER_RULE)
    assert (paused["state"], paused["unhelpful"], paused["causes"]) == ("paused", 1, counts)
    assert learning.approved(*EARLIER_RULE[:2]) is None


def test_a_repeated_confirmed_source_miss_still_stops_an_active_lookup(clinic):
    _, learning, terminal, patient = clinic
    verified = _verify(learning, terminal, patient)
    case = patient()
    _miss(learning, case, "source")
    learning.decide(terminal, *EARLIER_RULE, "approve", verified["basis"])
    _miss(learning, case, "source", selected=False)
    paused = _rule(learning, terminal, EARLIER_RULE)
    assert (paused["state"], paused["last_decision"], paused["unhelpful"]) == ("paused", "counterexample", 0)
    assert paused["causes"] == {"source": 1, "reading": 0, "uncertain": 0, "unavailable": 0}


def test_migration_keeps_existing_reviews_and_backup_removes_private_counts(clinic, tmp_path):
    store, learning, terminal, patient = clinic
    case = patient()
    assert _lookup(learning, case)
    before = learning.review(terminal)
    with store.tx(write=True) as db:
        db.execute("DROP TABLE followup_earlier_failures")
    learning = ToolLearning(PilotStore(store.path))
    assert learning.review(terminal) == before
    _miss(learning, case, "reading")
    _miss(learning, case, "uncertain")
    restored = ToolLearning(PilotStore(store.path))
    review = _rule(restored, terminal, EARLIER_RULE)
    assert review["causes"] == {"source": 0, "reading": 1, "uncertain": 1, "unavailable": 0}
    assert all(value not in str(review) for value in (*case[:2], "合成待核对原文"))
    with store.tx() as db:
        failures = db.execute("SELECT * FROM followup_earlier_failures").fetchall()
        assert set(failures[0].keys()) == {"policy", "cause", "sample"}
        samples = {row["sample"] for row in failures if len(row["sample"]) == 32}
        assert len(samples) == 2
        assert db.execute("SELECT sample FROM followup_tool_observations").fetchone()[0] not in samples
    backup = tmp_path / "copy.sqlite"
    store.backup(backup)
    with PilotStore(backup).tx() as db:
        assert not db.execute("SELECT * FROM followup_earlier_failures").fetchall()
    assert _rule(learning, terminal, EARLIER_RULE) == review


def test_cause_only_applies_to_authorized_failed_earlier_lookups(clinic):
    store, learning, terminal, patient = clinic
    case = patient()
    before = learning.review(terminal)
    for cause, route, found in (("原话", EARLIER_RULE, False), (None, EARLIER_RULE, False),
                                ("reading", EARLIER_RULE, True), ("source", REPORT_FEEDBACK_RULE, False)):
        with pytest.raises(WorkflowError) as invalid:
            _miss(learning, case, cause, route=route, found=found)
        assert invalid.value.status == 400
    with pytest.raises(WorkflowError) as wrong_role:
        _miss(learning, (terminal, *case[1:]), "reading")
    assert wrong_role.value.status == 403
    _miss(learning, case, "unavailable", selected=False)
    with store.tx() as db:
        assert not db.execute("SELECT * FROM followup_earlier_failures").fetchall()
    _miss(learning, case, "reading")
    assert learning.review(terminal) == before
    assert _lookup(learning, case)
    assert _rule(learning, terminal, EARLIER_RULE)["causes"]["reading"] == 1
