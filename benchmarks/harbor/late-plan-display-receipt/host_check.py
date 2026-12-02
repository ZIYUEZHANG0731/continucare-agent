"""Run the same verifier with four fixed, isolated implementations."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

COMMIT = "50164c6285f083d1099144c6c8c19f25838d8a76"
TASK = Path(__file__).resolve().parent
EXPECTED_FAILURES = {
    "nop": {"delayed_within_window", "exact_first_deadline", "restart_and_idempotence",
            "stopped_then_resumed", "hospital_current_authorization"},
    "revision-only": {"one_millisecond_too_late", "consecutive_signings"},
    "latest-replacement": {"consecutive_signings"},
    "oracle": set(),
}


def prepare(repo, output):
    archive = output.parent / "source.tar"
    with archive.open("wb") as stream:
        subprocess.run(
            ["git", "-C", repo, "archive", COMMIT, "continucare_v2", "requirements-v2.txt", "NOTICE.md", "AUTHORS.md"],
            stdout=stream, check=True,
        )
    output.mkdir()
    with tarfile.open(archive) as source:
        members = [entry for entry in source
                   if not entry.name.startswith("continucare_v2/data/") or entry.name.endswith("/previsit_paper_skill.json")]
        source.extractall(output, members=members, filter="data")
    data = output / "continucare_v2" / "data"
    original = TASK / "environment" / "synthetic-education.json"
    for name in ("clinical_followup.json", "followup_education.json"):
        shutil.copyfile(original, data / name)
    loader = output / "continucare_v2" / "knowledge.py"
    code = loader.read_text(encoding="utf-8")
    marker = "SOURCE_HOSTS = {"
    if code.count(marker) != 1:
        raise RuntimeError("Unexpected source list in the pinned checkout.")
    loader.write_text(code.replace(marker, marker + '\n    "example.org",'), encoding="utf-8")


def alter(checkout, variant):
    target = checkout / "continucare_v2" / "patient_plan_history.py"
    source = target.read_text(encoding="utf-8")
    if variant == "revision-only":
        start = source.index("            first_replacement = db.execute(")
        end = source.index("        db.execute(", start + len("            first_replacement = db.execute("))
        source = source[:start] + source[end:]
    elif variant == "latest-replacement":
        existing = "(visit, revision + 1)"
        if source.count(existing) != 1:
            raise RuntimeError("Could not target the replacement-clock query.")
        source = source.replace(existing, '(visit, row["revision"])', 1)
    target.write_text(source, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True, help="Checkout containing the exact historic commit")
    parser.add_argument("--output", type=Path, required=True, help="Fresh host summary path")
    args = parser.parse_args()
    env = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
    summary = {}
    with TemporaryDirectory(prefix="appointment-receipt-host-") as directory:
        root = Path(directory)
        pinned = root / "pinned"
        prepare(args.repo.resolve(), pinned)
        for variant, failures in EXPECTED_FAILURES.items():
            work = root / variant
            shutil.copytree(pinned, work)
            if variant != "nop":
                subprocess.run(["sh", TASK / "solution" / "solve.sh", work], env=env, check=True)
            if variant in {"revision-only", "latest-replacement"}:
                alter(work, variant)
            rewards = root / "rewards" / variant
            output = subprocess.run(["sh", TASK / "tests" / "test.sh", work, rewards], env=env, text=True,
                                    stdout=subprocess.PIPE, check=True)
            print(f"\n{variant}\n{output.stdout}", end="", flush=True)
            passed = re.findall(r"^PASS (\w+)", output.stdout, re.MULTILINE)
            failed = re.findall(r"^FAIL (\w+)", output.stdout, re.MULTILINE)
            score = re.search(r"^workflows=(\d+)/10$", output.stdout, re.MULTILINE)
            reward = (rewards / "reward.txt").read_text().strip()
            if (not score or int(score[1]) != len(passed) or len(passed) + len(failed) != 10
                    or set(failed) != failures or reward != str(int(variant == "oracle"))):
                raise RuntimeError(f"Unexpected workflow or binary reward for {variant}.")
            print(f"reward={reward}", flush=True)
            summary[variant] = {"passed": passed, "failed": failed, "reward": int(reward)}
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump({"source_commit": COMMIT, "total_workflows": 10, "host_runs": summary}, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
