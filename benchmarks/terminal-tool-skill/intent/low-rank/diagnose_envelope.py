"""Apply one frozen, exact prefix removal to already generated synthetic answers."""

import argparse
import json
from pathlib import Path

from assess import summarize
from compare import paired
from ward_contract import digest, grade, parse, write_json

EMPTY_TEMPLATE_PREFIX = "<think>\n\n</think>\n\n"


def diagnose(report):
    outcomes = []
    for observed in report["outcomes"]:
        raw = observed["raw"]
        removed = raw.startswith(EMPTY_TEMPLATE_PREFIX)
        actual = parse(raw.removeprefix(EMPTY_TEMPLATE_PREFIX))
        exact, partial, missing, extra = grade(observed["expected"], actual)
        false_route = (observed["expected"]["family"] == "abstain"
                       and actual is not None and actual["family"] != "abstain")
        outcomes.append({**observed, "actual": actual, "exact": exact, "partial": partial, "missing": missing,
                         "extra": extra, "false_routed_abstain": false_route, "empty_prefix_removed": removed})
    return outcomes


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    arms = {}
    expected_by_id = None
    split_sha256 = None
    for path in args.report:
        report = json.loads(path.read_text(encoding="utf-8"))
        current = {row["id"]: row["expected"] for row in report["outcomes"]}
        if report["arm"] in arms or (split_sha256 is not None and (
                expected_by_id != current or split_sha256 != report["split_sha256"])):
            raise ValueError("Expected matching cases and distinct report arms.")
        expected_by_id, split_sha256 = current, report["split_sha256"]
        outcomes = diagnose(report)
        arms[report["arm"]] = {"original_report_sha256": digest(path), "metrics": summarize(outcomes),
                             "empty_prefix_removals": sum(row["empty_prefix_removed"] for row in outcomes),
                             "outcomes": outcomes}
    if set(arms) != {"base", "original", "augmented"}:
        raise ValueError("Expected all three frozen raw arms.")
    rows = {arm: {row["id"]: row for row in value["outcomes"]} for arm, value in arms.items()}
    write_json(args.output, {"split_sha256": split_sha256, "method": "remove_one_exact_empty_template_prefix",
                             "arms": arms, "paired_vs_base": {arm: paired(rows["base"], rows[arm])
                                                                for arm in ("original", "augmented")},
                             "paired_augmented_vs_original": paired(rows["original"], rows["augmented"])})
    print({arm: data["metrics"]["strict_correct"] for arm, data in arms.items()})


if __name__ == "__main__":
    main()
