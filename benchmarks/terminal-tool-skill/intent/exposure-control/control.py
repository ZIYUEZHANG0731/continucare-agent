"""Repeat source templates at the same row positions as reviewed paraphrases."""

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace

from json_target import score, train
from ward_contract import (
    HERE,
    checked_cases,
    digest,
    label,
    read_jsonl,
    training_messages,
    write_json,
    write_jsonl,
)


def prepare(augmented, output):
    manifest = json.loads((augmented / "data-manifest.json").read_text())
    originals = {row["id"]: row for row in checked_cases(HERE / "train.jsonl")}
    candidates = {row["id"]: row for row in checked_cases(HERE / "candidates.jsonl")}
    accepted = {row["id"] for row in read_jsonl(HERE / "independent-review.jsonl") if row["decision"] == "accept"}
    order = manifest["training_case_ids"]
    valid = read_jsonl(augmented / "valid.jsonl")
    if (manifest["arm"] != "augmented" or order != [*originals, *(k for k in candidates if k in accepted)]
            or len(order) != 99 or len(accepted) != 51
            or valid != [training_messages(row) for row in checked_cases(HERE / "validation.jsonl")]):
        raise ValueError("Expected the frozen 99-row augmented training arm and the same validation set.")
    repeated = []
    for key, actual in zip(order, read_jsonl(augmented / "train.jsonl"), strict=True):
        example = originals[key] if key in originals else candidates[key]
        source = originals[example.get("source_id", key)]
        if actual != training_messages(example) or label(example) != label(source):
            raise ValueError(f"Unexpected row or label in the augmented arm: {key}")
        repeated.append(training_messages(source))
    output.mkdir(parents=True, exist_ok=False)
    write_jsonl(output / "train.jsonl", repeated)
    write_jsonl(output / "valid.jsonl", valid)
    write_json(output / "data-manifest.json", {
        "arm": "repeated", "training_rows": len(order), "distinct_original_requests": len(originals),
        "row_order_source_sha256": digest(augmented / "data-manifest.json"),
        "training_sha256": digest(output / "train.jsonl"),
        "trainer_validation_sha256": digest(output / "valid.jsonl"),
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    build = actions.add_parser("train")
    build.add_argument("--augmented-data", type=Path, required=True)
    build.add_argument("--model", type=Path, required=True)
    build.add_argument("--work", type=Path, required=True)
    assess = actions.add_parser("score")
    assess.add_argument("--model", type=Path, required=True)
    assess.add_argument("--split", type=Path, required=True)
    assess.add_argument("--expected-split-sha256", required=True)
    assess.add_argument("--arm", choices=("base", "original", "repeated", "augmented"), required=True)
    assess.add_argument("--adapter", type=Path)
    assess.add_argument("--expected-adapter-sha256")
    assess.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
    if args.action == "train":
        data = args.work / "data"
        prepare(args.augmented_data, data)
        train(SimpleNamespace(model=args.model, data=data, output=args.work / "training", arm="repeated"))
    else:
        score(args)


if __name__ == "__main__":
    main()
