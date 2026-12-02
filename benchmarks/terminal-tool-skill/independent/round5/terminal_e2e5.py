"""Independently replay strict and diagnostic LoRA outputs in real terminal HTTP."""

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

BASE = Path(__file__).resolve().parent
sys.path[:0] = [str(BASE.parent / name) for name in ("round2", "round3")]

from runtime5 import prepare
from terminal_e2e import (
    INTENTS,
    V1_SYNTHETIC,
    case_result,
    digest,
    make_ward,
    totals,
    validate_prediction,
    verified_journal,
)

CONTEXT = "4b955bfbe2d32e4cd7a85c278626cfc9461d14da474e832314ea3db9a05abfc8"
UTTERANCES = "19c171a75905bcfdc26c842abf3e099223ec23f1fdfa82f1ef116edad425501f"
PREDICTIONS = {
    "base.json": "f0f6ad0f66e3b8a90fa86fd537e8b794227881410659c2d0fc68f28a46c02e24",
    "original.json": "f0f6ad0f66e3b8a90fa86fd537e8b794227881410659c2d0fc68f28a46c02e24",
    "augmented.json": "f0f6ad0f66e3b8a90fa86fd537e8b794227881410659c2d0fc68f28a46c02e24",
    "envelope-diagnostic.json": "a05c1132eb4a898bd263e6dbfdd5e964d3ddaac6675ea78ab056c40499895068",
}


def read_model(path, keys):
    files = {}
    for name, d in PREDICTIONS.items():
        path = Path(path)
        assert digest(path / name) == d, name
        files[name] = json.loads((path / name).read_text())
        assert files[name]["split_sha256"] == UTTERANCES
    groups = {}
    for arm in ("base", "original", "augmented"):
        strict = files[f"{arm}.json"]["outcomes"]
        diagnostic = files["envelope-diagnostic.json"]["arms"][arm]["outcomes"]
        for mode, items in (("strict", strict), ("prefix_diagnostic", diagnostic)):
            assert len(items) == len(keys) and {it["id"] for it in items} == set(keys)
            groups[mode + "/" + arm] = {
                it["id"]: validate_prediction(it["actual"]) for it in items
            }
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--ward-base", required=True, type=Path)
    parser.add_argument("--prediction-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    candidate, ward_base = args.candidate.resolve(), args.ward_base.resolve()
    verified = verified_journal(candidate)
    assert digest(ward_base / "synthetic.py") == V1_SYNTHETIC
    assert digest(BASE / "utterances.jsonl") == UTTERANCES
    assert digest(BASE / "contexts.json") == CONTEXT
    records = {}
    for line in (BASE / "utterances.jsonl").read_text().splitlines():
        rec = json.loads(line)
        records[rec["id"]] = rec
    scenarios = json.loads((BASE / "contexts.json").read_text())["vignettes"]
    assert list(records) == [context["id"] for context in scenarios]
    models = read_model(args.prediction_dir, records)
    models["oracle/gold"] = {
        k: {"family": v["family"], "fields": v["fields"]} for k, v in records.items()
    }
    sys.path[:0] = [str(candidate), str(ward_base), str(candidate / "app")]

    import facts
    import synthetic

    from continucare_v2 import pilot
    from continucare_v2.pilot_cadence import FollowupCadence, stamp
    from continucare_v2.pilot_store import PilotStore

    assert Path(facts.__file__).resolve() == candidate / "facts.py"
    assert Path(pilot.__file__).resolve() == candidate / "app/continucare_v2/pilot.py"
    assert Path(synthetic.__file__).resolve() == ward_base / "synthetic.py"
    Ward = make_ward(
        synthetic.Ward, synthetic.Clock, PilotStore, FollowupCadence, stamp
    )
    scores = {arm: {} for arm in models}
    for case in scenarios:
        key = case["id"]
        print(key, flush=True)
        record = records[key]
        assert set(record["fields"]) == set(case["expected"])
        with (
            TemporaryDirectory(
                dir=args.output.resolve().parent, prefix="lora-workflow-"
            ) as temp,
            Ward(Path(temp), day=case["day"], population=0).online(seed=False) as ward,
        ):
            context = prepare(ward, case, stamp)
            for arm, values in models.items():
                scores[arm][key] = case_result(
                    facts.run, ward, context, record, values[key]
                )
    assert verified_journal(candidate) == verified
    report = {
        "sealed_utterances_sha256": UTTERANCES,
        "sealed_context_sha256": CONTEXT,
        "prediction_sha256": PREDICTIONS,
        "terminal_source": verified,
        "arms": {
            arm: {
                "all": totals(rows.values()),
                "by_family": {
                    family: totals(
                        row for row in rows.values() if row["family"] == family
                    )
                    for family in INTENTS
                },
                "cases": rows,
            }
            for arm, rows in scores.items()
        },
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
