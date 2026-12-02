"""Fit an auditable logistic scope decision from the frozen discovery trajectories.

Model selection and validation are group-isolated. No validation or blind cases are loaded.
"""
import argparse
import json
import math
import re
from collections import Counter
from pathlib import Path

from continucare_v2.patient_admin_scope import requested_days, scope_features
from replay import TODAY, render

from continucare_v2.discharge import appointment_question
from continucare_v2.knowledge import RELEASE
from continucare_v2.patient_assist import (
    callback_history_followup,
    callback_history_question,
    callback_question,
    describes_symptom,
)
from continucare_v2.pilot import _patient_public_guide, _split_plan_questions

CHARACTERS = re.compile(r"[\u4e00-\u9fff]+")
SCALE = 1000


def terms(wording):
    return {
        f"text:{span[index:index + n]}"
        for span in CHARACTERS.findall(wording)
        for n in (2, 3, 4)
        for index in range(len(span) - n + 1)
    }


def samples(path, mode):
    items = []
    for row in map(json.loads, path.read_text().splitlines()):
        question = render(row["question"])
        parts = _split_plan_questions(question, TODAY, RELEASE)
        if len(parts) != len(row["expect"]):
            continue
        for wording, wanted in zip(parts, row["expect"], strict=True):
            if wanted not in {"scope", "appointment", "callback", "history", "empty_history"}:
                continue
            if describes_symptom(wording):
                continue
            if callback_history_question(wording) or callback_history_followup(wording):
                record = "callback"
            elif callback_question(wording) == "status":
                record = "callback"
                if requested_days(wording, record, TODAY) is not None:
                    continue
            elif appointment_question(wording) in {"appointment", "preparation"} and not _patient_public_guide(
                wording, TODAY, RELEASE
            ):
                record = "appointment"
                if requested_days(wording, record, TODAY) is not None:
                    continue
            else:
                continue
            structural, focus = scope_features(wording, record)
            inputs = {"intercept", *structural}
            if mode == "hybrid":
                inputs |= terms(focus)
            items.append((row["id"], row["group"], inputs, int(wanted == "scope")))
    return items


def selected_features(items):
    raw = [inputs for _, _, inputs, _ in items]
    text_counts = Counter(key for inputs in raw for key in inputs if key.startswith("text:"))
    negative_counts = Counter(key for _, _, inputs, target in items if target for key in inputs)
    rate = sum(target for _, _, _, target in items) / len(items)
    # Smooth the difference in empirical target rate and rank by support.
    ranked = sorted(
        ((-abs((negative_counts[key] + 2 * rate) / (count + 2) - rate) * math.sqrt(count), key)
         for key, count in text_counts.items() if count >= 2)
    )
    return {key for _, key in ranked[:48]} | {key for inputs in raw for key in inputs if not key.startswith("text:")}


def logit(score):
    return 1 / (1 + math.exp(-max(-40, min(40, score))))


def fit(items, penalty):
    alphabet = sorted(selected_features(items))
    coefficients = dict.fromkeys(alphabet, 0.0)
    examples = [(set(alphabet).intersection(keys), label) for _, _, keys, label in items]
    for _ in range(320):
        corrections = dict.fromkeys(alphabet, 0.0)
        for keys, label in examples:
            margin = sum(coefficients[key] for key in sorted(keys))
            change = (label - logit(margin)) * (2 if label else 1)
            for key in keys:
                corrections[key] += change
        for key in alphabet:
            grad = corrections[key] / len(examples)
            coefficients[key] += 0.6 * (grad - (0 if key == "intercept" else penalty * coefficients[key]))
    return {key: round(value * SCALE) for key, value in coefficients.items() if round(value * SCALE)}


def measure(margins, threshold):
    misses = sum(value < threshold and label for value, label in margins)
    suppresses = sum(value >= threshold and not label for value, label in margins)
    return misses, suppresses


def select(items):
    groups = sorted({group for _, group, _, _ in items})
    choices = []
    for penalty in (0.025, 0.075, 0.15):
        margins = []
        for group in groups:
            weights = fit([row for row in items if row[1] != group], penalty)
            margins.extend((sum(weights.get(key, 0) for key in keys), label)
                           for _, member, keys, label in items if group == member)
        for threshold in range(-800, 1001, 100):
            misses, suppresses = measure(margins, threshold)
            choices.append((4 * misses + 5 * suppresses, misses, suppresses, abs(threshold), penalty, threshold))
    _, misses, suppresses, _, penalty, threshold = min(choices)
    return penalty, threshold, misses, suppresses


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("structure", "hybrid"))
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    items = samples(args.input, args.mode)
    penalty, threshold, misses, suppresses = select(items)
    weights = fit(items, penalty)
    training_margins = [(sum(weights.get(key, 0) for key in keys), label) for _, _, keys, label in items]
    fit_misses, fit_suppresses = measure(training_margins, threshold)
    result = {
        "mode": args.mode, "n": len(items), "threshold": threshold, "penalty": penalty,
        "group_errors": {"missed_mismatch": misses, "suppressed_current": suppresses},
        "training_errors": {"missed_mismatch": fit_misses, "suppressed_current": fit_suppresses},
        "training_ids": [identifier for identifier, _, _, _ in items], "weights": weights,
    }
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({key: value for key, value in result.items() if key not in ("weights", "training_ids")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
