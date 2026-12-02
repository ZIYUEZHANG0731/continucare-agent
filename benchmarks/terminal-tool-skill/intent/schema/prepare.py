"""Rebuild the frozen schema experiment from the shared training and adapter sources."""

import argparse
import gzip
import hashlib
import shutil
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="new working directory")
    args = parser.parse_args()
    folder = Path(__file__).resolve().parent
    args.destination.mkdir(parents=True, exist_ok=False)
    for name in ("data.py", "train.jsonl", "validation.jsonl", "experiment.py"):
        shutil.copyfile(folder.parent / "v1" / name, args.destination / name)
    shutil.copyfile(folder / "protocol.md", args.destination / "protocol.md")
    subprocess.run(
        ["git", "apply", "--no-index", "-"], cwd=args.destination,
        input=gzip.decompress((folder / "experiment.diff.gz").read_bytes()), check=True,
    )
    for line in (folder / "development.sha256").read_text().splitlines():
        expected, name = line.split()
        if hashlib.sha256((args.destination / name).read_bytes()).hexdigest() != expected:
            raise ValueError("Frozen source changed: " + name)


if __name__ == "__main__":
    main()
