"""Replay the Harbor verifier on a pinned archive and three candidate changes."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

COMMIT = "00a72f9bfa7173c9471c1acb3c82227fc1767eb0"
TASK = Path(__file__).resolve().parent
SCOPED_SETTLEMENT = "                FollowupCadence.advance_slots(db, at, elapsed_visit=visit)\n"
HANDOFF_INSERT = '                db.execute(\n                    """INSERT INTO followup_callback_handoffs\n'
HANDOFF_END = "                    (transfer, at, visit),\n                )\n"
VARIANTS = {
    "nop": (3, ()),
    "settle-after-snapshot": (3, (
        (SCOPED_SETTLEMENT + HANDOFF_INSERT, HANDOFF_INSERT),
        (HANDOFF_END, HANDOFF_END + SCOPED_SETTLEMENT),
    )),
    "settle-global": (5, (
        (SCOPED_SETTLEMENT + HANDOFF_INSERT, "                FollowupCadence.advance_slots(db, at)\n" + HANDOFF_INSERT),
    )),
    "oracle": (6, ()),
}


def mutate(checkout, variant, changes):
    if not changes:
        return
    path = checkout / "continucare_v2/pilot_store.py"
    code = path.read_text(encoding="utf-8")
    for before, after in changes:
        if code.count(before) != 1:
            raise RuntimeError(f"Unexpected oracle handoff for {variant}")
        code = code.replace(before, after)
    path.write_text(code, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="repository containing the pinned commit")
    repo = parser.parse_args().repo.resolve()
    env = {**os.environ, "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]}

    with TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "source.tar"
        with archive.open("wb") as output:
            subprocess.run(["git", "-C", repo, "archive", COMMIT, "continucare_v2",
                            ":(exclude)continucare_v2/data/followup_education.json"], stdout=output, check=True)
        pinned = root / "pinned"
        pinned.mkdir()
        with tarfile.open(archive) as source:
            source.extractall(pinned, filter="data")
        shutil.copyfile(TASK / "environment/synthetic-education.json", pinned / "continucare_v2/data/followup_education.json")
        loader = pinned / "continucare_v2/knowledge.py"
        marker = "SOURCE_HOSTS = {"
        code = loader.read_text()
        if code.count(marker) != 1:
            raise RuntimeError("Unexpected historical source configuration.")
        loader.write_text(code.replace(marker, marker + '\n    "example.org",'))
        for variant, (expected_passes, mutation) in VARIANTS.items():
            checkout = root / variant
            shutil.copytree(pinned, checkout)
            if variant != "nop":
                subprocess.run(["sh", TASK / "solution/solve.sh", checkout], env=env, check=True)
            mutate(checkout, variant, mutation)
            rewards = root / "rewards" / variant
            print(f"\n{variant}", flush=True)
            verifier = subprocess.run(
                ["sh", TASK / "tests/test.sh", checkout, rewards], env=env, check=True,
                stdout=subprocess.PIPE, text=True,
            )
            print(verifier.stdout, end="", flush=True)
            reward = (rewards / "reward.txt").read_text(encoding="utf-8").strip()
            print(f"reward={reward}", flush=True)
            summary = re.search(r"^workflows=(\d+)/6$", verifier.stdout, re.MULTILINE)
            if not summary or int(summary[1]) != expected_passes or reward != str(int(variant == "oracle")):
                raise SystemExit(f"Unexpected workflow or reward score for {variant}")


if __name__ == "__main__":
    main()
