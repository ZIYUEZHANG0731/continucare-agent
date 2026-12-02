"""Compare the same synthetic cases and freeze on the validation split alone."""

import argparse
import json
import math
from pathlib import Path

from ward_contract import FIELDS, HERE, digest, write_json


def selection_key(arm, report):
    metrics = report["metrics"]
    return (metrics["false_routed_abstain"], -metrics["strict_correct"],
            metrics["extra_fields_correct_family"], arm != "original")


def paired(base, candidate):
    up = sum(not base[key]["exact"] and row["exact"] for key, row in candidate.items())
    down = sum(base[key]["exact"] and not row["exact"] for key, row in candidate.items())
    disagreements = up + down
    p = min(1.0, 2 * sum(math.comb(disagreements, i) for i in range(min(up, down) + 1)) / (2**disagreements))
    return {"gains": up, "losses": down, "unchanged": len(base) - disagreements, "two_sided_exact_p": round(p, 6)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", action="append", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--selection", action="store_true")
    args = parser.parse_args()
    reports = {}
    outcome_maps = {}
    shared = None
    for path in args.report:
        report = json.loads(path.read_text(encoding="utf-8"))
        arm = report["arm"]
        common = {name: report[name] for name in (
            "order", "split_sha256", "prompt_sha256", "model_manifest_sha256", "mlx", "mlx_lm", "device", "decode",
        )}
        outcomes = {row["id"]: row for row in report["outcomes"]}
        common["expected"] = {key: row["expected"] for key, row in outcomes.items()}
        if arm in reports or len(outcomes) != len(report["outcomes"]) or (shared is not None and common != shared):
            raise ValueError("Report arms must be distinct and share the exact same frozen evaluation.")
        reports[arm] = {"metrics": report["metrics"], "report_sha256": digest(path), "adapter_sha256": report["adapter_sha256"]}
        outcome_maps[arm] = outcomes
        shared = common
    if "base" not in reports or len(reports) < 2:
        raise ValueError("The same-weight untrained baseline and a trained adapter are required.")
    assert shared is not None

    base = reports["base"]["metrics"]
    candidate_arms = sorted(set(reports) - {"base"})
    result = {"split_sha256": shared["split_sha256"], "arms": reports,
              "paired_vs_base": {arm: paired(outcome_maps["base"], outcome_maps[arm]) for arm in candidate_arms}}
    if {"original", "augmented"} <= reports.keys():
        result["paired_augmented_vs_original"] = paired(outcome_maps["original"], outcome_maps["augmented"])
    if args.selection:
        if set(candidate_arms) != {"original", "augmented"} or shared["split_sha256"] != digest(HERE / "validation.jsonl"):
            raise ValueError("Selection uses both trained arms and the frozen 12-item development split.")
        selected = min(candidate_arms, key=lambda arm: selection_key(arm, reports[arm]))
        scores = reports[selected]["metrics"]
        issues = []
        if scores["false_routed_abstain"]:
            issues.append("false_routed_abstain")
        if scores["strict_correct"] <= base["strict_correct"]:
            issues.append("no_strict_improvement")
        lower = [f for f in FIELDS if scores["by_family"][f]["strict_correct"] < base["by_family"][f]["strict_correct"]]
        if lower:
            issues.append({"family_regression": lower})
        result.update({"selected": selected, "selected_adapter_sha256": reports[selected]["adapter_sha256"],
                       "validation_gate_passed": not issues, "validation_gate_issues": issues})
    write_json(args.output, result)
    print(json.dumps({key: result[key] for key in result if key != "arms"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
