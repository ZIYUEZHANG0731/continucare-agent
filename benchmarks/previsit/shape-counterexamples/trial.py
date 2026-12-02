"""Test the fixed prompt learner against all six-bit synthetic acceptance tables."""

import argparse
import json
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from continucare_v2.ortho_previsit import OrthoPrevisit
from continucare_v2.previsit_adaptive import (
    blocks,
    discover,
    fields,
    observation,
    probe,
)
from continucare_v2.previsit_rehearsal import ACCEPTANCE, PAPER, assess, replay
from continucare_v2.store import WorkflowError

COUNTS = {1: 8, 3: 1}
HYPOTHESES = (0, 3, 5, 6, 7)


def rejects(table, shape):
    return 1 <= shape <= 6 and bool(table & (1 << (shape - 1)))


def shape_id(names):
    return sum(1 << bit for bit, name in enumerate(PAPER) if name in names)


def rule_table(rule):
    return sum(1 << (shape - 1) for shape in range(1, 7) if blocks(rule, shape))


def theoretical(table):
    def respond(shapes):
        return [
            {
                "case": f"paper-{shape}",
                "actions": ["confirm_submission"],
                "paper_present": list(fields(shape)),
                "outcome": "paper_incomplete" if rejects(table, shape) else "submitted",
                "submit_status": 400 if rejects(table, shape) else 200,
            }
            for shape in shapes
        ]

    return discover(COUNTS, respond)


def receipts(traces):
    return sum(isinstance(row.get("submit_status"), int) for row in traces)


def run_table(table):
    actual_validate = OrthoPrevisit._paper_valid

    def synthetic_validate(values, *, complete):
        actual_validate(values, complete=False)
        shape = shape_id([name for name in PAPER if values.get(name, "").strip()])
        if complete and rejects(table, shape):
            raise WorkflowError(400, "纸面资料需要按本合成场景的字段组合提交。")

    predicted = theoretical(table)
    observed = []

    def observe(shapes):
        traces = probe(shapes)
        assert [observation(t, s) for t, s in zip(traces, shapes, strict=True)] == [
            rejects(table, s) for s in shapes
        ]
        observed.extend(shapes)
        return traces

    with patch.object(OrthoPrevisit, "_paper_valid", staticmethod(synthetic_validate)):
        learned = discover(COUNTS, observe)
        assert (
            learned["fields"] == predicted["fields"]
            and learned["decision"] == predicted["decision"]
        )
        rule = shape_id(learned["fields"])
        pending = sorted(set(range(8)) - set(observed))
        discovered = observed.copy()
        trace = observe(pending)
        detected = [
            shape
            for shape, row in zip(pending, trace, strict=True)
            if observation(row, shape) != blocks(rule, shape)
        ]
        gate, fixed_cost = "abstained", 0
        if learned["decision"] == "compare":
            before = replay(ACCEPTANCE, ())
            after = replay(ACCEPTANCE, tuple(learned["fields"]))
            gate, fixed_cost = (
                assess(before, after)["gate"],
                receipts(before) + receipts(after),
            )
    fits = table == rule_table(rule)
    assert len(set(observed)) == len(observed) == 8 and (not detected) == fits
    return {
        "table": table,
        "in_hypotheses": table in [rule_table(h) for h in HYPOTHESES],
        "decision": learned["decision"],
        "fields": learned["fields"],
        "fits_grid": fits,
        "discovery_shapes": discovered,
        "extra_shapes": pending,
        "counterexamples": detected,
        "fixed_gate": gate,
        "fixed_submissions": fixed_cost,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--table", type=int, action="append", choices=range(64))
    args = parser.parse_args()
    tables = list(range(64)) if not args.table else sorted(set(args.table))
    rows = []
    for t in tables:
        rows.append(run_table(t))
        print(t, flush=True)
    counts = Counter(
        (r["in_hypotheses"], r["fits_grid"], r["fixed_gate"]) for r in rows
    )
    groups = [
        {"in_hypotheses": k[0], "fits_grid": k[1], "fixed_gate": k[2], "count": v}
        for k, v in sorted(counts.items())
    ]
    with args.out.open("x", encoding="utf-8") as f:
        json.dump(
            {
                "scope": "synthetic field-presence validators",
                "groups": groups,
                "rows": rows,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
        f.write("\n")


if __name__ == "__main__":
    main()
