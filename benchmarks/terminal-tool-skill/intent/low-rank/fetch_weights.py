"""Fetch only pinned public base-model assets and verify their SHA-256 digests."""

import argparse
import json
from pathlib import Path

from ward_contract import HERE, verify_model


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    lock = json.loads((HERE / "model-lock.json").read_text(encoding="utf-8"))
    if args.output.exists():
        verify_model(args.output)
        print("Existing local model verified.")
        return
    from huggingface_hub import snapshot_download

    names = [line.split("  ", 1)[1] for line in (HERE / "model.sha256").read_text().splitlines()]
    snapshot_download(repo_id=lock["repository"], revision=lock["revision"], local_dir=args.output,
                      allow_patterns=names, token=False)
    verify_model(args.output)
    print("Pinned local model verified.")


if __name__ == "__main__":
    main()
