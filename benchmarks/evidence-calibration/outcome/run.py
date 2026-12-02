"""Reproduce the recorded development, independent and clinician-route outcomes in a fresh directory."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_manifest(path):
    rows = (line.split(maxsplit=1) for line in path.read_text().splitlines())
    return {name: digest for digest, name in rows}


def compare(actual, reference):
    if actual.read_bytes() != reference.read_bytes():
        raise ValueError(f"Reproduction differs: {actual.name} versus {reference}")


def replay(output):
    for name, digest in read_manifest(HERE / "REPLAY.sha256").items():
        if checksum(HERE / name) != digest:
            raise ValueError(f"Replay input changed: {name}")
    output.mkdir(parents=True, exist_ok=False)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (HERE, HERE.parent, REPO, REPO / "tests_v2"))),
           "PYTHONDONTWRITEBYTECODE": "1"}

    def run(*args):
        subprocess.run([sys.executable, *map(str, args)], cwd=output, env=env, check=True)

    run(HERE / "train.py", "--output", output / "training.json")
    compare(output / "training.json", HERE / "expected" / "training.json")
    run(HERE / "generate.py")
    # The original scorer locates the sealed cases and its isolated policy worker next to its own file.
    for name in ("worker.py", "score.py"):
        shutil.copyfile(HERE / name, output / name)
    sealed = read_manifest(HERE / "FROZEN.sha256")
    for name in ("cases.jsonl", "worker.py", "score.py"):
        if checksum(output / name) != sealed[name]:
            raise ValueError(f"Independent evaluation artifact differs from its seal: {name}")
    run(output / "score.py", HERE / "frozen.py", "--out", output / "independent.json")
    compare(output / "independent.json", HERE / "expected" / "independent.json")
    run(output / "score.py", HERE / "static_policy.py", "--out", output / "static.json")
    control = json.loads((output / "static.json").read_bytes())
    if any(control["hard"].values()) or control["paired"]["gain_only"] or control["paired"]["loss_only"]:
        raise ValueError("Static self-comparison changed.")
    http = output / "doctor"
    http.mkdir()
    env["CONTINUCARE_OUTCOME_OUTPUT"] = str(http)
    run("-m", "pytest", "-q", "-p", "no:cacheprovider", HERE / "doctor_replay.py")
    results = {arm: json.loads((http / (arm + ".json")).read_bytes()) for arm in ("static", "frozen")}
    if results != json.loads((HERE / "expected" / "doctor.json").read_bytes()):
        raise ValueError("Observed clinical endpoint receipts differ from the reference.")
    print("Development, calibration, held-out citation coverage and clinician POST reproductions match.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new_output", type=Path)
    replay(parser.parse_args().new_output.resolve())
