import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared clock
from test_followup_team import staffing
from test_followup_team import team as team  # noqa: PLC0414 — shared hospital clients
from test_patient_discharge import ORIGIN, send
from test_patient_entry import team_case

from continucare_v2.pilot_handoff_register import read_handoff_register
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError

ROUTE = "/api/team/handoff-register"


def handover(store, terminal, visit, role, recipient):
    with store.tx() as db:
        current = db.execute("SELECT * FROM followup_staffing_current WHERE id=?", (visit,)).fetchone()
    request = uuid4().hex
    store.terminal_reassign(terminal, visit, role, recipient, current[role + "_basis"], request)
    return request


def test_signed_handoff_through_terminal_api_and_frozen_identities(team, tmp_path, monkeypatch):
    patient, nurse, doctor, desk, _, visit, provision, _ = team
    old = staffing(desk, visit)["nurse_id"]
    new, account = provision("nurse", "演练护士")
    before = staffing(desk, visit)["nurse_basis"]
    payload = {"visit": visit, "nurse": new, "request_id": uuid4().hex, "basis": before}
    at = "2026-12-02T23:00:00.000+00:00"
    monkeypatch.setattr("continucare_v2.pilot_store.utc_now", lambda: at)
    with account, TestClient(desk.app, base_url=ORIGIN) as guest:
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(lambda _: send(desk, "/api/terminal/reassign", payload).status_code, range(2)))
        assert statuses == [200, 200]
        assert send(desk, "/api/terminal/reassign", {**payload, "nurse": old}).status_code == 409
        noop = {**payload, "request_id": uuid4().hex, "basis": staffing(desk, visit)["nurse_basis"]}
        assert send(desk, "/api/terminal/reassign", noop).is_success
        store = PilotStore(tmp_path / "team.sqlite")
        with store.tx(write=True) as db:
            db.execute("UPDATE accounts SET label='另一个称呼' WHERE id IN (?,?)", (old, new))
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                db.execute("DELETE FROM followup_handoff_signatures")
        for client in (patient, nurse, doctor, account):
            assert client.get(ROUTE, params={"visit": visit}).status_code == 403
        assert guest.get(ROUTE, params={"visit": visit}).status_code == 401
        query = {"start": "2026-12-03T07:00", "end": "2026-12-03T08:00"}
        for params in ({"visit": visit[:12]}, query, {**query, "visit": visit}):
            response = desk.get(ROUTE, params=params)
            assert response.is_success and "no-store" in response.headers["cache-control"]
            result = response.json()
            assert result["timezone"] == "Asia/Shanghai" and result["unknown_time_count"] == 0
            assert len(result["entries"]) == 1 and result["next_before"] is None
            entry = result["entries"][0]
            assert entry["request_id"] == payload["request_id"] and entry["visit_id"] == visit
            assert (entry["role"], entry["previous_owner"], entry["new_owner"]) == ("nurse", old, new)
            assert entry["previous_owner_label"] == entry["new_owner_label"] == "演练护士"
            assert entry["actor_label"] == "合成院内管理员" and entry["actor_id"] != new
            assert entry["assigned_at"] == at and entry["time_source"] == "transfer" and entry["plan_revision"] == 1
        assert send(doctor, f"/api/visits/{visit}/cancel", {"revision": "1"}).is_success
        stopped = desk.get(ROUTE, params={"visit": visit}).json()
        assert stopped["withdrawn"] and not stopped["backup_stopped"]
        assert stopped["entries"][0]["withdrawn"] and stopped["entries"][0]["request_id"] == payload["request_id"]
        earlier = {"start": "2026-12-03T06:59", "end": query["start"]}
        assert desk.get(ROUTE, params=earlier).json()["entries"] == []
        for invalid in ({}, {"visit": "abc"}, {"start": query["start"]}, {"visit": visit, "end": query["end"]},
                        {**query, "end": query["start"]}, {**query, "end": "2026-12-32T07:00"},
                        {"visit": visit, "before": "-2"}, {"visit": visit, "before": str(2**63)}):
            assert desk.get(ROUTE, params=invalid).status_code == 400


