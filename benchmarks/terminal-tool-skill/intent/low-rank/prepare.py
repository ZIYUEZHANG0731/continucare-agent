"""Serialize frozen synthetic cases for masked chat training."""

import argparse
from collections import Counter
from pathlib import Path

from ward_contract import (
    HERE,
    canonical,
    checked_cases,
    digest,
    label,
    read_jsonl,
    training_messages,
    write_json,
    write_jsonl,
)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", choices=("original", "augmented"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--candidates", type=Path)
    parser.add_argument("--review", type=Path)
    args = parser.parse_args()

    source_path = HERE / "train.jsonl"
    validation_path = HERE / "validation.jsonl"
    original = checked_cases(source_path)
    validation = checked_cases(validation_path)
    if (len(original), len(validation)) != (48, 12):
        raise ValueError("Unexpected frozen split sizes.")
    training = list(original)
    template_by_id = {row["id"]: row for row in original if row["id"].endswith("-1")}
    provenance = {"original_sha256": digest(source_path), "validation_sha256": digest(validation_path)}
    if args.arm == "augmented":
        if not args.candidates or not args.review:
            parser.error("Augmented training requires frozen candidates and independent decisions.")
        candidates = checked_cases(args.candidates)
        review = read_jsonl(args.review)
        decisions = {}
        for decision in review:
            key = decision["id"]
            outcome = decision.get("decision")
            if key in decisions or outcome not in {"accept", "reject"}:
                raise ValueError("Every candidate requires one explicit review decision.")
            decisions[key] = outcome == "accept"
        if set(decisions) != {row["id"] for row in candidates}:
            raise ValueError("Review IDs do not match the frozen candidates.")
        known_phrasings = {canonical(row["utterance"]) for row in original + validation}
        for row in candidates:
            source = template_by_id.get(row["source_id"])
            if not source or source["utterance"] != row["source_utterance"] or label(row) != label(source):
                raise ValueError(f"Unexpected source or label for {row['id']}")
            if not decisions[row["id"]]:
                continue
            cleaned = canonical(row["utterance"])
            if cleaned in known_phrasings:
                raise ValueError(f"Accepted candidate collides with a frozen example: {row['id']}")
            known_phrasings.add(cleaned)
            training.append(row)
        if len(training) == len(original):
            raise ValueError("Review did not accept any new cases.")
        provenance.update({"candidate_sha256": digest(args.candidates), "review_sha256": digest(args.review)})
    elif args.candidates or args.review:
        parser.error("The original arm accepts only frozen source training data.")

    args.output.mkdir(parents=True, exist_ok=False)
    write_jsonl(args.output / "train.jsonl", (training_messages(row) for row in training))
    write_jsonl(args.output / "valid.jsonl", (training_messages(row) for row in validation))
    write_json(args.output / "data-manifest.json", {
        "arm": args.arm, **provenance,
        "training_sha256": digest(args.output / "train.jsonl"),
        "trainer_validation_sha256": digest(args.output / "valid.jsonl"),
        "training_rows": len(training),
        "new_rows": len(training) - len(original),
        "family_counts": dict(Counter(row["family"] for row in training)),
        "training_case_ids": [row["id"] for row in training],
    })


if __name__ == "__main__":
    main()
