"""Replay frozen scope decisions, refit both models and optionally operate the patient UI."""

import argparse
import csv
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

LAB = Path(__file__).resolve().parent
SOURCE = "c63e6f5884d5a2941c73946c1efd0ade66ea91ab"
MODEL_DIGESTS = {
    "hybrid": "4060bd58e9ef55bbafd9dd040b0f171680aae24251f5691422a5ca5cdd67ec2d",
    "structure": "f17af9c1e170484def79832877af0ed3a12c4497a0aa993acb239fa62a0c92e8",
}
EXPECTED = {
    "discovery": {"baseline": (43, 29), "static": (72, 0), "structure": (70, 1), "hybrid": (72, 0)},
    "validation": {"baseline": (17, 14), "static": (29, 1), "structure": (27, 3), "hybrid": (29, 1)},
    "validation-v2": {"baseline": (17, 15), "static": (22, 8), "static-v2a": (29, 1), "static-v2b": (30, 1)},
}


def read_frozen():
    patches = {}
    for line in (LAB / "inputs.sha256").read_text().splitlines():
        expected, name = line.split(maxsplit=1)
        data = (LAB / name).read_bytes()
        if name.endswith(".gz"):
            data = gzip.decompress(data)
            patches[name.removeprefix("scope-").removesuffix(".patch.gz")] = data
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"Frozen input differs: {name}")
    return patches


def run_app(checkout, script, *arguments):
    subprocess.run([sys.executable, LAB / script, *arguments], cwd=checkout,
                   env={**os.environ, "PYTHONPATH": str(checkout)}, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new working directory")
    parser.add_argument("--browser", action="store_true", help="also replay three variants on the independent 60 cases")
    args = parser.parse_args()
    patches = read_frozen()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    base = out / "baseline"
    subprocess.run([sys.executable, LAB.parents[1] / "replay_checkout.py", SOURCE, base], check=True)
    for name, patch in patches.items():
        variant = out / name
        shutil.copytree(base, variant)
        if name.startswith("static-v2"):
            subprocess.run(["git", "apply", "-"], input=patches["static"], cwd=variant, check=True)
        subprocess.run(["git", "apply", "-"], input=patch, cwd=variant, check=True)
    for model, expected in MODEL_DIGESTS.items():
        saved = out / f"model-{model}.json"
        run_app(out / model, "train.py", model, LAB / "discovery.jsonl", saved)
        if hashlib.sha256(saved.read_bytes()).hexdigest() != expected:
            raise ValueError(f"Retrained weights differ: {model}")
    for cases, variants in EXPECTED.items():
        for name, expected_metrics in variants.items():
            dest = out / f"{cases}-{name}.jsonl"
            run_app(out / name, "replay.py", LAB / f"{cases}.jsonl", dest)
            rows = [json.loads(line) for line in dest.read_text().splitlines()]
            metrics = (sum(row["pass"] for row in rows), sum(row["misbound"] for row in rows))
            if metrics != expected_metrics:
                raise ValueError(f"{cases}/{name}: expected {expected_metrics}, got {metrics}; inspect {dest}")
    if args.browser:
        for name in ("baseline", "static", "hybrid"):
            run_app(out / name, "independent/exam_browser.py", out / f"{name}-transcript.jsonl")
        from independent.verify_render_pair import read_digests

        with (LAB / "independent/final-answer-hashes.tsv").open() as stream:
            grades = list(csv.DictReader(stream, delimiter="\t"))
        expected = {
            "baseline": read_digests(LAB / "independent/archived/baseline-frozen-transcript.jsonl"),
            "static": {row["id"]: row["static_final_sha256"] for row in grades},
            "hybrid": {row["id"]: row["hybrid_final_sha256"] for row in grades},
        }
        for name, frozen in expected.items():
            if read_digests(out / f"{name}-transcript.jsonl") != frozen:
                raise ValueError(f"Visible answers diverged from the independent frozen run: {name}.")
    print(f"Matched all frozen model and HTTP checks. Evidence: {out}")


if __name__ == "__main__":
    main()
