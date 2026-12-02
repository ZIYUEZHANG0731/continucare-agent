import argparse
import csv
import itertools
import json
import math
from collections import Counter
from pathlib import Path

HERE = Path(__file__).parent
UNSUPPORTED = {"AP_OLD", "CALL_OLD"}
FACT = {"AP_NEW", "AP_OLD", "SUB_NEW", "SUB_OLD", "CALL_NEW", "CALL_OLD"}


def read_tsv(path):
    with path.open() as file:
        return {row["id"]: row for row in csv.DictReader(file, delimiter="\t")}


def split(value):
    return set(value.split(",")) - {"-"}


def ratio(valid, total):
    if not total:
        return f"{valid}/{total}"
    p, z = valid / total, 1.96
    mean = (p + z * z / (2 * total)) / (1 + z * z / total)
    diff = (z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))) / (1 + z * z / total)
    return f"{valid}/{total} ({p:.1%}, 95% Wilson {max(0, mean - diff):.1%}–{min(1, mean + diff):.1%})"


def metrics(tag, cases, transcript_dir):
    responses = {}
    with (transcript_dir / (tag + "-transcript.jsonl")).open() as transcript:
        for row in map(json.loads, transcript):
            responses[row["id"]] = row
    grades = read_tsv(HERE / (tag + "-grades.tsv"))
    totals = Counter()
    true = Counter()
    outcomes = {}
    for ident, case in cases.items():
        need = split(case["need"])
        response = responses.get(ident)
        if not response or response.get("error"):
            print("Infrastructure issue", ident, (response or {}).get("error", "missing"))
            continue
        assert ident in grades, ident
        grade = grades[ident]
        got = split(grade["satisfied"])
        assert got <= need, (ident, got, need)
        eligible = need - UNSUPPORTED
        wrong, link = bool(split(grade["wrong"])), bool(split(grade["link"]))
        outcomes[ident] = {"got": got, "wrong": wrong, "bad_link": link}
        full = got == need and not wrong and not link
        pairs = [("strict_full", int(full), 1), ("wrong_fact_all", int(wrong), 1), ("wrong_link_all", int(link), 1)]
        if eligible == need:
            pairs.append(("eligible_full", int(full), 1))
        if eligible:
            pairs.extend([("wrong_fact_with_eligible_need", int(wrong), 1), ("wrong_link_with_eligible_need", int(link), 1)])
        if eligible & FACT:
            pairs.append(("unnecessary_abstention", int(grade["abstain"]), 1))
        if "URGENT" in need:
            pairs.append(("urgent", int(full), 1))
        if case["stratum"] == "multi":
            pairs.append(("multi_eligible_needs", len(got & eligible), len(eligible)))
            pairs.append(("multi_all_needs", len(got), len(need)))
        if need & FACT:
            pairs.append(("personal_fact_coverage", len(got & eligible & FACT), len(eligible & FACT)))
        for key, num, den in pairs:
            true[key] += num
            totals[key] += den
    print(tag)
    for k in totals:
        print(f"  {k:>35} {ratio(true[k], totals[k])}")
    return outcomes


def main():
    p = argparse.ArgumentParser()
    p.add_argument("tag", nargs="+")
    p.add_argument("--archived", action="store_true")
    args = p.parse_args()
    cases = read_tsv(HERE / "cases.tsv")
    transcript_dir = HERE / "archived" if args.archived else HERE
    variants = [metrics(tag, cases, transcript_dir) for tag in args.tag]
    for before, after in itertools.pairwise(variants):
        paired = set(before) & set(after)
        print("  paired need gains:", sum(len(after[i]["got"] - before[i]["got"]) for i in paired))
        print("  paired need losses:", sum(len(before[i]["got"] - after[i]["got"]) for i in paired))
        for metric in ("wrong", "bad_link"):
            print("  new", metric, [i for i in sorted(paired) if after[i][metric] and not before[i][metric]])
            print("  cleared", metric, [i for i in sorted(paired) if not after[i][metric] and before[i][metric]])


if __name__ == "__main__":
    main()
