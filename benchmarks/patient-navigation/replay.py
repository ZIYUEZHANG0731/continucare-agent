"""Refit the synthetic navigator and replay its independent patient-facing controls."""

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
REVISION = "58d7f2a21ff375c4e291d5537726164d61ee8678"
CANDIDATE_SHA256 = "3bc969a7099c7f5fd4883e60aef8f6a3f2c3d9669fc15e88c69f90125fe901e5"


def check_manifest(directory, filename):
    for line in (directory / filename).read_text().splitlines():
        expected, name = line.split(maxsplit=1)
        actual = hashlib.sha256((directory / name).read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f"Different artifact for {name}: {actual}")


def compare_report(actual, expected, field):
    left = json.loads(actual.read_text())[field]
    right = json.loads(expected.read_text())[field]
    if left != right:
        raise ValueError(f"Group scores differ from {expected.name}. Inspect {actual} for details.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="a new directory for all generated artifacts")
    parser.add_argument("--training-python", required=True, type=Path, help="Python with requirements-train.txt")
    parser.add_argument("--app-python", type=Path, default=Path(sys.executable), help="project Python with Chromium")
    parser.add_argument("--repo", type=Path, default=LAB.parents[1], help="Git repository with the frozen base")
    args = parser.parse_args()
    # Preserve the venv interpreter path, including its final symlink.
    fit = str(args.training_python.absolute())
    app = str(args.app_python.absolute())
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    run = out / "fit"
    run.mkdir()
    for name in ("navigation.py", "train.py", "cases.py", "evaluate.py", "requirements-train.txt",
                 "PROTOCOL.md", "frozen.sha256", "holdout.sha256"):
        shutil.copy2(LAB / name, run / name)
    shutil.copytree(LAB / "data", run / "data")
    blind = out / "independent"
    shutil.copytree(LAB / "independent", blind, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    check_manifest(blind, "frozen.sha256")
    check_manifest(run, "holdout.sha256")
    env = {**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
    subprocess.run([fit, "train.py"], cwd=run, env=env, check=True)
    check_manifest(run, "frozen.sha256")
    subprocess.run([fit, "evaluate.py"], cwd=run, check=True)

    with (blind / "cases.tsv").open(encoding="utf-8") as stream:
        questions = [json.dumps({"text": case["utterance"]}, ensure_ascii=False)
                     for case in csv.DictReader(stream, delimiter="\t")]
    predictions = subprocess.run([app, run / "navigation.py"], input="\n".join(questions) + "\n",
                                 text=True, capture_output=True, check=True)
    (blind / "predictions.jsonl").write_text(predictions.stdout, encoding="utf-8")
    subprocess.run([app, "score_classifier.py"], cwd=blind, check=True)
    compare_report(blind / "classifier-results.json", LAB / "independent/classifier-results.json", "scores")

    baseline = out / "baseline"
    subprocess.run([app, LAB.parent / "replay_checkout.py", REVISION, baseline, "--repo", args.repo], check=True)
    shutil.copytree(baseline, out / "candidate-v2")
    candidate = gzip.decompress((blind / "offline-candidate.diff.gz").read_bytes())
    if hashlib.sha256(candidate).hexdigest() != CANDIDATE_SHA256:
        raise ValueError("The patient navigation candidate differs from the frozen one.")
    for variant in ("baseline", "candidate-v2"):
        checkout = out / variant
        if variant == "candidate-v2":
            subprocess.run(["git", "init", "--quiet"], cwd=checkout, check=True)
            subprocess.run(["git", "apply", "-"], cwd=checkout, input=candidate, check=True)
        subprocess.run(["sh", blind / "run.sh", app, checkout, out / f"{variant}.json"], check=True)
        compare_report(out / f"{variant}-scores.json", LAB / "independent" / f"{variant}-scores.json", "summary")
    print(f"Reproduced model and patient workflow scores. Detailed replay files: {out}")


if __name__ == "__main__":
    main()
