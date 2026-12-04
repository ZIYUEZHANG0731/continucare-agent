"""Replay the same frozen scorer with only reviewed document names disabled."""

import argparse
import sys
from functools import partial
from pathlib import Path
from unittest.mock import patch

import replay_holdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--harness", type=Path, default=Path(__file__).resolve().parents[2])
    options = parser.parse_args()
    sys.path.insert(0, str(options.harness.resolve()))
    import replay

    load_checkout = replay.load_checkout

    def load_without_names(repo):
        load_checkout(repo)
        replay.create_pilot_app = partial(replay.create_pilot_app, doctor_source_names={})

    with patch.object(replay, "load_checkout", load_without_names), patch.object(sys, "argv", [
        sys.argv[0], "--repo", str(options.repo), "--label", options.label, "--output", str(options.output),
        "--harness", str(options.harness),
    ]):
        return replay_holdout.main()


if __name__ == "__main__":
    raise SystemExit(main())
