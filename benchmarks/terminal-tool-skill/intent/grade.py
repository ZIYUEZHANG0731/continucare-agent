"""Independently recompute per-case strict intent and abstention scores for a frozen run."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def score(folder, name):
    cases = folder / "independent.jsonl"
    rows = [json.loads(line) for line in cases.read_text().splitlines()]
    truth = {row["id"]: row for row in rows}
    report = json.loads((folder / name).read_text())
    if len(rows) != len(truth) or digest(cases) != report["holdout_sha256"]:
        raise ValueError("Independent inputs do not match the frozen case file.")
    schema_run = name == "blind-comparison.json"
    artifacts = {"plain": folder.parent / "v1" / "frozen.json"}
    recorded = report["candidate_sha256"]
    if schema_run:
        artifacts["typed"] = folder / "frozen.json"
    else:
        recorded = {"plain": recorded}
    if {mode: digest(path) for mode, path in artifacts.items()} != recorded:
        raise ValueError("A recorded candidate differs from its original content.")
    calls = defaultdict(Counter)
    predictions = {}
    for outcome in report["outcomes"]:
        mode, arm, order = outcome.get("decoding", "plain"), outcome["arm"], outcome["order"]
        key = (mode, arm, order, outcome["id"])
        if key in predictions:
            raise ValueError("Duplicate outcome: " + str(key))
        prediction = outcome["prediction"]
        predictions[key] = prediction
        expected = truth[outcome["id"]]
        exact = prediction == {"family": expected["family"], "fields": sorted(expected["fields"])}
        false_dispatch = expected["family"] == "abstain" and prediction is not None and prediction["family"] != "abstain"
        if (exact, false_dispatch) != (outcome["exact"], outcome["false_dispatch"]):
            raise ValueError("Recorded grade differs from the predicted fields: " + str(key))
        results = calls[mode, arm, order]
        results["valid"] += prediction is not None
        results["exact"] += exact
        results["false_dispatch"] += false_dispatch
        results["exact_" + expected["family"]] += exact
        observed_fields = set(prediction["fields"]) if prediction else set()
        expected_fields = set(expected["fields"])
        results["missing_fields"] += len(expected_fields - observed_fields)
        results["extra_fields"] += len(observed_fields - expected_fields)
    output = {}
    expected_count = len(truth) * len(artifacts) * 3 * 2
    if len(predictions) != expected_count:
        raise ValueError("Incomplete case coverage.")
    for mode in artifacts:
        for arm in ("seed", "expert", "reflected"):
            stable = sum(predictions[mode, arm, "forward", key] == predictions[mode, arm, "reverse", key] for key in truth)
            output[mode + "_" + arm] = {
                "cases": len(truth), "forward": calls[mode, arm, "forward"],
                "reverse": calls[mode, arm, "reverse"], "identical_predictions": stable,
            }
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", choices=("v1", "schema"))
    args = parser.parse_args()
    folder = Path(__file__).resolve().parent / args.study
    print(json.dumps(score(folder, "blind.json" if args.study == "v1" else "blind-comparison.json"), indent=2))
