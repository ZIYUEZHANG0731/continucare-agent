"""Summarize the sealed model predictions and measure the matched training data."""

import argparse
import hashlib
import json
from pathlib import Path

from assess import summarize
from ward_contract import (
    HERE,
    MAX_TRAIN_TOKENS,
    SEED,
    canonical,
    checked_cases,
    digest,
    grade,
    label,
    parse,
    read_jsonl,
    write_json,
)

SPLIT = Path(__file__).with_name("heldout-r8.jsonl")
SPLIT_HASH = "d98c0b105629af84306cc95cba6f521ae62aa91e871721d789f70c0ab2a058c1"
ARMS = ("base", "original", "repeated", "augmented")


def training_exposure(path, tokenizer):
    from mlx_lm.tuner.datasets import CacheDataset, ChatDataset
    from mlx_lm.tuner.trainer import iterate_batches

    rows = read_jsonl(path)
    order = []

    class ObservedRows(CacheDataset):
        def __getitem__(self, index):
            order.append(index)
            return super().__getitem__(index)

    dataset = ChatDataset(rows, tokenizer, mask_prompt=True)
    prefix_tokens = target_tokens = 0
    for row in rows:
        tokens, offset = dataset.process(row)
        prefix_tokens += offset
        target_tokens += len(tokens) - offset
    batches = iterate_batches(ObservedRows(dataset), 1, MAX_TRAIN_TOKENS, loop=True, seed=SEED)
    for _ in range(120):
        next(batches)
    return {
        "train_sha256": digest(path),
        "rows": len(rows),
        "unique_utterances": len({row["messages"][1]["content"] for row in rows}),
        "prefix_tokens_one_pass": prefix_tokens,
        "target_tokens_one_pass": target_tokens,
        "seeded_120_step_batch_index_replay_sha256": hashlib.sha256(bytes(order)).hexdigest(),
    }


def report(args):
    from mlx_lm.utils import load_tokenizer

    if digest(SPLIT) != SPLIT_HASH:
        raise ValueError("The sealed split differs.")
    cases = checked_cases(SPLIT)
    utterances = {canonical(row["utterance"]) for row in cases}
    source_rows = [row for name in ("train", "validation", "candidates")
                   for row in checked_cases(HERE / f"{name}.jsonl")]
    overlap = len(utterances & {canonical(row["utterance"]) for row in source_rows})
    tokenizer = load_tokenizer(args.model, tokenizer_config_extra={"trust_remote_code": False})
    exposure = {arm: training_exposure(getattr(args, arm) / "train.jsonl", tokenizer) for arm in ARMS[1:]}
    replay_key = "seeded_120_step_batch_index_replay_sha256"
    if exposure["repeated"][replay_key] != exposure["augmented"][replay_key]:
        raise ValueError("The matched arms have different batch-index replays.")
    predictions = {case["id"]: {"id": case["id"], "expected": label(case), "arms": {}} for case in cases}
    arms = {}
    expected_model = digest(args.model / "json-target-manifest.json")
    expected_prompt = digest(HERE / "prompt.txt")
    decode = None
    for arm in ARMS:
        scored = json.loads((args.scores / f"{arm}.json").read_text(encoding="utf-8"))
        if (scored["arm"], scored["split_sha256"]) != (arm, SPLIT_HASH):
            raise ValueError(f"Unexpected score input for {arm}.")
        if (scored["model_manifest_sha256"], scored["prompt_sha256"]) != (expected_model, expected_prompt):
            raise ValueError(f"Model or prompt mismatch for {arm}.")
        if decode is None:
            decode = scored["decode"]
        if scored["decode"] != decode:
            raise ValueError(f"Decoding settings differ for {arm}.")
        for case, outcome in zip(cases, scored["outcomes"], strict=True):
            actual = parse(outcome["raw"])
            exact, partial, missing, extra = grade(case, actual)
            misrouted = case["family"] == "abstain" and actual is not None and actual["family"] != "abstain"
            if (case["id"], label(case), actual, exact, partial, missing, extra, misrouted) != (
                outcome["id"], outcome["expected"], outcome["actual"], outcome["exact"], outcome["partial"],
                outcome["missing"], outcome["extra"], outcome["false_routed_abstain"]
            ):
                raise ValueError(f"Score mismatch for {arm}, {case['id']}.")
            predictions[case["id"]]["arms"][arm] = actual
        metrics = summarize(scored["outcomes"])
        if metrics != scored["metrics"]:
            raise ValueError(f"Aggregate metrics differ from the individual outcomes in {arm}.")
        arms[arm] = {
            "adapter_sha256": scored["adapter_sha256"],
            **{key: value for key, value in scored["metrics"].items() if key != "elapsed_ms"},
        }
    names = {(True, True): "both_correct", (True, False): "repeated_only",
             (False, True): "augmented_only", (False, False): "neither_correct"}
    paired = dict.fromkeys(("both_correct", "augmented_only", "repeated_only", "neither_correct"), 0)
    for row in predictions.values():
        matched = row["arms"]["repeated"] == row["expected"]
        expanded = row["arms"]["augmented"] == row["expected"]
        key = names[matched, expanded]
        paired[key] += 1
    return {
        "split_sha256": SPLIT_HASH,
        "cases": len(cases),
        "canonical_utterance_overlap_with_train_validation_all_candidates": overlap,
        "exposure": exposure,
        "model_manifest_sha256": expected_model,
        "prompt_sha256": expected_prompt,
        "decode": decode,
        "arms": arms,
        "paired_repeated_vs_augmented": paired,
        "predictions": list(predictions.values()),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("model", "scores", "original", "repeated", "augmented", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    options = parser.parse_args()
    write_json(options.output, report(options))
