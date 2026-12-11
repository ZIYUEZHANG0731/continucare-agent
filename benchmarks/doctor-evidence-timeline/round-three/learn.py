"""Learn source cues only from reproducible synthetic misses and verified original quotes."""

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "round-two"))
import learn_sources

from continucare_v2.clinical_rag import TOPIC_ALIASES
from continucare_v2.doctor_source_learning import (
    CANONICAL,
    describe_source,
    parse_rules,
    reviewed_source_names,
    reviewed_source_rules,
)

FEEDBACK = HERE / "feedback.json"


def features(row):
    question, metric, source = row
    shape = describe_source(question)
    if not shape or shape.metric != metric or not shape.features or source not in CANONICAL:
        raise ValueError("Expected a single readback metric, document description and verified source")
    return shape.features


def propose(corrections, transfer):
    support = defaultdict(set)
    for row in corrections:
        _, metric, kind = row
        for pair in features(row):
            support[pair].add((TOPIC_ALIASES.get(metric, metric), kind))
    rules = {}
    for pair, evidence in support.items():
        labels = {label for _, label in evidence}
        if len(labels) != 1:
            raise ValueError("Conflicting feedback for the same document cues")
        if len(evidence) >= 2:
            rules[pair] = labels.pop()
    checked = set()
    for row in transfer:
        _, metric, kind = row
        matches = features(row) & rules.keys()
        if len(matches) != 1:
            raise ValueError("Test one learned pair at a time")
        pair = matches.pop()
        if rules[pair] != kind or (TOPIC_ALIASES.get(metric, metric), kind) in support[pair]:
            raise ValueError("Transfer requires an unseen metric for this pair")
        checked.add(pair)
    if not rules or checked != rules.keys():
        raise ValueError("Every rule needs independent transfer evidence")
    return {"version": 1, "rules": [[*pair, rules[pair]] for pair in sorted(rules)]}


def fit(suite, scratch):
    misses, transfer = suite["corrections"], suite["transfer"]
    # A custom run must retain both generations of fixed negative and established-source controls.
    frozen = [json.loads(path.read_text())["controls"] for path in (learn_sources.DEFAULT_SUITE, FEEDBACK)]
    controls = list(dict.fromkeys(tuple(row) for group in (*frozen, suite["controls"]) for row in group))
    candidate = propose(misses, transfer)
    verified = [(f"查{CANONICAL[kind]}里关于{metric}的数值。", metric, kind) for _, metric, kind in misses]
    names = reviewed_source_names()
    cases = [*misses, *transfer, *controls]
    before = learn_sources.run_entry(scratch / "before.sqlite", names, cases + verified, suite["readings"])
    if not all(item["clean"] for item in before) or not all(item["pass"] for item in before[len(cases):]):
        raise ValueError("Failed control request or unverified source correction")
    if any(item["reads"] for item in before[:len(misses) + len(transfer)]):
        raise ValueError("Cannot replace an existing hospital read")
    rules = parse_rules(candidate)
    if any(rules.get(pair) != label for pair, label in reviewed_source_rules().items()):
        raise ValueError("Candidate would drop or redirect a reviewed pair")
    after = learn_sources.run_entry(scratch / "after.sqlite", names, cases, suite["readings"], rules=rules)
    # Link each rule back to its independently verified fields without publishing
    # the questions or readings in the runtime asset or the review log.
    review = []
    for pair, kind in rules.items():
        entry = {"rule": [*pair, kind]}
        for group, samples, results in (("corrections", misses, before[len(cases):]),
                                        ("transfer", transfer, after[len(misses):])):
            entry[group] = [{"case": i, "references": results[i]["references"]}
                            for i, row in enumerate(samples) if pair in features(row)]
        review.append(entry)
    report = {"accepted": all(item["pass"] for item in after), "verified": len(verified),
              "groups": {}, "review": review}
    offset = 0
    for name, rows in (("corrections", misses), ("transfer", transfer), ("controls", controls)):
        end = offset + len(rows)
        report["groups"][name] = {"total": len(rows),
                                  "before": sum(item["pass"] for item in before[offset:end]),
                                  "after": sum(item["pass"] for item in after[offset:end]),
                                  "failed": [i for i, item in enumerate(after[offset:end]) if not item["pass"]]}
        offset = end
    return candidate, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=FEEDBACK, help="Complete synthetic corrections and transfer checks")
    parser.add_argument("--output", type=Path, help="New candidate file for review. Never overwrite a release.")
    args = parser.parse_args()
    try:
        with TemporaryDirectory() as scratch:
            candidate, report = fit(json.loads(args.suite.read_text()), Path(scratch))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if not report["accepted"]:
            return 1
        if args.output:
            with args.output.open("x", encoding="utf-8") as output:
                json.dump(candidate, output, ensure_ascii=False, indent=2)
                output.write("\n")
    except (KeyError, TypeError, ValueError, OSError) as error:
        parser.exit(1, f"Candidate refused: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
