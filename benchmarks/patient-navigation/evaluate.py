"""Compare frozen predictors on the internal held-out composition styles."""

import json
from collections import Counter
from pathlib import Path

from cases import CRITICAL, overlaps, read_cases, summarize
from navigation import ACTIONS, Predictor, static_suggest


def compare(cases, predictions):
    pairs = list(zip(cases, predictions, strict=True))
    return {
        "all": summarize(pairs),
        "by_style": {style: summarize([pair for pair in pairs if pair[0].style == style]) for style in "FGH"},
        "by_group": {kind: summarize([pair for pair in pairs if pair[0].kind == kind])
                     for kind in sorted({case.kind for case in cases})},
        "wrong_suggestions": [dict(id=case.id, style=case.style, group=case.kind, text=case.text,
                                   expected=case.expected, returned=action)
                              for case, action in pairs if action is not None and case.expected != action],
    }


def main():
    train = read_cases(Path("data/train.txt"), "ABC")
    development = read_cases(Path("data/dev.txt"), "DE")
    holdout = read_cases(Path("data/holdout.txt"), "FGH")
    for style in "FGH":
        counts = Counter(case.kind for case in holdout if case.style == style)
        assert all(counts[action] == 4 for action in ACTIONS), counts
        assert all(counts[kind] == 2 for kind in CRITICAL), counts
        assert counts["unsupported"] == 4, counts
    audit = overlaps(train + development + holdout)
    holdout_ids = {case.id for case in holdout}
    exclusions = {case_id for pair in audit for case_id in (pair["case"], pair["other"]) if case_id in holdout_ids}
    predictor = Predictor(Path("model.json"))
    methods = {
        "empty": lambda _: None,
        "static": static_suggest,
        "trained": predictor.suggest,
        "without_guard": lambda text: predictor._predict(text, guard=False, abstain_threshold=True),
        "without_thresholds": lambda text: predictor._predict(text, guard=True, abstain_threshold=False),
    }
    predictions = {name: [method(case.text) for case in holdout] for name, method in methods.items()}
    evaluations = {name: compare(holdout, values) for name, values in predictions.items()}
    overlap_excluded = None
    if exclusions:
        overlap_excluded = {name: summarize([(case, value) for case, value in zip(holdout, values, strict=True)
                                             if case.id not in exclusions]) for name, values in predictions.items()}
    trained = evaluations["trained"]
    coverage_delta = trained["all"]["correct_coverage"] - evaluations["static"]["all"]["correct_coverage"]
    gates = {
        "all_negative_zero": trained["all"]["false_suggestion"] == 0,
        "critical_groups_zero": all(trained["by_group"][kind]["false_suggestion"] == 0 for kind in CRITICAL),
        "max_one_wrong_action": trained["all"]["wrong_action"] <= 1,
        "correct_coverage_at_least_half": trained["all"]["correct"] * 2 >= trained["all"]["positive"],
        "coverage_delta_at_least_ten_points": trained["all"]["correct"] - evaluations["static"]["all"]["correct"]
                                             >= trained["all"]["positive"] / 10,
        "all_five_actions_suggested_correctly": all(trained["by_group"][action]["correct"] > 0 for action in ACTIONS),
    }
    result = {"evaluations": evaluations, "overlap": audit, "held_out_overlap_exclusions": sorted(exclusions),
              "after_overlap_exclusions": overlap_excluded, "coverage_delta": coverage_delta,
              "gates": gates, "pass_all_gates": all(gates.values())}
    Path("holdout_results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"methods": {name: result["all"] for name, result in evaluations.items()},
                      "coverage_delta": coverage_delta, "gates": gates, "overlaps": len(audit)}, indent=2))


if __name__ == "__main__":
    main()
