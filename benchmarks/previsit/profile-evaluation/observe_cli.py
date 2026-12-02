"""Count actual local patient route calls during the previsit CLI without recording bodies."""

import argparse
import json
import re
import runpy
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("cli", nargs=argparse.REMAINDER)
    opts = parser.parse_args()
    if opts.ledger.exists():
        parser.error("A new ledger path is required.")
    app = opts.app.resolve()
    sys.path.insert(0, str(app))

    from starlette.testclient import TestClient

    from continucare_v2 import previsit_rehearsal as rehearsal

    assert Path(rehearsal.__file__).resolve().parent.parent == app
    replay = rehearsal.replay
    request = TestClient.request
    ledger = []
    situation = []

    def observe_replay(cases, skill):
        labels = tuple(cases)
        mode = (
            "discovery"
            if all(re.fullmatch(r"paper-[0-7]", key) for key in labels)
            else "validation"
        )
        slot = {"mode": mode, "cases": labels, "skill": list(skill), "calls": []}
        ledger.append(slot)
        situation.append(slot)
        try:
            return replay(cases, skill)
        finally:
            assert situation.pop() is slot

    def observe_request(client, method, url, *args, **kwargs):
        path = urlsplit(str(url)).path
        response = request(client, method, url, *args, **kwargs)
        if situation:
            category = "other"
            if match := re.fullmatch(r"/api/visits/[^/]+/previsit(?:/(\w+))?", path):
                category = match[1] or "read"
            elif path in ("/api/login", "/api/invite"):
                category = "session"
            situation[-1]["calls"].append(
                {
                    "method": method,
                    "category": category,
                    "status": response.status_code,
                    "body_bytes": len(response.content),
                }
            )
        return response

    arguments = opts.cli[1:] if opts.cli[:1] == ["--"] else opts.cli
    sys.argv = ["continucare_v2.previsit_adaptive", *arguments]
    try:
        with (
            patch.object(rehearsal, "replay", observe_replay),
            patch.object(TestClient, "request", observe_request),
        ):
            runpy.run_module("continucare_v2.previsit_adaptive", run_name="__main__")
    finally:
        with opts.ledger.open("x") as file:
            file.write(
                json.dumps({"replay_invocations": ledger}, ensure_ascii=False, indent=2)
                + "\n"
            )


if __name__ == "__main__":
    main()
