"""Run the sealed round-three replay with the stable visit input selector."""

from unittest.mock import patch

import replay_round3


def main():
    try:
        from playwright.sync_api import Locator
    except ImportError:
        replay_round3.main()
        return

    read_browser = replay_round3.read_browser
    get_by_label = Locator.get_by_label

    def locate_field(panel, label, *, exact=None):
        if label == "随访编号（12 位或完整编号）":
            return panel.locator("#handoff-ledger-visit")
        return get_by_label(panel, label, exact=exact)

    def read_browser_with_stable_visit(*args, **kwargs):
        with patch.object(Locator, "get_by_label", locate_field):
            return read_browser(*args, **kwargs)

    with patch.object(replay_round3, "read_browser", read_browser_with_stable_visit):
        replay_round3.main()


if __name__ == "__main__":
    main()
