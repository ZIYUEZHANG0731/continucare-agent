import sqlite3
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from test_pilot import plan_data

from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError
from continucare_v2.tool_learning import ToolLearning

HISTORY = ("visit", "previous", "history")
REPORTS = ("visit", "previous", "reports")
REPLIES = ("visit", "previous", "replies")
OUTAGE = ("continuity", "history_unavailable", "history")


@pytest.fixture
def clinic(tmp_path):
    store = PilotStore(tmp_path / "clinic.sqlite")
    _, terminal_code = store.issue_staff("合成终端维护人", "terminal")
    _, coordinator_code = store.coordinator("合成随访协调员")
    coordinator = store.login(coordinator_code)

    def paper_case():
        plan = store.publish(coordinator, plan_data(), uuid4().hex)
        access, visit = plan["access_code"], plan["id"]
        assert access and visit
        return store.login(access), visit, 1

    return store, ToolLearning(store), store.login(terminal_code), paper_case


def _rule(learning, terminal, route):
    return next(rule for rule in learning.review(terminal)["rules"]
                if (rule["goal"], rule["failed"], rule["recovery"]) == route)


def _observe(learning, case, route=HISTORY, *, found=True, namespace=""):
    with learning.store.tx(write=True) as db:
        learning.observe(db, *case, *route, found, namespace=namespace)


def test_distinct_cases_form_candidate_then_independently_validate(clinic):
    store, learning, terminal, paper_case = clinic
    first, second, validation = (paper_case() for _ in range(3))
    for _ in range(8):
        _observe(learning, first)
    after_first = _rule(learning, terminal, HISTORY)
    assert (after_first["state"], after_first["positive"]) == ("observing", 1)
    assert not {"pending", "helpful", "unhelpful"}.intersection(after_first)
    _observe(learning, second)
    candidate = _rule(learning, terminal, HISTORY)
    assert (candidate["state"], candidate["positive"], candidate["can_approve"]) == ("candidate", 2, False)
    with pytest.raises(WorkflowError) as premature:
        learning.decide(terminal, *HISTORY, "approve", candidate["basis"])
    assert premature.value.status == 409
    _observe(learning, validation)
    learning = ToolLearning(PilotStore(store.path))
    verified = _rule(learning, terminal, HISTORY)
    assert (verified["state"], verified["positive"], verified["shadow_verified"]) == ("verified", 3, True)
    assert learning.approved(*HISTORY[:2]) is None
    with pytest.raises(WorkflowError) as patient:
        learning.decide(first[0], *HISTORY, "approve", verified["basis"])
    assert patient.value.status == 403
    approval = learning.decide(terminal, *HISTORY, "approve", verified["basis"])
    assert learning.approved(*HISTORY[:2]) == "history"
    assert _rule(learning, terminal, HISTORY)["version"] == approval["version"]
    with pytest.raises(WorkflowError) as replay:
        learning.decide(terminal, *HISTORY, "approve", verified["basis"])
    assert replay.value.status == 409

    with store.tx() as db:
        rows = db.execute("SELECT * FROM followup_tool_observations").fetchall()
        assert set(rows[0].keys()) == {"sequence", "policy", "goal", "failed", "recovery", "sample", "round", "found"}
        assert len({row["sample"] for row in rows if len(row["sample"]) == 32}) == 3
        assert db.execute("SELECT visit_id FROM access_events WHERE action='tool_learning_approve'").fetchone()[0] is None
    review = str(learning.review(terminal))
    assert all(token not in review and visit not in review for token, visit, _ in (first, second, validation))


def test_recent_failures_and_round_success_ratio_restrict_approval(clinic):
    _, learning, terminal, paper_case = clinic
    for _ in range(4):
        _observe(learning, paper_case(), OUTAGE, found=False)
    for _ in range(3):
        _observe(learning, paper_case(), OUTAGE)
    candidate = _rule(learning, terminal, OUTAGE)
    assert (candidate["positive"], candidate["negative"], candidate["consecutive_positive"]) == (3, 4, 3)
    assert not candidate["can_approve"]
    _observe(learning, paper_case(), OUTAGE, found=False)
    reset_streak = _rule(learning, terminal, OUTAGE)
    assert reset_streak["consecutive_positive"] == 0
    for _ in range(7):
        _observe(learning, paper_case(), OUTAGE)
    verified = _rule(learning, terminal, OUTAGE)
    assert (verified["positive"], verified["negative"], verified["consecutive_positive"]) == (10, 5, 7)
    assert verified["shadow_verified"] and verified["can_approve"]
    assert _rule(learning, terminal, HISTORY)["negative"] == 0


