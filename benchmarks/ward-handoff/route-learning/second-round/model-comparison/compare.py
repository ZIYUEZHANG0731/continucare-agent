"""Compare model predictions using previously published development questions.

Run from the repository root:

    check_dir=$(mktemp -d)
    git show 2043e56:continucare_v2/data/ward_question_routes.json > "$check_dir/base.json"
    comparison=benchmarks/ward-handoff/route-learning/second-round/model-comparison
    .venv/bin/python -B "$comparison/compare.py" --base-model "$check_dir/base.json" > "$check_dir/report.json"
    diff -u "$comparison/report.json" "$check_dir/report.json"
"""

import argparse
import json
import sys
from pathlib import Path

LEARNING = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(LEARNING))

from fit import WardQuestionRoutes, extend_model, read_json

CONTROLS = (
    ("payroll", "这例眼下有哪些单子能用来算加班费？"),
    ("materials", "这例眼下有哪些单子能用来采购物料？"),
    ("past", "这例先前有哪些单子能顶班兜底？"),
    ("negative", "这例眼下有哪些单子不能顶班兜底？"),
    ("names", "这例眼下有哪些单子能顶班兜底、叫什么名称？"),
    ("extra-action", "这例眼下有哪些单子能顶班兜底？再把这些活派出去。"),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-model", type=Path, required=True)
    args = parser.parse_args()
    baseline = read_json(args.base_model)
    if baseline["version"] != "ward-question-routes/2-f7d0c5b0d8af":
        raise ValueError("this comparison requires the original published v2 asset")

    published = read_json(LEARNING / "independent/frozen.json")
    observed = published["observed"][0]["question"]
    feedback = {
        "version": 1,
        "observed": observed,
        "independent": published["independent"][0]["question"],
        "source": "shift_window",
        "case": "open",
    }
    increment = (json.dumps(feedback, ensure_ascii=False, indent=2) + "\n").encode()
    models = {
        "published_v2": WardQuestionRoutes.parse(baseline),
        "v2_with_feedback": WardQuestionRoutes.parse(extend_model(baseline, increment, schema_version=2)),
        "v3_with_feedback": WardQuestionRoutes.parse(extend_model(baseline, increment, schema_version=3)),
    }
    cases = [
        *((row["id"], row["question"], ["candidates"]) for row in published["independent"]),
        *((name, question, []) for name, question in CONTROLS),
    ]
    rows = [
        {
            "id": name,
            "question": question,
            "expected": expected,
            "actual": {arm: model.predict(question) for arm, model in models.items()},
        }
        for name, question, expected in cases
    ]
    report = {
        "measurement": "model_prediction_only",
        "fitted_observation": observed,
        "models": {
            arm: {
                "version": model.version,
                "development_sources_correct": sum(
                    row["actual"][arm] == row["expected"] for row in rows if row["expected"]
                ),
                "controls_triggered": sum(bool(row["actual"][arm]) for row in rows if not row["expected"]),
            }
            for arm, model in models.items()
        },
        "cases": rows,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
