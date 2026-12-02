"""Compare the audited reporter against a precomputed, exhaustive synthetic truth grid."""

import argparse
import json
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from trial import COUNTS, PAPER, OrthoPrevisit, WorkflowError, fields, rejects, shape_id

from continucare_v2.previsit_adaptive import budgeted_rehearsal
from continucare_v2.previsit_audit.field_combinations import audit


def evaluate(row):
    table = row["table"]
    validate = OrthoPrevisit._paper_valid
    profile = {
        "schema": "previsit-paper-shapes/v1",
        "manifest": "a" * 64,
        "patterns": [
            {"present": list(fields(s)), "enabled_saves": n, "disabled_saves": 0}
            for s, n in COUNTS.items()
        ],
    }

    def variant(data, *, complete):
        validate(data, complete=False)
        mask = shape_id([key for key in PAPER if data.get(key, "").strip()])
        if complete and rejects(table, mask):
            raise WorkflowError(400, "纸面资料需要按本合成场景的字段组合提交。")

    with patch.object(OrthoPrevisit, "_paper_valid", staticmethod(variant)):
        report = budgeted_rehearsal(profile, budget=8, resume=None, verify=True)
        checked = audit(profile, report)
    verification = checked["field_audit"]
    matches = row["fits_grid"]
    assert (verification["status"] == "passed") == matches and verification[
        "observed_shapes"
    ] == 8
    assert verification["counterexample_masks"] == row["counterexamples"]
    assert checked["eligible_for_manual_review"] == (
        matches and row["fixed_gate"] == "passed"
    )
    assert not checked["promotion_allowed"]
    return {
        "table": table,
        "status": verification["status"],
        "counterexamples": verification["counterexample_masks"],
        "reused": len(verification["reused_masks"]),
        "new": 8 - len(verification["reused_masks"]),
        "fixed_gate": row["fixed_gate"],
        "eligible": checked["eligible_for_manual_review"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--grid", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    grid = json.loads(args.grid.read_text())
    observations = [evaluate(r) for r in grid["rows"]]
    counts = Counter(r["status"] for r in observations)
    with args.out.open("x") as f:
        json.dump(
            {
                "counts": counts,
                "eligible": sum(r["eligible"] for r in observations),
                "rows": observations,
            },
            f,
            indent=2,
        )
        f.write("\n")


if __name__ == "__main__":
    main()