def test_older_pages_are_stable_while_more_changes_arrive(tmp_path):
    store = PilotStore(tmp_path / "team.sqlite")
    _, key = store.issue_staff("合成终端", "terminal")
    desk = store.login(key)
    visit, *_, doctor = team_case(store, local_day())
    substitute, _ = store.issue_staff("接班医生", "doctor")
    requests = [handover(store, desk, visit, "doctor", (substitute, doctor)[i % 2]) for i in range(21)]
    first = read_handoff_register(store, desk, "", visit=visit)
    assert first["next_before"] and len(first["entries"]) == 10
    fresh = handover(store, desk, visit, "doctor", doctor)
    restarted = PilotStore(store.path)
    found = [item["request_id"] for item in first["entries"]]
    cursor = first["next_before"]
    while cursor:
        page = read_handoff_register(restarted, desk, "", visit=visit, before=cursor)
        found.extend(item["request_id"] for item in page["entries"])
        cursor = page["next_before"]
    assert found == requests[::-1]
    assert read_handoff_register(restarted, desk, "", visit=visit)["entries"][0]["request_id"] == fresh


def test_legacy_callback_provenance_missing_times_and_stopped_backup(cadence, tmp_path):
    fields, move, scheduler = cadence
    store = scheduler.store
    date = move(0, 8).date()
    visit, *_ = team_case(store, date, scheduler, fields)
    _, key = store.issue_staff("合成终端", "terminal")
    desk = store.login(key)
    new_nurse, _ = store.issue_staff("接班护士", "nurse")
    new_doctor, _ = store.issue_staff("接班医生", "doctor")
    old_request = handover(store, desk, visit, "doctor", new_doctor)
    at = move(0, 17)
    cb_request = handover(store, desk, visit, "nurse", new_nurse)
    with store.tx(write=True) as db:
        db.execute("DROP TABLE followup_handoff_signatures")
    legacy = PilotStore(store.path)
    history = read_handoff_register(legacy, desk, "", visit=visit)
    callback, unknown = history["entries"]
    assert callback["request_id"] == cb_request and callback["time_source"] == "callback_handoff"
    assert callback["assigned_at"] == at.astimezone(UTC).isoformat(timespec="milliseconds")
    assert callback["actor_label"] is None and callback["new_owner_label"] is None
    assert unknown["request_id"] == old_request and unknown["time_source"] == "unknown"
    assert unknown["assigned_at"] is None and unknown["previous_owner_label"] is None
    assert history["unknown_time_count"] == 1
    query = {"start": at.strftime("%Y-%m-%dT%H:%M"), "end": (at + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M")}
    window = read_handoff_register(legacy, desk, "", **query)
    assert window["entries"] == [callback] and window["unknown_time_count"] == 1
    backup = tmp_path / "backup.sqlite"
    legacy.backup(backup)
    restored = PilotStore(backup)
    with pytest.raises(WorkflowError) as stale:
        read_handoff_register(restored, desk, "", **query)
    assert stale.value.status == 401
    _, recovery_key = restored.issue_staff("合成恢复终端", "terminal")
    result = read_handoff_register(restored, restored.login(recovery_key), "", visit=visit)
    assert result["withdrawn"] and result["backup_stopped"] and result["unknown_time_count"] == 1
    assert all(row["withdrawn"] and row["backup_stopped"] for row in result["entries"])
    assert [row["request_id"] for row in result["entries"]] == [cb_request, old_request]


def test_namespace_subject_and_unknown_count_scoped_for_case_and_window(team, tmp_path):
    _, _, _, terminal, _, visit, provision, source = team
    new_doctor, account = provision("doctor", "接班医生")
    with account:
        basis = staffing(terminal, visit)["doctor_basis"]
        assert send(terminal, "/api/terminal/reassign-doctor", {
            "visit": visit, "doctor": new_doctor, "request_id": uuid4().hex, "basis": basis,
        }).is_success
    store = PilotStore(tmp_path / "team.sqlite")
    _, key = store.issue_staff("合成核验终端", "terminal")
    desk = store.login(key)
    with store.tx(write=True) as db:
        db.execute("DROP TABLE followup_handoff_signatures")
        namespace = db.execute("SELECT namespace FROM hospital_plan_sources WHERE visit_id=?", (visit,)).fetchone()[0]
    store = PilotStore(store.path)
    query = {"start": source["day"] + "T08:00", "end": source["day"] + "T09:00"}
    assert read_handoff_register(store, desk, namespace, **query)["unknown_time_count"] == 1
    for outside in ("", "another-hospital"):
        with pytest.raises(WorkflowError) as missing:
            read_handoff_register(store, desk, outside, visit=visit)
        assert missing.value.status == 404
        assert read_handoff_register(store, desk, outside, **query)["unknown_time_count"] == 0
    # Replay a source-rebound case: both revisions belong to this hospital but their subjects differ.
    with store.tx(write=True) as db:
        db.execute("""INSERT INTO plans SELECT visit_id,2,instruction,provenance,kind,appointment,published_at
                      FROM plans WHERE visit_id=?""", (visit,))
        db.execute("""INSERT INTO hospital_plan_sources SELECT visit_id,2,namespace,'OTHER',data
                      FROM hospital_plan_sources WHERE visit_id=?""", (visit,))
        db.execute("UPDATE visits SET revision=2 WHERE id=?", (visit,))
    combined = read_handoff_register(store, desk, namespace, visit=visit, **query)
    assert combined["unknown_time_count"] == 0
    assert read_handoff_register(store, desk, namespace, visit=visit)["entries"] == []


def test_competing_reassignments_and_signature_failure_are_atomic(tmp_path):
    store = PilotStore(tmp_path / "team.sqlite")
    other = PilotStore(store.path)
    visit, *_, initial_doctor = team_case(store, local_day())
    staff = [store.issue_staff(name, "doctor")[0] for name in ("接班甲", "接班乙")]
    desks = [store.login(store.issue_staff(name, "terminal")[1]) for name in ("终端甲", "终端乙")]
    requests = [uuid4().hex for _ in desks]

    def attempt(index):
        worker = (store, other)[index]
        try:
            worker.terminal_reassign(desks[index], visit, "doctor", staff[index], "1:0", requests[index])
            return 200
        except WorkflowError as error:
            return error.status

    # A failure after the staffing UPDATE and transfer INSERT must roll back both.
    with store.tx(write=True) as db:
        db.execute("""CREATE TRIGGER reject_signature BEFORE INSERT ON followup_handoff_signatures
                      BEGIN SELECT RAISE(ABORT, 'test signature failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test signature failure"):
        attempt(0)
    with store.tx(write=True) as db:
        assert db.execute("SELECT coordinator_id FROM visits WHERE id=?", (visit,)).fetchone()[0] == initial_doctor
        assert db.execute("SELECT count(*) FROM followup_staff_transfers").fetchone()[0] == 0
        db.execute("DROP TRIGGER reject_signature")
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(attempt, range(2)))
    assert sorted(statuses) == [200, 409]
    won = statuses.index(200)
    assert attempt(won) == 200
    results = read_handoff_register(PilotStore(store.path), desks[0], "", visit=visit)
    assert len(results["entries"]) == 1
    entry = results["entries"][0]
    assert (entry["previous_owner"], entry["new_owner"], entry["request_id"]) == (initial_doctor, staff[won], requests[won])
    assert entry["actor_id"] == store.session_account(desks[won]) and entry["time_source"] == "transfer"