def test_concurrent_competing_approvals_and_counterexample_are_isolated(clinic):
    _, learning, terminal, paper_case = clinic
    cases = [paper_case() for _ in range(3)]
    for case in cases:
        for route in (HISTORY, REPORTS):
            _observe(learning, case, route)
    bases = [(route, _rule(learning, terminal, route)["basis"]) for route in (HISTORY, REPORTS)]

    def approve(proposal):
        route, basis = proposal
        try:
            learning.decide(terminal, *route, "approve", basis)
        except WorkflowError as changed:
            return changed.status
        return 200

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(approve, bases)) == [200, 409]
    active = learning.approved("visit", "previous")
    winner, other = (HISTORY, REPORTS) if active == "history" else (REPORTS, HISTORY)
    _observe(learning, paper_case(), other, found=False)
    assert learning.approved("visit", "previous") == winner[2]
    active_before = _rule(learning, terminal, winner)
    _observe(learning, cases[0], winner, found=False)
    paused = _rule(learning, terminal, winner)
    assert paused["state"] == "paused" and paused["last_decision"] == "counterexample"
    assert paused["version"] > active_before["version"]
    assert learning.approved("visit", "previous") is None
    for case in cases:
        _observe(learning, case, winner)
    assert _rule(learning, terminal, winner)["positive"] == 0
    assert _rule(learning, terminal, other)["negative"] == 1


def test_verified_hospital_subject_deduplicates_across_episodes(clinic):
    store, learning, terminal, paper_case = clinic
    doctor_id, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    subject = "SYNTHETIC-PERSON-A"
    namespace = "synthetic-hospital"
    for member in (doctor_id, nurse_id):
        store.set_hospital_scope(member, namespace, subject, "合成患者标记")

    def bound_case(reference):
        fields = plan_data()
        authority = {"namespace": namespace, "subject": subject, "reference": reference, "fingerprint": reference,
                     "slot": {"day": fields["appointment"], "time": "09:00", "place": "合成门诊"}}
        visit = store.publish(doctor, fields, uuid4().hex, authority, nurse=nurse_id)["id"]
        assert visit
        access = store.release_invitation(nurse, visit, 1, uuid4().hex)
        assert access
        return store.login(access), visit, 1

    first = bound_case("synthetic-visit-1")
    _observe(learning, first, namespace=namespace)
    first_basis = _credit(learning, first, namespace=namespace)
    assert first_basis
    store.withdraw(doctor, first[1], first[2])
    second = bound_case("synthetic-visit-2")
    assert store.session_account(first[0]) != store.session_account(second[0])
    _observe(learning, second, namespace=namespace)
    assert not _credit(learning, second, namespace=namespace)
    with pytest.raises(WorkflowError) as wrong_visit:
        _feedback(learning, second, first_basis, False, namespace=namespace)
    assert wrong_visit.value.status == 409
    assert _rule(learning, terminal, HISTORY)["positive"] == 1
    with pytest.raises(WorkflowError) as other_hospital:
        _observe(learning, second, namespace="another-synthetic-hospital")
    assert other_hospital.value.status == 403
    with pytest.raises(WorkflowError) as wrong_subject:
        _observe(learning, (first[0], second[1], 1), namespace=namespace)
    assert wrong_subject.value.status == 404
    with pytest.raises(WorkflowError) as old_revision:
        _observe(learning, (*second[:2], 2), namespace=namespace)
    assert old_revision.value.status == 409
    store.set_hospital_scope(nurse_id, namespace, subject, "")
    with pytest.raises(WorkflowError) as revoked:
        _observe(learning, second, REPORTS, namespace=namespace)
    assert revoked.value.status == 403
    with pytest.raises(WorkflowError) as revoked_feedback:
        _feedback(learning, second, first_basis, False, namespace=namespace)
    assert revoked_feedback.value.status == 403
    replies = _rule(learning, terminal, REPLIES)
    assert (replies["pending"], replies["positive"], replies["negative"]) == (1, 0, 0)
    assert _rule(learning, terminal, REPORTS)["positive"] == 0
    _observe(learning, paper_case())
    assert _rule(learning, terminal, HISTORY)["positive"] == 2


