"""A fitted answer to a paraphrase cannot stand in for correcting the original failure."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROUTES = ROOT / "benchmarks/ward-handoff/route-learning"


def test_rejected_correction_emits_no_candidate_when_the_original_still_fails(tmp_path):
    base = tmp_path / "base.json"
    report = tmp_path / "replay.json"
    model = tmp_path / "candidate.json"
    subprocess.run([sys.executable, str(ROUTES / "fit.py"), "--output", str(base)], check=True)
    result = subprocess.run([
        sys.executable, str(ROUTES / "ablate.py"), "--base-model", str(base),
        "--feedback", str(ROUTES / "second-round/extra-action.json"), "--output", str(report),
        "--candidate-model", str(model),
    ], check=False)
    assert result.returncode == 1
    replay = json.loads(report.read_text())
    evidence = replay["synthetic_increment"]
    assert evidence["correct_source_control"]["pass"] and evidence["retained_after"]["pass"]
    assert not evidence["corrected_after"]["pass"] and not evidence["corrected_after"]["calls"]
    assert all(row["database_unchanged"] and row["write_attempts"] == 0 for row in evidence.values())
    assert replay["candidate"]["decision"] == "reject" and not model.exists()
