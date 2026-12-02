"""Probe a genuinely pre-feature two-version manual appointment through a fresh reader."""

import argparse
import json
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluate import REGISTER, digest, load
from fixtures import record_day
from legacy import login


def worker(args):
    _, synthetic, _ = load(args.app.resolve(), args.manifest, args.ward_base.resolve())
    private = json.load(sys.stdin)
    with (
        synthetic.serve(Path(private["db"]), None) as local,
        ExitStack() as stack,
    ):
        terminal = login(stack, local, private["terminal"])
        plans = terminal.get(
            "/api/team/plan-register", params={"number": private["case"]}
        )
        assert plans.status_code == 200 and plans.json()["latest_revision"] == 2
        reply = terminal.get(
            REGISTER, params={"visit": private["case"], "day": private["day"]}
        )
        observed = {
            "operation": "read_legacy_original",
            "status": reply.status_code,
            "bytes": len(reply.content),
        }
        if reply.status_code == 404:
            facts = {
                "old_original_available": "unanswered",
                "legacy_revision_unknown": "unanswered",
            }
        else:
            assert reply.status_code == 200
            [entry] = reply.json()["entries"]
            assert (
                entry["id"] == private["booking"]
                and entry["scheduled_for"] == private["scheduled"]
            )
            field = "plan_revision"
            if field not in entry:
                condition = "unanswered"
            else:
                condition = "justified_abstention" if entry[field] is None else "wrong"
            facts = {
                "old_original_available": "correct",
                "legacy_revision_unknown": condition,
            }
        print(json.dumps({"facts": facts, "reads": [observed]}))


def replay(args, temporary):
    Ward, _, _ = load(
        args.legacy_app.resolve(), args.legacy_manifest, args.ward_base.resolve()
    )
    with Ward(temporary, day=record_day("Q02"), population=0).online(
        seed=False
    ) as ward:
        case = ward.start_case()
        ward.set_time("17:05", tick=True)
        ward.attempt(case, "no_answer")
        ward.set_time("17:10")
        booking = ward.booking(case, "19:00")
        ward.set_time("17:20")
        ward.revise(case)
        marker = {
            "db": str(ward.database),
            "terminal": ward.terminal_code,
            "case": case.visit,
            "day": ward.day,
            "booking": booking.id,
            "scheduled": booking.at,
        }
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--worker",
                "--app",
                str(args.app),
                "--manifest",
                str(args.manifest),
                "--ward-base",
                str(args.ward_base),
            ],
            input=json.dumps(marker),
            capture_output=True,
            text=True,
            check=True,
        )
        output = json.loads(result.stdout)
        output["legacy_manifest_sha256"] = digest(args.legacy_manifest)
        return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--ward-base", required=True, type=Path)
    parser.add_argument("--legacy-app", type=Path)
    parser.add_argument("--legacy-manifest", type=Path)
    opts = parser.parse_args()
    if opts.worker:
        worker(opts)
    else:
        if not opts.legacy_app or not opts.legacy_manifest:
            parser.error("the pre-feature app and source manifest are required")
        with TemporaryDirectory(prefix="old-revision-") as temp:
            print(json.dumps(replay(opts, Path(temp))))


if __name__ == "__main__":
    main()
