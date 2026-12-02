"""Restore and verify the exact application source used by the shift-peak replays."""

import argparse
import gzip
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
REVISION = "e483da6f791ac79b8d094b35b29b882c8959c4af"
APP = "continucare_v2"


def verify(root, name):
    manifest = PACKAGE / f"{name}.sha256"
    expected = {
        path.strip(): digest
        for digest, path in (line.split(maxsplit=1) for line in manifest.read_text().splitlines())
    }
    files = {
        file.relative_to(root).as_posix(): sha256(file.read_bytes()).hexdigest()
        for file in (root / APP).rglob("*")
        if file.is_file() and "__pycache__" not in file.parts
    }
    if expected != files:
        mismatch = sorted(set(expected).symmetric_difference(files) |
                          {path for path in expected.keys() & files.keys() if expected[path] != files[path]})
        raise ValueError(f"Application source differs for {name}: {', '.join(mismatch)}")
    print(f"Verified {name}: {len(files)} application files.")


def apply(root, name):
    patch = gzip.decompress((PACKAGE / "patches" / f"{name}.patch.gz").read_bytes())
    subprocess.run(["git", "-C", str(root), "apply", "--whitespace=error-all", "-"], input=patch, check=True)


def prepare(repo, destination):
    baseline = destination / "baseline"
    subprocess.run([sys.executable, str(repo / "benchmarks" / "replay_checkout.py"),
                    REVISION, str(baseline), "--repo", str(repo)], check=True)
    apply(baseline, "01-exact-baseline")
    verify(baseline, "baseline")
    for name, patch in (("projection", "02-projection-reuse"), ("prototype", "03-terminal-wire")):
        candidate = destination / name
        shutil.copytree(baseline, candidate)
        apply(candidate, patch)
        verify(candidate, name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="Parent directory for the three newly created replay trees")
    parser.add_argument("--repo", type=Path, required=True, help="Existing project repository with Git history")
    args = parser.parse_args()
    prepare(args.repo.resolve(), args.destination.resolve())


if __name__ == "__main__":
    main()
