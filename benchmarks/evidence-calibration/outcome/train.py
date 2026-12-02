"""Reproduce the source-citation development sweep and evaluate its diagnostic candidate on calibration."""

import argparse
import json
from collections import Counter
from itertools import product
from pathlib import Path

from calibration import KINDS, PROTOCOL, SPLITS, generate, lower_bound, resamples
from frozen import CitationMemory


def play(split, parameters):
    results = []
    groups = PROTOCOL["independent_episodes_per_family_orientation"][SPLITS.index(split)]
    for group in range(groups):
        families = {}
        for family in PROTOCOL["families"]:
            summary = Counter()
            discovery, scored = generate(split, group, family)
            for mirror in (False, True):
                policy = CitationMemory(*parameters) if parameters else None
                for evaluate, events in ((False, discovery), (True, scored)):
                    for raw in events:
                        event = raw.oriented(mirror)
                        eligible = tuple(kind for kind, state in zip(KINDS, event.initial, strict=True)
                                         if state == "offline")
                        if not eligible:
                            continue
                        source = policy.choose("synthetic-clinic", eligible) if policy else eligible[0]
                        usable = event.potential[KINDS.index(source)] == "cited"
                        if policy:
                            policy.observe("synthetic-clinic", source, usable)
                        if evaluate and len(eligible) == 2:
                            summary["duals"] += 1
                            summary["cited"] += usable
            families[family] = summary
        results.append(families)
    return results


def compare(split, parameters, control, boot):
    rows = play(split, parameters)
    differences = {}
    for family in PROTOCOL["families"]:
        gain = sum(a[family]["cited"] - b[family]["cited"] for a, b in zip(rows, control, strict=True))
        differences[family] = gain / sum(row[family]["duals"] for row in rows)
    return {"params": parameters, "differences": differences, "lower": lower_bound(rows, control, boot)}


def train():
    baseline = play("train", None)
    boot = resamples("train", len(baseline))
    grid = product((8, 16), (4, 6), (1.28, 1.645), (12, 24))
    trials = [compare("train", params, baseline, boot) for params in grid]
    passing = [r for r in trials if r["lower"] > 0 and min(r["differences"].values()) >= -.02]

    def rank(row):
        size, minimum, confidence, freshness = row["params"]
        priority = row["lower"] if passing else min(row["differences"].values())
        return priority, row["lower"], -size, minimum, confidence, -freshness

    diagnostic = max(passing or trials, key=rank)
    baseline = play("calibration", None)
    assessment = compare("calibration", diagnostic["params"], baseline, resamples("calibration", len(baseline)))
    return {"train": trials, "passed_development": bool(passing), "chosen": diagnostic, "calibration": assessment}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    with args.output.open("x", encoding="utf-8") as report:
        report.write(json.dumps(train(), sort_keys=True, indent=2) + "\n")
