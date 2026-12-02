"""Check the masked-token boundary and run pinned MLX-LM on local Metal."""

import argparse
import json
import os
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path

from ward_contract import HERE, MAX_TRAIN_TOKENS, digest, read_jsonl, verify_model, write_json


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", choices=("smoke", "original", "augmented"), required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reduced-budget", action="store_true")
    args = parser.parse_args()

    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
    verify_model(args.model)
    manifests = {k: digest(args.data / name) for k, name in (("train", "train.jsonl"), ("valid", "valid.jsonl"))}
    data_manifest = json.loads((args.data / "data-manifest.json").read_text(encoding="utf-8"))
    source_arm = "original" if args.run == "smoke" else args.run
    if (data_manifest["arm"], data_manifest["training_sha256"], data_manifest["trainer_validation_sha256"]) != (
        source_arm, manifests["train"], manifests["valid"],
    ):
        raise ValueError("Data manifest does not match the requested arm and released dataset.")
    import mlx.core as mx
    from mlx_lm.tuner.datasets import ChatDataset
    from mlx_lm.utils import load_tokenizer

    if not mx.metal.is_available() or mx.default_device() != mx.gpu:
        raise RuntimeError("This experiment requires the local Metal GPU.")
    if version("mlx") != "0.32.5" or version("mlx-lm") != "0.32.2":
        raise RuntimeError("The locked MLX / MLX-LM versions are required.")
    tokenizer = load_tokenizer(args.model, tokenizer_config_extra={"trust_remote_code": False})
    lengths = []
    target_lengths = []
    for file in ("train.jsonl", "valid.jsonl"):
        rows = read_jsonl(args.data / file)
        dataset = ChatDataset(rows, tokenizer, chat_key="messages", mask_prompt=True)
        for row in rows:
            tokens, offset = dataset.process(row)
            prompt = tokenizer.apply_chat_template(row["messages"][:-1], add_generation_prompt=True, return_dict=False)
            if offset != len(prompt) or tokens[:offset] != prompt or not 0 < offset < len(tokens) <= MAX_TRAIN_TOKENS:
                raise RuntimeError("A sample exceeds the budget or fails the masked chat-template boundary.")
            lengths.append(len(tokens))
            target_lengths.append(len(tokens) - offset)

    args.output.mkdir(parents=True, exist_ok=False)
    adapter = args.output / "adapter"
    command = [
        sys.executable, "-u", "-m", "mlx_lm", "lora", "--train", "--mask-prompt",
        "--model", str(args.model.resolve()), "--data", str(args.data.resolve()),
        "--adapter-path", str(adapter.resolve()), "-c", str(HERE / "training.yaml"),
    ]
    budget = 120
    if args.run == "smoke":
        budget = 12
        command.extend(["--iters", "12", "--steps-per-report", "2", "--steps-per-eval", "12", "--save-every", "12"])
    elif args.reduced_budget:
        budget = 60
        command.extend(["--iters", "60", "--steps-per-eval", "60", "--save-every", "60"])
    write_json(args.output / "run-inputs.json", {
        "run": args.run, "optimizer_steps": budget, "device": mx.device_info(),
        "mlx": version("mlx"), "mlx_lm": version("mlx-lm"),
        "train_config_sha256": digest(HERE / "training.yaml"),
        "prompt_masking": {"verified_rows": len(lengths), "max_sequence_tokens": max(lengths),
                           "min_target_tokens": min(target_lengths), "max_target_tokens": max(target_lengths)},
        "data": manifests, "masked_prompt": True,
    })
    t0 = time.perf_counter()
    with (args.output / "train.log").open("x", encoding="utf-8") as log:
        proc = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False)
    duration = round(time.perf_counter() - t0, 3)
    adapter_file = adapter / "adapters.safetensors"
    write_json(args.output / "run-result.json", {
        "exit_code": proc.returncode, "wall_seconds": duration,
        "adapter_sha256": digest(adapter_file) if adapter_file.is_file() else None,
    })
    print(f"{args.run}: exit={proc.returncode}, wall_seconds={duration:.3f}", flush=True)
    if proc.returncode:
        raise SystemExit(proc.returncode)
    if not adapter_file.is_file():
        raise RuntimeError("The requested training completed without an adapter file.")


if __name__ == "__main__":
    main()
