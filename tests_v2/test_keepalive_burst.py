"""Check transport identity and verify the synthetic workload against the real pilot CLI."""

from benchmarks.hospital.keepalive_burst import opening_records, retained, run
from benchmarks.hospital.roster_burst import seed
from continucare_v2.pilot_store import PilotStore


def test_connection_proof_cannot_count_a_reconnect_or_double_count_one_stream():
    a, b, c = object(), object(), object()
    assert retained([a, b], [a, b]) == 2
    assert retained([a, b], [c, b]) == 1
    assert retained([a, a, None], [a, a, None]) == 1
    assert retained([a, b], [b, a]) == 0


def test_real_keepalive_mixed_burst_keeps_each_account_and_replays_checkins():
    report = run(4, 1, all_active=True)
    assert report["passed"]
    assert report["sessions_match"] and report["verified_logins"] == 6
    assert report["retained_connections"] == report["reads_on_original_stream"] == report["retained_from_login"] == 6
    assert report["initially_unopened"] and report["openings_match"]
    assert report["opened_visits"] == report["opening_audits"] == report["display_proofs"] == 4
    assert report["mixed_readers"] == {"doctor": 1, "nurse": 1, "patient": 4}
    assert report["verified_reads"] == report["reads_started_before_first_result"] == 6
    assert report["checkins"] == report["verified_pairs"] == 4
    assert report["requests"]["write"]["status"] == {"201": 8}


def test_opening_check_rejects_wrong_actor_and_duplicate_event(tmp_path):
    store = PilotStore(tmp_path / "pilot.sqlite")
    groups, assignments, _ = seed(store, {"patient": 2, "doctor": 1, "nurse": 1, "terminal": 0})
    (account, code, _), (other, _, _) = groups["patient"]
    visit, = assignments[account]
    token = store.login(code, role="patient")
    store.detail(token, visit)
    assert opening_records(store, {(account, visit)})["openings_match"]
    assert not opening_records(store, {(other, visit)})["openings_match"]
    store.detail(token, visit)
    assert opening_records(store, {(account, visit)}) == {
        "opened_visits": 1, "opening_audits": 2, "openings_match": False,
    }
