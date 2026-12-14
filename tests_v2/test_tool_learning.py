from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from test_pilot import plan_data

from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError
from continucare_v2.tool_learning import ToolLearning

HISTORY = ("visit", "previous", "history")
REPORTS = ("visit", "previous", "reports")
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
    store.withdraw(doctor, first[1], first[2])
    second = bound_case("synthetic-visit-2")
    assert store.session_account(first[0]) != store.session_account(second[0])
    _observe(learning, second, namespace=namespace)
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
