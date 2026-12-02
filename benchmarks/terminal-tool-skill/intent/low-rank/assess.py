"""Score a fixed synthetic split on a local arm using greedy MLX generation."""

import argparse
import math
import os
import statistics
import time
from collections import Counter
from importlib.metadata import version
from pathlib import Path

from ward_contract import (
    FIELDS,
    HERE,
    MAX_RESPONSE_TOKENS,
    SEED,
    checked_cases,
    digest,
    grade,
    label,
    messages,
    parse,
    verify_model,
    write_json,
)


def summarize(outcomes):
    groups = {family: [row for row in outcomes if row["expected"]["family"] == family] for family in FIELDS}
    elapsed = sorted(row["elapsed_ms"] for row in outcomes)
    return {
        "cases": len(outcomes),
        "strict_correct": sum(row["exact"] for row in outcomes),
        "partial_score_mean": round(statistics.mean(row["partial"] for row in outcomes), 6),
        "by_family": {family: {"cases": len(rows), "strict_correct": sum(row["exact"] for row in rows)}
                      for family, rows in groups.items()},
        "invalid": sum(row["actual"] is None for row in outcomes),
        "false_routed_abstain": sum(row["false_routed_abstain"] for row in outcomes),
        "missing_fields_correct_family": sum(len(row["missing"]) for row in outcomes),
        "extra_fields_correct_family": sum(len(row["extra"]) for row in outcomes),
        "finish_reasons": dict(Counter(row["finish_reason"] for row in outcomes)),
        "elapsed_ms": {"total": round(sum(elapsed), 1), "median": round(statistics.median(elapsed), 1),
                       "p95": round(elapsed[math.ceil(0.95 * len(elapsed)) - 1], 1)},
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--arm", choices=("base", "original", "augmented"), required=True)
    parser.add_argument("--split", type=Path, required=True)
    parser.add_argument("--expected-split-sha256")
    parser.add_argument("--expected-adapter-sha256")
    parser.add_argument("--order", choices=("natural", "reverse"), default="natural")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if (args.arm != "base") != bool(args.adapter):
        parser.error("Only a trained arm has an adapter directory.")
    split_hash = digest(args.split)
    adapter_hash = digest(args.adapter / "adapters.safetensors") if args.adapter else None
    if args.expected_split_sha256 and split_hash != args.expected_split_sha256:
        raise ValueError("Evaluation data does not match the sealed split.")
    if args.expected_adapter_sha256 and adapter_hash != args.expected_adapter_sha256:
        raise ValueError("Adapter weights do not match the frozen selection.")
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
    verify_model(args.model)
    from mlx_lm import load, stream_generate
    from mlx_lm.sample_utils import make_sampler
    import mlx.core as mx

    if not mx.metal.is_available() or mx.default_device() != mx.gpu:
        raise RuntimeError("This experiment requires the local Metal GPU.")
    if version("mlx") != "0.32.5" or version("mlx-lm") != "0.32.2":
        raise RuntimeError("The locked MLX / MLX-LM versions are required.")
    rows = checked_cases(args.split)
    if args.order == "reverse":
        rows.reverse()
    mx.random.seed(SEED)
    model, tokenizer = load(str(args.model), adapter_path=str(args.adapter) if args.adapter else None,
                            tokenizer_config={"trust_remote_code": False})
    sampler = make_sampler(temp=0.0)
    outcomes = []
    for case in rows:
        prompt = tokenizer.apply_chat_template(messages(case), add_generation_prompt=True, return_dict=False)
        t0 = time.perf_counter()
        fragments = []
        for reply in stream_generate(model, tokenizer, prompt=prompt, max_tokens=MAX_RESPONSE_TOKENS, sampler=sampler):
            fragments.append(reply.text)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        raw = "".join(fragments)
        actual = parse(raw)
        exact, partial, missing, extra = grade(case, actual)
        outcomes.append({
            "id": case["id"], "expected": label(case), "actual": actual, "raw": raw,
            "exact": exact, "partial": partial, "missing": missing, "extra": extra,
            "false_routed_abstain": case["family"] == "abstain" and actual is not None and actual["family"] != "abstain",
            "prompt_tokens": reply.prompt_tokens, "generation_tokens": reply.generation_tokens,
            "finish_reason": reply.finish_reason, "elapsed_ms": round(elapsed_ms, 3),
        })
    report = {
        "arm": args.arm, "order": args.order, "split_sha256": split_hash,
        "prompt_sha256": digest(HERE / "prompt.txt"),
        "model_manifest_sha256": digest(HERE / "model.sha256"),
        "adapter_sha256": adapter_hash,
        "mlx": version("mlx"), "mlx_lm": version("mlx-lm"), "device": mx.device_info()["device_name"],
        "decode": {"temperature": 0, "max_new_tokens": MAX_RESPONSE_TOKENS, "seed": SEED},
        "metrics": summarize(outcomes), "outcomes": outcomes,
    }
    write_json(args.output, report)
    print(f"{args.arm} {report['metrics']['strict_correct']}/{len(outcomes)}")


if __name__ == "__main__":
    main()
