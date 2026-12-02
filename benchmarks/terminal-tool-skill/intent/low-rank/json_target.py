"""Re-run the same local experiment with a verified JSON-plus-EOS target."""

import argparse
import json
import os
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path

from assess import summarize
from ward_contract import (
    HERE,
    MAX_RESPONSE_TOKENS,
    MAX_TRAIN_TOKENS,
    SEED,
    checked_cases,
    digest,
    grade,
    label,
    messages,
    parse,
    read_jsonl,
    verify_model,
    write_json,
)

TEMPLATE = HERE / "json-target-template.jinja"
END = "<|im_end|>"
CHANGED_ASSETS = {"chat_template.jinja", "tokenizer_config.json"}


def asset_names():
    return [line.split("  ", 1)[1] for line in (HERE / "model.sha256").read_text().splitlines()]


def derived_config(original):
    config = json.loads((original / "tokenizer_config.json").read_text(encoding="utf-8"))
    config["chat_template"] = TEMPLATE.read_text(encoding="utf-8")
    return config


def derive_model(original, output):
    original = original.resolve()
    verify_model(original)
    output.mkdir(parents=True, exist_ok=False)
    for name in asset_names():
        if name not in CHANGED_ASSETS:
            (output / name).symlink_to(original / name)
    (output / "chat_template.jinja").write_bytes(TEMPLATE.read_bytes())
    write_json(output / "tokenizer_config.json", derived_config(original))
    write_json(output / "json-target-manifest.json", {
        "base_assets_sha256": digest(HERE / "model.sha256"),
        "template_sha256": digest(TEMPLATE),
        "derived_tokenizer_sha256": digest(output / "tokenizer_config.json"),
    })


def verify_derived(path):
    original = (path / "model.safetensors").resolve(strict=True).parent
    verify_model(original)
    for name in asset_names():
        if name not in CHANGED_ASSETS and (path / name).resolve(strict=True) != original / name:
            raise ValueError(f"Unexpected derived asset: {name}")
    if digest(path / "chat_template.jinja") != digest(TEMPLATE):
        raise ValueError("Derived chat template does not match the preregistered template.")
    config_path = path / "tokenizer_config.json"
    if json.loads(config_path.read_text(encoding="utf-8")) != derived_config(original):
        raise ValueError("Derived tokenizer configuration differs outside the controlled template change.")
    manifest = json.loads((path / "json-target-manifest.json").read_text(encoding="utf-8"))
    if manifest != {"base_assets_sha256": digest(HERE / "model.sha256"), "template_sha256": digest(TEMPLATE),
                    "derived_tokenizer_sha256": digest(config_path)}:
        raise ValueError("Derived asset manifest mismatch.")
    return original


def preflight(original, derived, data):
    from mlx_lm.tuner.datasets import ChatDataset
    from mlx_lm.utils import load_tokenizer

    options = {"trust_remote_code": False}
    stock = load_tokenizer(original, tokenizer_config_extra=options)
    tokenizer = load_tokenizer(derived, tokenizer_config_extra=options)
    sequences, targets = [], []
    end_id = tokenizer.convert_tokens_to_ids(END)
    if end_id != tokenizer.eos_token_id:
        raise ValueError("The verified final token is not the designated EOS.")
    for name in ("train.jsonl", "valid.jsonl"):
        rows = read_jsonl(data / name)
        dataset = ChatDataset(rows, tokenizer, chat_key="messages", mask_prompt=True)
        for row in rows:
            dialog = row["messages"]
            if [event["role"] for event in dialog] != ["system", "user", "assistant"]:
                raise ValueError("Expected a single supervised round.")
            tokens, offset = dataset.process(row)
            prompt = tokenizer.apply_chat_template(dialog[:-1], add_generation_prompt=True, return_dict=False)
            previous = stock.apply_chat_template(dialog[:-1], add_generation_prompt=True, return_dict=False)
            target = tokens[offset:]
            if (offset != len(prompt) or tokens[:offset] != prompt or prompt != previous
                    or not 0 < offset < len(tokens) <= MAX_TRAIN_TOKENS or target[-1] != end_id
                    or target.count(end_id) != 1
                    or tokenizer.decode(target, skip_special_tokens=False) != dialog[-1]["content"] + END
                    or parse(dialog[-1]["content"]) is None):
                raise ValueError("Masked target is not exactly JSON plus one EOS or inference prefix differs.")
            sequences.append(len(tokens))
            targets.append(len(target))
    return {"rows": len(targets), "max_sequence_tokens": max(sequences), "min_target_tokens": min(targets),
            "max_target_tokens": max(targets), "end_of_sequence_id": end_id, "same_input_prefix": True,
            "exact_json_and_eos": True}


def check_runtime():
    import mlx.core as mx

    if (not mx.metal.is_available() or mx.default_device() != mx.gpu
            or version("mlx") != "0.32.5" or version("mlx-lm") != "0.32.2"):
        raise RuntimeError("This experiment requires the pinned local MLX runtime on Metal.")
    return mx


