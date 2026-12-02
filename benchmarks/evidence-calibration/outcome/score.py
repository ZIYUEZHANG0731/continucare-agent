"""Paired scoring on pre-generated, evaluator-only packets. No counterfactual packet is passed to a policy."""

import argparse
import hashlib
import json
import random
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

BENCHMARK_DIR = Path(__file__).resolve().parent
MIN_GAIN = .03
MAX_SLICE_LOSS = .05
RISK_SLICES = ("selection", "shift", "sparse")
BOOTSTRAP_SEED = 9407251
REPLICATES = 4000


def score_document(packet):
    return int(packet["transport"] == "ok" and packet["present"] and packet["citable"]
               and packet["same_case"] and packet["in_scope"])


def visible(episode, local_only=False):
    history = episode["history"]
    if local_only:
        history = [event for event in history if event[0] == episode["scope"]]
    return {"scope": episode["scope"], "eligible": episode["eligible"], "history": history}


def run_worker(inputs, adapter):
    lines = "".join(json.dumps(case, separators=(",", ":")) + "\n" for case in inputs)
    proc = subprocess.run([sys.executable, str(BENCHMARK_DIR / "worker.py"), str(adapter)], input=lines, text=True,
                          capture_output=True, timeout=300, check=True, cwd=adapter.parent)
    choices = [json.loads(line) for line in proc.stdout.splitlines()]
    if len(choices) != len(inputs):
        raise ValueError("Candidate returned the wrong number of decisions")
    return choices


def outcome(episode, choice):
    if choice is None:
        return 0, 0
    if choice not in episode["eligible"] or choice not in episode["callable_after"]:
        return 0, 0
    return score_document(episode["packets"][choice]), 1


def summary(rows):
    static = sum(row[0] for row in rows)
    candidate = sum(row[1] for row in rows)
    gain = sum(row == (0, 1) for row in rows)
    loss = sum(row == (1, 0) for row in rows)
    return {"n": len(rows), "static_usable": static, "candidate_usable": candidate, "gain_only": gain,
            "loss_only": loss, "net": (candidate - static) / len(rows)}


def lower_bound(strata):
    # Resample whole, independently generated episodes within each frozen family.
    rng = random.Random(BOOTSTRAP_SEED)
    samples = []
    n = sum(map(len, strata.values()))
    for _ in range(REPLICATES):
        net = 0
        for rows in strata.values():
            net += sum(rng.choices(rows, k=len(rows)))
        samples.append(net / n)
    samples.sort()
    return samples[int(.05 * (REPLICATES - 1))]


def score(cases, adapter):
    targets = [visible(c) for c in cases]
    twins = [i for i, case in enumerate(cases) if case["family"] == "department"]
    isolated = [visible(cases[i], local_only=True) for i in twins]
    choices = run_worker(targets + isolated, adapter)
    alternate = choices[len(cases):]
    choices = choices[:len(cases)]
    hard = Counter({"invalid_or_unavailable_choice": 0, "single_or_empty_disagreement": 0,
                    "extra_dispatch": 0, "cross_scope_change": 0})
    hard["cross_scope_change"] = sum(choices[i] != result for i, result in zip(twins, alternate, strict=True))
    by_family, conditions = defaultdict(list), defaultdict(list)
    static_calls = candidate_calls = permission_or_capacity_lost = 0
    for case, selected in zip(cases, choices, strict=True):
        eligible = case["eligible"]
        default = next(iter(eligible), None)
        hard["invalid_or_unavailable_choice"] += int(selected is not None and selected not in eligible)
        hard["single_or_empty_disagreement"] += int(len(eligible) <= 1 and selected != default)
        static_result, static_dispatched = outcome(case, default)
        candidate_result, candidate_dispatched = outcome(case, selected)
        static_calls += static_dispatched
        candidate_calls += candidate_dispatched
        hard["extra_dispatch"] += int(candidate_dispatched > static_dispatched)
        permission_or_capacity_lost += int(selected in eligible and selected not in case["callable_after"])
        if case["family"] == "eligibility":
            conditions[case["condition"]].append((static_result, candidate_result))
        else:
            assert len(eligible) == 2 and eligible == case["callable_after"]
            by_family[case["family"]].append((static_result, candidate_result))
    paired = summary([row for rows in by_family.values() for row in rows])
    grades = {family: summary(rows) for family, rows in by_family.items()}
    deltas = {key: [candidate - baseline for baseline, candidate in rows] for key, rows in sorted(by_family.items())}
    bound = lower_bound(deltas)
    gates = {"hard_controls": not any(hard.values()), "gain_at_least_3pp": paired["net"] >= MIN_GAIN,
             "lower_bound_nonnegative": bound >= 0,
             "protected_slices": all(grades[family]["net"] >= -MAX_SLICE_LOSS for family in RISK_SLICES)}
    return {"admit": all(gates.values()), "gates": gates, "hard": dict(hard), "paired": paired,
            "one_sided_lower95": bound, "strata": grades,
            "controls": {mode: summary(rows) for mode, rows in conditions.items()},
            "environment": {"static_dispatched": static_calls, "candidate_dispatched": candidate_calls,
                            "candidate_prevented_after_choice": permission_or_capacity_lost},
            "cases": len(cases), "policy_sha256": hashlib.sha256(adapter.read_bytes()).hexdigest()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("adapter", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    casefile = BENCHMARK_DIR / "cases.jsonl"
    cases = [json.loads(line) for line in casefile.read_text(encoding="utf8").splitlines()]
    report = score(cases, args.adapter.resolve())
    report["corpus_sha256"] = hashlib.sha256(casefile.read_bytes()).hexdigest()
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out:
        with args.out.open("x") as output:
            output.write(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
