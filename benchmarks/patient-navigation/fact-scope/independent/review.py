import argparse
import csv
import json
from pathlib import Path

HERE = Path(__file__).parent


def redact_echo(row, previous, question):
    groups = row["last"]["render"]["text"].splitlines()
    filtered = [line.strip() for line in groups if line.strip()
                and line.strip() not in {previous, question}]
    return " | ".join(filtered)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("tags", nargs="+")
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=60)
    parser.add_argument("--show-equal", action="store_true")
    args = parser.parse_args()
    cases = {row["id"]: row for row in csv.DictReader((HERE / "cases.tsv").open(), delimiter="\t")}
    versions = {tag: {row["id"]: row for row in map(json.loads, (HERE / (tag + "-transcript.jsonl")).open())}
                for tag in args.tags}
    for ident, case in cases.items():
        if int(ident) not in range(args.start, args.end + 1):
            continue
        observations = []
        for tag, rows in versions.items():
            row = rows.get(ident)
            if row is None or row.get("error"):
                observations.append((tag, (row or {}).get("error", "pending")))
                continue
            text = redact_echo(row, case["previous_turn"], case["evaluated_turn"])
            links = ", ".join(link["text"] + (f' {link["href"]}' if link["href"] else "")
                              for link in row["last"]["render"]["links"])
            click = ", ".join(x.get("focus") or x.get("observation", "") for x in row["last"]["clicks"])
            observations.append((tag, text + (f" [Controls: {links}]" if links else "") +
                                 (f" [Focus: {click}]" if click else "")))
        if len(observations) > 1 and not args.show_equal and len({val for _, val in observations}) == 1:
            continue
        print(ident, case["stratum"], case["need"])
        last = None
        for tag, outcome in observations:
            print(tag, outcome if outcome != last else "same as preceding")
            last = outcome


if __name__ == "__main__":
    main()