def test_backup_invalidates_approval_evidence_and_old_review(clinic, tmp_path):
    store, learning, terminal, paper_case = clinic
    for _ in range(3):
        case = paper_case()
        _observe(learning, case)
        _observe(learning, case, OUTAGE)
    basis = _rule(learning, terminal, HISTORY)["basis"]
    pending = _rule(learning, terminal, OUTAGE)
    learning.decide(terminal, *HISTORY, "approve", basis)
    path = tmp_path / "restored.sqlite"
    store.backup(path)
    copy = PilotStore(path)
    restored = ToolLearning(copy)
    _, fresh_code = copy.issue_staff("合成恢复值班人", "terminal")
    fresh_terminal = copy.login(fresh_code)
    assert learning.approved("visit", "previous") == "history"
    assert restored.approved("visit", "previous") is None
    assert _rule(restored, fresh_terminal, HISTORY)["positive"] == 0
    with copy.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_tool_observations").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM followup_tool_learning_events").fetchone()[0] == 1

    _, staff_code = copy.coordinator("合成恢复协调员")
    staff = copy.login(staff_code)
    for _ in range(3):
        case = copy.publish(staff, plan_data(), uuid4().hex)
        access, visit = case["access_code"], case["id"]
        assert access and visit
        _observe(restored, (copy.login(access), visit, 1), OUTAGE)
    fresh = _rule(restored, fresh_terminal, OUTAGE)
    assert fresh["can_approve"] and fresh["positive"] == pending["positive"]
    with pytest.raises(WorkflowError) as stale:
        restored.decide(fresh_terminal, *OUTAGE, "approve", pending["basis"])
    assert stale.value.status == 409
    restored.decide(fresh_terminal, *OUTAGE, "approve", fresh["basis"])
    assert restored.approved(*OUTAGE[:2]) == "history"


def _credit(learning, case, *, found=True, namespace="", context="initial", selected=True):
    with learning.store.tx(write=True) as db:
        learning.observe(db, *case, *REPLIES, found, namespace=namespace, selected=selected, context=context)
        return learning.feedback_basis(db, *case, namespace=namespace, context=context)


def _feedback(learning, case, basis, helpful, *, namespace="", context="initial"):
    with learning.store.tx(write=True) as db:
        return learning.feedback(db, *case, namespace=namespace, context=context, basis=basis, helpful=helpful)


def _confirm(learning, case):
    assert _feedback(learning, case, _credit(learning, case), True) == {"helpful": True}


def test_reply_recovery_needs_three_distinct_patient_confirmations_before_review(clinic):
    _, learning, terminal, patient = clinic
    cases = [patient() for _ in range(3)]
    tickets = [_credit(learning, case) for case in cases]
    pending = _rule(learning, terminal, REPLIES)
    assert (pending["positive"], pending["negative"], pending["consecutive_positive"]) == (0, 0, 0)
    assert pending["pending"] == 3 and not pending["can_approve"] and not pending["shadow_verified"]
    with pytest.raises(WorkflowError) as premature:
        learning.decide(terminal, *REPLIES, "approve", pending["basis"])
    assert premature.value.status == 409
    result = pending
    for count, index in enumerate((2, 0, 1), start=1):
        _feedback(learning, cases[index], tickets[index], True)
        result = _rule(learning, terminal, REPLIES)
        assert (result["positive"], result["pending"], result["consecutive_positive"]) == (count, 3 - count, count)
        assert result["helpful"] == count and result["can_approve"] == (count == 3)
    assert result["state"] == "verified"
    assert _credit(learning, patient())
    updated = _rule(learning, terminal, REPLIES)
    assert updated["pending"] == 1 and updated["can_approve"] and updated["basis"] != result["basis"]
    with pytest.raises(WorkflowError) as changed:
        learning.decide(terminal, *REPLIES, "approve", result["basis"])
    assert changed.value.status == 409


