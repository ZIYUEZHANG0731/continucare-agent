"""Replay the transfer sealed set with the independent HTTP runner and grading rules."""

import sys
from pathlib import Path

if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here.parent / "independent"))
    import replay_holdout

    replay_holdout.HERE = here
    replay_holdout.main()
