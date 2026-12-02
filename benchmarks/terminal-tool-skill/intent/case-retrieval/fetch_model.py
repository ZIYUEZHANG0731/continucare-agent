"""Obtain the six pinned public model assets or verify an offline copy."""

import argparse
import json
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

LOCK = Path(__file__).with_name("model-lock.json")


def verify(directory, files):
    for name, size, expected in files:
        path = directory / name
        if path.stat().st_size != size:
            raise ValueError(f"Size mismatch for {name}")
        with path.open("rb") as stream:
            actual = file_digest(stream, "sha256").hexdigest()
        if actual != expected:
            raise ValueError(f"SHA-256 mismatch for {name}")


def fetch(output, lock):
    output.parent.mkdir(parents=True, exist_ok=True)
    prefix = f"https://huggingface.co/{lock['repository']}/resolve/{lock['revision']}"
    with TemporaryDirectory(dir=output.parent) as temporary:
        staged = Path(temporary) / "model"
        staged.mkdir()
        for name, size, _ in lock["files"]:
            with urlopen(f"{prefix}/{name}", timeout=60) as response, (staged / name).open("xb") as stream:
                remaining = size
                while chunk := response.read(min(remaining + 1, 1024 * 1024)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError(f"Download exceeds the locked size for {name}")
                    stream.write(chunk)
        verify(staged, lock["files"])
        staged.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    try:
        if args.verify_only or args.output.exists():
            verify(args.output, lock["files"])
        else:
            fetch(args.output, lock)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Model verification failed: {error}\n")
    print(f"Verified {len(lock['files'])} files for {lock['repository']}@{lock['revision']}")


if __name__ == "__main__":
    main()
