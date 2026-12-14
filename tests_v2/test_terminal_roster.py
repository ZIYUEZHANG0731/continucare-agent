from datetime import timedelta
from uuid import uuid4

import pytest

from continucare_v2.discharge import VisitAuthority
from continucare_v2.pilot_desk_search import DeskSearch
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError


@pytest.fixture
def mixed_roster(tmp_path):
    store = PilotStore(tmp_path / "terminal-roster.sqlite")
    _, terminal_code = store.issue_staff("合成终端", "terminal")
    doctor, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse, _ = store.issue_staff("合成护士", "nurse")
    relief, _ = store.issue_staff("合成接班护士", "nurse")
    terminal = store.login(terminal_code)
    physician = store.login(doctor_code)
    appointment = (local_day() + timedelta(days=2)).isoformat()
    authority: VisitAuthority = {
        "namespace": "synthetic-hospital", "subject": "TEST-A", "fingerprint": "synthetic",
        "slot": {"day": appointment, "time": "09:40", "place": "合成门诊"}, "reference": "TEST-1",
    }
    for account in (doctor, nurse):
        store.set_hospital_scope(account, authority["namespace"], authority["subject"], "合成院内病例", token=terminal)
    store.set_hospital_scope(relief, "other-hospital", authority["subject"], "合成同号病例", token=terminal)
    plan = {
        "appointment": appointment, "kind": "check-appointment", "label": "合成纸面病例",
        "instruction": "合成随访准备", "provenance": "合成签署", "contact": "010-55550127",
    }
    paper = store.publish(physician, plan, uuid4().hex, nurse=nurse)["id"]
    hospital = store.publish(physician, plan, uuid4().hex, authority, nurse=nurse)["id"]
    return store, terminal, (doctor, nurse, relief), (paper, hospital), authority


def test_compact_roster_shares_only_paper_eligibility(mixed_roster):
    store, terminal, (doctor, nurse, relief), (paper, hospital), authority = mixed_roster
    retired, _ = store.issue_staff("合成已停用医生", "doctor")
    store.coordinator("合成协调员")
    store.set_hospital_scope(retired, authority["namespace"], authority["subject"], "合成院内病例", token=terminal)
    store.terminal_revoke(terminal, retired)
    active = sorted([doctor, nurse, relief])
    eligible = {paper: active, hospital: sorted([doctor, nurse])}

    default = store.terminal_status(terminal)
    assert "shared_owner_ids" not in default
    assert {row["id"]: row["eligible_owner_ids"] for row in default["visits"]} == eligible
    compact = store.terminal_status(terminal, compact_roster=True)
    assert compact["shared_owner_ids"] == active
    assert {row["id"]: row["eligible_owner_ids"] for row in compact["visits"]} == {**eligible, paper: None}
    matches = store.terminal_status(terminal, search=DeskSearch.parse(paper), compact_roster=True)
    assert matches["shared_owner_ids"] == active
    assert [row["id"] for row in matches["visits"]] == [paper]
    assert matches["visits"][0]["eligible_owner_ids"] is None

    for account in (doctor, nurse):
        store.set_hospital_scope(account, authority["namespace"], authority["subject"], "", token=terminal)
    matches = store.terminal_status(terminal, search=DeskSearch.parse(hospital), compact_roster=True)
    row, = matches["visits"]
    assert row["id"] == hospital and row["eligible_owner_ids"] == []
    assert row["owner_unavailable"]
    with pytest.raises(WorkflowError) as denied:
        store.terminal_reassign(terminal, hospital, "nurse", relief, row["nurse_basis"], uuid4().hex)
    assert denied.value.status == 404


def test_revocation_rechecks_hospital_scope_when_paper_replacement_stays_available(mixed_roster):
    store, terminal, (_, nurse, relief), _, authority = mixed_roster

    def grant(label):
        store.set_hospital_scope(relief, authority["namespace"], authority["subject"], label, token=terminal)

    impact = store.terminal_revocation_impact(terminal, nurse)
    assert (impact["assigned"], impact["uncovered"]) == (2, 1)
    grant("合成授权接班")
    covered = store.terminal_revocation_impact(terminal, nurse)
    assert (covered["assigned"], covered["uncovered"]) == (2, 0)
    grant("")
    with pytest.raises(WorkflowError) as stale:
        store.terminal_revoke(terminal, nurse, basis=covered["basis"])
    assert stale.value.status == 409
    assert store.terminal_revocation_impact(terminal, nurse) == impact
    store.terminal_revoke(terminal, nurse, basis=impact["basis"])
    assert nurse not in store.terminal_status(terminal, compact_roster=True)["shared_owner_ids"]
