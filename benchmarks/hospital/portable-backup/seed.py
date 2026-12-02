"""Create two synthetic hospital backups around a specific callback completion."""

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

from continucare_v2.pilot_cadence import FollowupCadence, stamp
from continucare_v2.pilot_store import PilotStore, local_day


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def main(repo, work):
    sys.path[:0] = [str(repo / "benchmarks/terminal-tool-skill/frozen/v1"),
                    str(repo / "benchmarks/callback-handoff/register/evaluation")]
    import synthetic
    from fixtures import ward_type

    day = local_day()
    tomorrow = (day + timedelta(days=1)).isoformat()
    ward = ward_type(synthetic.Ward, synthetic.Clock, PilotStore, FollowupCadence, stamp)(
        work, day=day.isoformat(), population=0)
    with ward.online(seed=False):
        case = ward.start_case()
        ward.set_time("17:03", tick=True)
        ward.attempt(case, "no_answer")
        first = ward.booking(case, "23:59")
        ward.handoff(case, "evening")
        second = ward.booking(case, "00:03", scheduled_day=tomorrow)
        ward.attempt(case, "no_answer", disposition="keep")
        expected = []
        for moment in ("before", "after"):
            if moment == "after":
                ward.attempt(case, "contacted", booking=second, duplicate=True)
            snapshots = []
            for wanted_day, expected_id in ((day.isoformat(), first.id), (tomorrow, second.id)):
                params = urlencode({"visit": case.visit, "day": wanted_day})
                result = ward.api("terminal", "/api/team/callback-register?" + params)
                row, = result["entries"]
                assert row["id"] == expected_id
                if expected_id == first.id:
                    assert row["replaced_by"] == second.id and row["completed_at"] is None
                else:
                    assert row["replaces"] == first.id and row["linked_attempt_count"] == (2 if moment == "after" else 1)
                    assert bool(row["completed_at"]) == (moment == "after")
                snapshots.append({"day": wanted_day, "entries": digest(result["entries"])})
            target = work / (moment + ".sqlite")
            subprocess.run([sys.executable, "-m", "continucare_v2", "--pilot", "--db", str(ward.database),
                            "--backup-to", str(target)], check=True, capture_output=True)
            expected.append({"file": target.name, "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                             "visit": case.visit, "lookups": snapshots, "stage": moment})
    (work / "expected.json").write_text(json.dumps(expected, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    args = parser.parse_args()
    main(args.repo.resolve(), args.work.resolve())
