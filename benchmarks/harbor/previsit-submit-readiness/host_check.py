"""Run the same HTTP verifier against the baseline, two regressions, and the reference fix."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

COMMIT = "00a72f9bfa7173c9471c1acb3c82227fc1767eb0"
TASK = Path(__file__).resolve().parent
VARIANTS = {
    "unchanged": None,
    "no-paper-prompt": ("elif _unfinished_paper_fields(intake):", "elif False:"),
    "relaxed-submit": ("if complete and _unfinished_paper_fields(fields):", "if False:"),
    "oracle": None,
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    repo = parser.parse_args().repo.resolve()
    env = {**os.environ, "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]}

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        pinned = root / "pinned"
        pinned.mkdir()
        archive = root / "source.tar"
        with archive.open("wb") as output:
            subprocess.run(["git", "-C", repo, "archive", COMMIT, "continucare_v2",
                            ":(exclude)continucare_v2/data/followup_education.json"], stdout=output, check=True)
        subprocess.run(["tar", "-xf", archive, "-C", pinned], check=True)
        shutil.copyfile(TASK / "environment/synthetic-education.json", pinned / "continucare_v2/data/followup_education.json")
        loader = pinned / "continucare_v2/knowledge.py"
        marker = "SOURCE_HOSTS = {"
        code = loader.read_text()
        if code.count(marker) != 1:
            raise RuntimeError("Unexpected historical source configuration.")
        loader.write_text(code.replace(marker, marker + '\n    "example.org",'))
        for variant, mutation in VARIANTS.items():
            checkout = root / variant
            shutil.copytree(pinned, checkout)
            if variant != "unchanged":
                subprocess.run(["sh", TASK / "solution/solve.sh", checkout], env=env, check=True)
            if mutation:
                source = checkout / "continucare_v2" / "ortho_previsit.py"
                code = source.read_text(encoding="utf-8")
                before, after = mutation
                if code.count(before) != 1:
                    raise RuntimeError(f"Unexpected reference implementation for {variant}")
                source.write_text(code.replace(before, after), encoding="utf-8")
            rewards = root / "rewards" / variant
            print(f"\n{variant}", flush=True)
            subprocess.run(["sh", TASK / "tests/test.sh", checkout, rewards], env=env, check=True)
            value = (rewards / "reward.txt").read_text(encoding="utf-8").strip()
            print(f"reward={value}", flush=True)
            if value != ("1" if variant == "oracle" else "0"):
                raise SystemExit(f"Unexpected reward for {variant}")


if __name__ == "__main__":
    main()
