import json

import pytest

from benchmarks.hospital.timeline_live import (
    AFTER,
    BEFORE,
    CORRECTED,
    EMPTY,
    TRAINING,
    acceptance,
)


@pytest.mark.parametrize("name", [TRAINING, BEFORE, AFTER, CORRECTED, EMPTY])
def test_local_fallback_never_counts_as_a_completed_live_model_run(name):
    successful = {"scheduled": 1, "required_completed": 1, "completed": 1, "recovered_report": 1,
                  "model": 1, "model_required_completed": 1, "model_completed": 1,
                  "completed_after_patient_choice": 1, "fallback": 0}
    tasks = {phase: successful.copy() for phase in [TRAINING, BEFORE, AFTER, CORRECTED, EMPTY]}
    measured = {"valid": 10, "input_rejected": 0, "budget_exhausted": 0, "unfinished": 0}
    assert acceptance(tasks, measured, True)["passed"]
    tasks[name].update(model=0, model_completed=0, model_required_completed=0, fallback=1)
    rejected = acceptance(tasks, measured, True)
    assert not rejected["passed"] and name in json.dumps(rejected["missing"])