def train(args):
    original = verify_derived(args.model)
    length_check = preflight(original, args.model, args.data)
    hashes = {name: digest(args.data / name) for name in ("train.jsonl", "valid.jsonl")}
    manifest = json.loads((args.data / "data-manifest.json").read_text(encoding="utf-8"))
    if (manifest["arm"], manifest["training_sha256"], manifest["trainer_validation_sha256"]) != (
        args.arm, hashes["train.jsonl"], hashes["valid.jsonl"],
    ):
        raise ValueError("The frozen data manifest differs from the requested arm.")
    mx = check_runtime()
    args.output.mkdir(parents=True, exist_ok=False)
    adapter = args.output / "adapter"
    command = [
        sys.executable, "-u", "-m", "mlx_lm", "lora", "--train", "--mask-prompt",
        "--model", str(args.model.resolve()), "--data", str(args.data.resolve()), "--adapter-path",
        str(adapter.resolve()), "-c", str(HERE / "training.yaml"),
    ]
    write_json(args.output / "run-inputs.json", {
        "arm": args.arm, "optimizer_steps": 120, "preflight": length_check, "device": mx.device_info(),
        "mlx": version("mlx"), "mlx_lm": version("mlx-lm"), "data": hashes,
        "derived_model_manifest_sha256": digest(args.model / "json-target-manifest.json"),
        "training_config_sha256": digest(HERE / "training.yaml"),
    })
    started = time.perf_counter()
    with (args.output / "train.log").open("x", encoding="utf-8") as log:
        process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False)
    seconds = round(time.perf_counter() - started, 3)
    product = adapter / "adapters.safetensors"
    write_json(args.output / "run-result.json", {"exit_code": process.returncode, "wall_seconds": seconds,
                                                "adapter_sha256": digest(product) if product.is_file() else None})
    print(f"JSON target {args.arm}: exit={process.returncode} wall_seconds={seconds:.3f}")
    if process.returncode or not product.is_file():
        raise SystemExit(process.returncode or 1)


def score(args):
    if (args.arm != "base") != bool(args.adapter):
        raise ValueError("The baseline is untrained and candidates require an adapter.")
    split_hash = digest(args.split)
    adapter_hash = digest(args.adapter / "adapters.safetensors") if args.adapter else None
    if (args.expected_split_sha256 and split_hash != args.expected_split_sha256
            or args.expected_adapter_sha256 and adapter_hash != args.expected_adapter_sha256):
        raise ValueError("The sealed evaluation split or frozen adapter differs.")
    verify_derived(args.model)
    mx = check_runtime()
    from mlx_lm import load, stream_generate
    from mlx_lm.sample_utils import make_sampler

    mx.random.seed(SEED)
    model, tokenizer = load(str(args.model), adapter_path=str(args.adapter) if args.adapter else None,
                            tokenizer_config={"trust_remote_code": False})
    sampler = make_sampler(temp=0.0)
    outcomes = []
    for case in checked_cases(args.split):
        prefix = tokenizer.apply_chat_template(messages(case), add_generation_prompt=True, return_dict=False)
        start = time.perf_counter()
        fragments = []
        for piece in stream_generate(model, tokenizer, prompt=prefix, max_tokens=MAX_RESPONSE_TOKENS, sampler=sampler):
            fragments.append(piece.text)
        elapsed_ms = (time.perf_counter() - start) * 1000
        raw = "".join(fragments)
        actual = parse(raw)
        exact, partial, missing, extra = grade(case, actual)
        outcomes.append({
            "id": case["id"], "expected": label(case), "raw": raw, "actual": actual,
            "exact": exact, "partial": partial, "missing": missing, "extra": extra,
            "false_routed_abstain": case["family"] == "abstain" and actual is not None and actual["family"] != "abstain",
            "elapsed_ms": round(elapsed_ms, 3), "prompt_tokens": piece.prompt_tokens,
            "generation_tokens": piece.generation_tokens, "finish_reason": piece.finish_reason,
        })
    result = {
        "arm": args.arm, "order": "natural", "split_sha256": split_hash, "adapter_sha256": adapter_hash,
        "prompt_sha256": digest(HERE / "prompt.txt"),
        "model_manifest_sha256": digest(args.model / "json-target-manifest.json"),
        "mlx": version("mlx"), "mlx_lm": version("mlx-lm"), "device": mx.device_info()["device_name"],
        "decode": {"temperature": 0, "max_new_tokens": MAX_RESPONSE_TOKENS, "seed": SEED},
        "metrics": summarize(outcomes), "outcomes": outcomes,
    }
    write_json(args.output, result)
    print(f"JSON target {args.arm}: {result['metrics']['strict_correct']}/{len(outcomes)}")


def main():
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    build = sub.add_parser("derive")
    build.add_argument("--base", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    check = sub.add_parser("check-targets")
    run = sub.add_parser("train")
    evaluate = sub.add_parser("score")
    for part in (check, run, evaluate):
        part.add_argument("--model", type=Path, required=True)
        part.add_argument("--output", type=Path, required=True)
    for part in (check, run):
        part.add_argument("--data", type=Path, required=True)
    run.add_argument("--arm", choices=("original", "augmented"), required=True)
    evaluate.add_argument("--arm", choices=("base", "original", "augmented"), required=True)
    evaluate.add_argument("--split", type=Path, required=True)
    evaluate.add_argument("--adapter", type=Path)
    evaluate.add_argument("--expected-split-sha256")
    evaluate.add_argument("--expected-adapter-sha256")
    args = parser.parse_args()
    if args.mode == "derive":
        derive_model(args.base, args.output)
    elif args.mode == "check-targets":
        result = preflight(verify_derived(args.model), args.model, args.data)
        write_json(args.output, result)
        print(result)
    elif args.mode == "train":
        train(args)
    else:
        score(args)


if __name__ == "__main__":
    main()
