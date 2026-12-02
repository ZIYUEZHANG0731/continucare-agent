"""Replay the verifier controls in a temporary checkout using the active Python environment."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

COMMIT = "7f8515829a54b4632e3e1c97b7e11a35a1f3dec3"
TASK = Path(__file__).resolve().parent


def main():
    repo = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip()
    env = {**os.environ, "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]}
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        pinned = work / "pinned"
        pinned.mkdir()
        archive = work / "source.tar"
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
        for variant in ("unchanged", "pack-version", "current-lookup", "oracle"):
            app = work / variant
            shutil.copytree(pinned, app)
            if variant in {"pack-version", "current-lookup"}:
                source = app / "continucare_v2" / "pilot.py"
                text = source.read_text(encoding="utf-8")
                marker = 'return {"reference": card["id"], **{key: card[key] for key in GUIDE_CITATION_FIELDS'
                if text.count(marker) != 1:
                    raise RuntimeError("Unexpected pinned projection for negative controls")
                expression = '"2026.12.4"' if variant == "pack-version" else 'RELEASE.get(card["id"]).version'
                replacement = marker.replace('**{key:', '"version": ' + expression + ', **{key:')
                if variant == "current-lookup":
                    replacement = "from .knowledge import RELEASE\n    " + replacement
                source.write_text(text.replace(marker, replacement), encoding="utf-8")
            elif variant == "oracle":
                subprocess.run(["sh", TASK / "solution/solve.sh", app], env=env, check=True)
            rewards = work / "rewards" / variant
            print(f"\n{variant}", flush=True)
            subprocess.run(["sh", TASK / "tests/test.sh", app, rewards], env=env, check=True)
            value = (rewards / "reward.txt").read_text().strip()
            print(f"reward={value}", flush=True)
            if value != ("1" if variant == "oracle" else "0"):
                raise SystemExit(f"Unexpected reward for {variant}")


if __name__ == "__main__":
    main()