def test_late_confirmations_of_older_lookups_cannot_restart_a_broken_streak(clinic):
    _, learning, terminal, patient = clinic
    cases = [patient() for _ in range(4)]
    tickets = [_credit(learning, case) for case in cases]
    _feedback(learning, cases[0], tickets[0], False)
    rejected = _rule(learning, terminal, REPLIES)
    assert (rejected["negative"], rejected["pending"], rejected["consecutive_positive"]) == (1, 3, 0)
    with ThreadPoolExecutor(max_workers=3) as workers:
        votes = [workers.submit(_feedback, learning, cases[i], tickets[i], True) for i in (3, 1, 2)]
        assert all(vote.result() == {"helpful": True} for vote in votes)
    late = _rule(learning, terminal, REPLIES)
    assert (late["positive"], late["negative"], late["pending"], late["consecutive_positive"]) == (3, 1, 0, 0)
    assert not late["can_approve"]
    for _ in range(3):
        _confirm(learning, patient())
    renewed = _rule(learning, terminal, REPLIES)
    assert renewed["can_approve"] and renewed["consecutive_positive"] == 3


def test_feedback_binds_one_supported_observation_and_resets_streak_when_received(clinic):
    store, learning, terminal, patient = clinic
    first, second, unrelated = patient(), patient(), patient()
    basis = _credit(learning, first)
    assert basis and basis == _credit(learning, first)
    assert not _credit(learning, first, context="other-question")
    second_basis = _credit(learning, second)
    for _ in range(3):
        _confirm(learning, patient())
    prior = _rule(learning, terminal, REPLIES)
    assert prior["positive"] == 3 and prior["pending"] == 2 and prior["can_approve"]
    for case, ticket, context in ((first, "", "initial"), (first, basis, "new-version"), (unrelated, basis, "initial"),
                                  (second, basis, "initial"), (first, "无效", "initial")):
        with pytest.raises(WorkflowError) as stale:
            _feedback(learning, case, ticket, False, context=context)
        assert stale.value.status == 409
    with pytest.raises(WorkflowError) as wrong_type:
        _feedback(learning, first, basis, "true")
    assert wrong_type.value.status == 400
    with pytest.raises(WorkflowError) as wrong_role:
        _feedback(learning, (terminal, *first[1:]), basis, True)
    assert wrong_role.value.status == 403
    assert _rule(learning, terminal, REPLIES) == prior
    assert _feedback(learning, second, second_basis, True) == {"helpful": True}
    assert not _credit(learning, second)
    confirmed = _rule(learning, terminal, REPLIES)
    assert (confirmed["positive"], confirmed["helpful"], confirmed["unhelpful"], confirmed["pending"]) == (4, 4, 0, 1)
    assert confirmed["basis"] != prior["basis"]
    assert _feedback(learning, first, basis, False) == {"helpful": False}
    answered = _rule(ToolLearning(PilotStore(store.path)), terminal, REPLIES)
    assert (answered["positive"], answered["negative"], answered["consecutive_positive"]) == (4, 1, 0)
    assert not answered["can_approve"] and answered["unhelpful"] == 1 and answered["pending"] == 0
    with pytest.raises(WorkflowError) as rejected:
        learning.decide(terminal, *REPLIES, "approve", confirmed["basis"])
    assert rejected.value.status == 409
    assert not _credit(learning, first)
    assert not _credit(learning, unrelated, found=False)
    assert not _credit(learning, unrelated)
    assert _rule(learning, terminal, REPLIES)["negative"] == 2
    assert all(value not in str(answered) for value in (*first[:2], basis, second_basis, "initial"))


