import csv
import json
import re
from collections import defaultdict
from pathlib import Path

root = Path(__file__).parent
with (root / "cases.tsv").open() as stream:
    cases = list(csv.DictReader(stream, delimiter="\t"))
predicted = [json.loads(line)["action"] for line in (root / "predictions.jsonl").read_text().splitlines()]
assert len(predicted) == len(cases)
triggers = {
    "复诊预约": "signed_appointment",
    "提交的近况": "submitted_report",
    "护士回拨": "callback_progress",
    "手机号后四位": "registered_phone_suffix",
    "签到安排": "checkin_schedule",
}
scores = {name: defaultdict(lambda: [0, 0]) for name in ["trained", "fixed", "no_suggestion"]}
rows = []
for row, inferred in zip(cases, predicted, strict=True):
    found = re.findall("|".join(triggers), row["utterance"])
    fixed = triggers[found[0]] if len(found) == 1 else None
    expected = None if row["action"] == "null" else row["action"]
    results = {"trained": inferred, "fixed": fixed, "no_suggestion": None}
    strata = ["all", row["layer"], "positive" if expected else "protected"]
    if expected:
        strata.append(expected)
    for method, action in results.items():
        assert action is None or action in triggers.values()
        for group in strata:
            scores[method][group][0] += int(action == expected)
            scores[method][group][1] += 1
    rows.append({**row, **results, "expected": expected})
summary = {method: dict(counts) for method, counts in scores.items()}
(root / "classifier-results.json").write_text(json.dumps({"scores": summary, "cases": rows}, ensure_ascii=False, indent=2) + "\n")
for method, counts in summary.items():
    print(method, " ".join(f"{category} {ok}/{n}" for category, (ok, n) in counts.items()))
for row in rows:
    if row["expected"] is None and row["trained"] is not None:
        print(row["id"], row["trained"], row["utterance"])
