"""Terminate only this synthetic CLI process after its first genuine submit response."""

import argparse
import json
import re
import runpy
import signal
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--event", required=True, type=Path)
    parser.add_argument("cli", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    sys.path.insert(0, str(args.app.resolve()))

    from starlette.testclient import TestClient

    request = TestClient.request

    def terminate_after_submit(client, method, url, *position, **named):
        response = request(client, method, url, *position, **named)
        path = urlsplit(str(url)).path
        if method == "POST" and re.fullmatch(
            r"/api/visits/[^/]+/previsit/submit", path
        ):
            with args.event.open("x") as file:
                json.dump(
                    {"path_class": "previsit_submit", "status": response.status_code},
                    file,
                )
            signal.raise_signal(signal.SIGTERM)
        return response

    arguments = args.cli[1:] if args.cli[:1] == ["--"] else args.cli
    sys.argv = ["continucare_v2.previsit_adaptive", *arguments]
    with patch.object(TestClient, "request", terminate_after_submit):
        runpy.run_module("continucare_v2.previsit_adaptive", run_name="__main__")


if __name__ == "__main__":
    main()