def test_concurrent_negative_feedback_pauses_only_current_round_and_backup_drops_ballots(clinic, tmp_path):
    store, learning, terminal, patient = clinic
    cases = [patient() for _ in range(5)]
    for case in cases[:3]:
        _confirm(learning, case)
    learning.decide(terminal, *REPLIES, "approve", _rule(learning, terminal, REPLIES)["basis"])
    fourth, fifth = cases[3:]
    fourth_ticket = _credit(learning, fourth, selected=False)
    fifth_ticket = _credit(learning, fifth, selected=False)
    active = _rule(learning, terminal, REPLIES)
    assert (active["state"], active["positive"], active["pending"]) == ("active", 3, 2)

    def vote(_):
        try:
            _feedback(learning, fourth, fourth_ticket, False)
            return 200
        except WorkflowError as error:
            return error.status

    with ThreadPoolExecutor(max_workers=6) as workers:
        assert sorted(workers.map(vote, range(6))) == [200, 409, 409, 409, 409, 409]
    paused = _rule(learning, terminal, REPLIES)
    assert (paused["state"], paused["last_decision"], paused["positive"]) == ("paused", "counterexample", 0)
    assert (paused["helpful"], paused["unhelpful"], paused["pending"]) == (3, 1, 0)
    for case in cases:
        assert not _credit(learning, case)
    for _ in range(3):
        _confirm(learning, patient())
    renewed = _rule(learning, terminal, REPLIES)
    assert (renewed["positive"], renewed["helpful"], renewed["unhelpful"]) == (3, 6, 1)
    learning.decide(terminal, *REPLIES, "approve", renewed["basis"])
    with pytest.raises(WorkflowError) as old:
        _feedback(learning, fifth, fifth_ticket, False)
    assert old.value.status == 409 and learning.approved(*REPLIES[:2]) == "replies"
    with store.tx(write=True) as db, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("UPDATE followup_tool_feedback SET helpful=1 WHERE helpful=0")
    backup = tmp_path / "copy.sqlite"
    store.backup(backup)
    copy = PilotStore(backup)
    assert ToolLearning(copy).approved(*REPLIES[:2]) is None
    with copy.tx() as db:
        assert not db.execute("SELECT * FROM followup_tool_feedback").fetchall()
    assert _rule(learning, terminal, REPLIES)["unhelpful"] == 1


def test_new_visit_policy_ignores_unverified_legacy_evidence_and_preserves_other_approvals(clinic):
    store, learning, terminal, _ = clinic
    with store.tx(write=True) as db:
        actor = store._actor(db, terminal, "terminal")
        for rule in (REPLIES, OUTAGE):
            db.execute("""INSERT INTO followup_tool_learning_events(policy,goal,failed,recovery,operation,actor_id,at)
                          VALUES(1,?,?,?,'approve',?,'2026-01-01')""", (*rule, actor["id"]))
            db.execute("""INSERT INTO followup_tool_observations(policy,goal,failed,recovery,sample,round,found)
                          VALUES(1,?,?,?,randomblob(32),0,1)""", rule)
        db.execute("DROP TABLE followup_tool_feedback")
    learning = ToolLearning(PilotStore(store.path))
    assert learning.approved(*REPLIES[:2]) is None
    assert not any(rule["recovery"] == "replies" for rule in learning.review(terminal)["rules"])
    assert learning.approved(*OUTAGE[:2]) == "history"
    assert _rule(learning, terminal, OUTAGE)["positive"] == 1
    with store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_tool_learning_events").fetchone()[0] == 2


def test_approval_race_cannot_override_negative_feedback(clinic):
    _, learning, terminal, patient = clinic
    for _ in range(3):
        _confirm(learning, patient())
    case = patient()
    ticket = _credit(learning, case)
    prior = _rule(learning, terminal, REPLIES)
    assert prior["can_approve"] and prior["pending"] == 1
    with ThreadPoolExecutor(max_workers=2) as workers:
        approval = workers.submit(learning.decide, terminal, *REPLIES, "approve", prior["basis"])
        negative = workers.submit(_feedback, learning, case, ticket, False)
        assert negative.result() == {"helpful": False}
        try:
            approval.result()
        except WorkflowError as stale:
            assert stale.status == 409
    assert learning.approved(*REPLIES[:2]) is None
    reviewed = _rule(learning, terminal, REPLIES)
    assert not reviewed["can_approve"] and reviewed["unhelpful"] == 1


def test_unhelpful_feedback_cannot_pause_different_approved_route(clinic):
    _, learning, terminal, patient = clinic
    case = patient()
    ballot = _credit(learning, case)
    for _ in range(3):
        _observe(learning, patient(), REPORTS)
    learning.decide(terminal, *REPORTS, "approve", _rule(learning, terminal, REPORTS)["basis"])
    _feedback(learning, case, ballot, False)
    assert learning.approved(*REPORTS[:2]) == "reports"
    assert _rule(learning, terminal, REPLIES)["negative"] == 1
