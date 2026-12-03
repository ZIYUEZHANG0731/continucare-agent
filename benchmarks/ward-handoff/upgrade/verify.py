"""Upgrade a real 5082f4f hospital database in place and check its handoff receipts."""

import argparse
import json
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE.parent / "independent"))

from replay import (
    REGISTER,
    SHANGHAI,
    Fixtures,
    client,
    get_json,
    hospital,
    iso,
    process,
    runtime_hashes,
)

BASELINE = "5082f4f12aaeb3ce9010df65c301697fc54a2033"
REASSIGN = "/api/terminal/reassign"
OUTGOING = "合成值班护士"
LEGACY_NURSE = "合成旧版接手护士"
NEW_NURSE = "合成新版接手护士"
DOCTOR = "合成值班医生"


def schema_and_rows(path):
    """Read the actual tables between service processes without initializing anything."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        columns = tuple(row[1] for row in db.execute("PRAGMA table_info(followup_handoff_signatures)"))
        requests = tuple(db.execute(
            """SELECT sequence,request_id,role,previous_owner,new_owner FROM followup_staff_transfers
               ORDER BY sequence"""
        ))
        callbacks = tuple(db.execute(
            "SELECT transfer_sequence,assigned_at FROM followup_callback_handoffs ORDER BY transfer_sequence"
        ))
        signatures = tuple(db.execute(
            """SELECT transfer_sequence,assigned_at,actor_label,previous_owner_label,new_owner_label
               FROM followup_handoff_signatures ORDER BY transfer_sequence"""
        )) if columns else None
        return columns, requests, callbacks, signatures


def check_originals(api, expected, *, visit, window, terminal):
    by_case = get_json(api.get(REGISTER, params={"visit": visit}))
    by_window = get_json(api.get(REGISTER, params={"start": window[0], "end": window[1]}))
    assert by_case["unknown_time_count"] == by_window["unknown_time_count"] == 1
    assert by_case["next_before"] is by_window["next_before"] is None
    assert by_case["visit"] == visit
    assert not by_case["withdrawn"] and not by_case["backup_stopped"]
    assert len(by_case["entries"]) == len(expected)
    for actual, (original, time_source) in zip(by_case["entries"], expected, strict=True):
        assert actual["sequence"] > 0 and actual["actor_id"] == terminal
        assert actual["plan_revision"] == 1 and actual["time_source"] == time_source
        assert actual["assigned_at"] == original["earliest"]
        for key in ("request_id", "visit_id", "role", "previous_owner", "new_owner"):
            assert actual[key] == original[key]
        saved_labels = actual["actor_label"], actual["previous_owner_label"], actual["new_owner_label"]
        signed_labels = ("合成普通医院终端", original["previous_owner_label"], original["new_owner_label"])
        assert saved_labels == (signed_labels if time_source == "transfer" else (None, None, None))
    assert by_window["entries"] == [by_case["entries"][-1]]
    return by_case


def verify(baseline, candidate, workspace, endpoint):
    path = workspace / "cases.sqlite"
    day = datetime.now(SHANGHAI).replace(hour=6, minute=50, second=0, microsecond=0)
    window = (day.strftime("%Y-%m-%dT07:30"), day.strftime("%Y-%m-%dT07:36"))
    fixture = {"fixtures": {"distractors": {"contact": {"name": "合成缺报联系"}}}}
    with process(baseline, workspace, endpoint, "learned", initialize=True, purpose="old") as old:
        origin, code, clock, old_pid, _ = old
        cases = Fixtures(fixture, origin, code, clock, path, baseline)
        with closing(cases.terminal) as terminal:
            case = cases.case("合成升级病例 UPG", OUTGOING, DOCTOR)
            visit = case["id"]
            cases.contact("contact", case, case["nurse"], day)
            legacy_nurse_request = cases.transfer(
                "upgrade/old-nurse", case, "nurse", OUTGOING, LEGACY_NURSE, day.strftime("%Y-%m-%dT07:32:14+08:00")
            )
            cases.transfer(
                "upgrade/old-doctor", case, "doctor", DOCTOR, "合成旧版接手医生",
                day.strftime("%Y-%m-%dT07:34:27+08:00"),
            )
            terminal_id = terminal.account
            initial = terminal.get(REGISTER, params={"visit": visit})
            assert initial.status_code == 404
    # The old doctor action was real; the old schema never recorded its occurrence time.
    old_nurse = cases.originals["upgrade/old-nurse"]
    old_doctor = {**cases.originals["upgrade/old-doctor"], "earliest": None}
    expected = [(old_doctor, "unknown"), (old_nurse, "callback_handoff")]
    file_id = path.stat().st_ino
    columns, old_rows, callbacks, signatures = schema_and_rows(path)
    assert not columns and signatures is None
    assert [(row[1], row[2]) for row in old_rows] == [
        (old_nurse["request_id"], "nurse"), (old_doctor["request_id"], "doctor")
    ]
    assert callbacks == ((old_rows[0][0], old_nurse["earliest"]),)

    with process(candidate, workspace, endpoint, "learned", purpose="upgraded") as upgraded:
        origin, code, clock, upgraded_pid, _ = upgraded
        assert path.stat().st_ino == file_id
        columns, migrated_rows, migrated_callbacks, signatures = schema_and_rows(path)
        assert columns == ("transfer_sequence", "assigned_at", "actor_label", "previous_owner_label", "new_owner_label")
        assert (migrated_rows, migrated_callbacks, signatures) == (old_rows, callbacks, ())
        cases.origin, cases.clock = origin, clock
        cases.terminal = client(origin, code)
        with closing(cases.terminal) as terminal:
            assert terminal.account == terminal_id
            check_originals(terminal, expected, visit=visit, window=window, terminal=terminal_id)
            new_at = day.replace(hour=7, minute=41, second=52)
            new_request = cases.transfer("upgrade/new-nurse", case, "nurse", LEGACY_NURSE, NEW_NURSE, iso(new_at))
            expected.insert(0, (cases.originals["upgrade/new-nurse"], "transfer"))
            written = check_originals(terminal, expected, visit=visit, window=window, terminal=terminal_id)

    before_restart = schema_and_rows(path)
    with process(candidate, workspace, endpoint, "learned", purpose="restarted") as restarted:
        origin, code, _, restarted_pid, _ = restarted
        assert path.stat().st_ino == file_id
        with closing(client(origin, code)) as api:
            for request in (legacy_nurse_request, new_request):
                assert get_json(api.post(REASSIGN, json=request))["saved"] is True
            assert check_originals(api, expected, visit=visit, window=window, terminal=terminal_id) == written
    assert len({old_pid, upgraded_pid, restarted_pid}) == 3
    assert schema_and_rows(path) == before_restart
    _, final_rows, final_callbacks, final_signatures = before_restart
    assert final_rows[:2] == old_rows and len(final_rows) == 3
    assert final_callbacks[0] == callbacks[0] and len(final_callbacks) == 2
    assert len(final_signatures) == 1 and final_signatures[0][:2] == (final_rows[-1][0], iso(new_at))
    return {
        "baseline": BASELINE,
        "candidate_sha256": runtime_hashes(candidate),
        "old_register_status": initial.status_code,
        "same_sqlite_file": True,
        "distinct_service_processes": 3,
        "terminal_account_preserved": True,
        "legacy_signature_table_exists": False,
        "signature_columns_after_upgrade": list(columns),
        "signature_rows_after_upgrade_before_new_write": 0,
        "before_and_after_transfer_counts": [len(old_rows), len(final_rows)],
        "before_and_after_callback_counts": [len(callbacks), len(final_callbacks)],
        "final_signature_count": len(final_signatures),
        "case_results_newest_first": [
            {
                "request_id": entry["request_id"], "role": entry["role"], "time_source": entry["time_source"],
                "assigned_at": entry["assigned_at"],
            } for entry in written["entries"]
        ],
        "narrow_window_beijing": list(window),
        "narrow_window_requests": [old_nurse["request_id"]],
        "narrow_window_unknown_time_count": 1,
        "requests_retried_after_restart": [legacy_nurse_request["request_id"], new_request["request_id"]],
        "retained_receipts_unchanged_after_retry": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="cc-ward-upgrade-") as directory, hospital() as endpoint:
        work = Path(directory)
        baseline = work / "old"
        baseline.mkdir()
        archive_path = work / "old.tar"
        subprocess.run(["git", "archive", "--output", str(archive_path), BASELINE], cwd=ROOT, check=True)
        with tarfile.open(archive_path) as archive:
            archive.extractall(baseline, filter="data")
        result = verify(baseline, args.candidate.resolve(), work, endpoint)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
