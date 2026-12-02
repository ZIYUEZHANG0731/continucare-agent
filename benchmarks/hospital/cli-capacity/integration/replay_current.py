"""Verify the frozen bounded HTTP change with the current ordinary pilot CLI."""

import argparse
import asyncio
import gzip
import sqlite3
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

SOURCE = "4c75f581a738862a279b3076c0f69e26149ca868"
BOUNDED = "--pilot-bounded-http"


def launcher(flags):
    start = asyncio.create_subprocess_exec

    async def launch(*argv, **kwargs):
        if argv[1:3] != ("-m", "continucare_v2"):
            raise ValueError("Expected the ordinary project CLI")
        return await start(*argv, *flags, **kwargs)

    return launch


async def replay(args):
    archive, run = args.archive.resolve(), args.output.resolve()
    cli_harness, worker_harness = args.cli_harness.resolve(), args.worker_harness.resolve()
    formal = archive / "benchmarks/hospital/shift-peak/peak.py"
    sys.path[:0] = [str(archive), str(formal.parent), str(cli_harness), str(worker_harness)]
    import peak
    import run_admission
    import run_capacity as workers
    import run_cli_capacity as cli

    if Path(peak.__file__).resolve() != formal or sha256(formal.read_bytes()).hexdigest() != workers.PEAK_SHA:
        raise ValueError("Frozen mixed workload differs")
    run.mkdir(parents=True)
    database = run / "ward.sqlite"
    fixture = peak.fixture(peak.PilotStore(database), 6, 3)
    with closing(sqlite3.connect(database)) as sql:
        sql.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    seed = sha256(database.read_bytes()).hexdigest()
    with (patch.object(asyncio, "create_subprocess_exec", launcher((BOUNDED,))),
          patch.object(cli, "response_class", run_admission.read_class)):
        report = await cli.measure(peak, workers, archive, run, fixture, cli.FORMAL_POOL)
    report.update({"app_source": SOURCE, "patch_sha256": sha256(gzip.decompress((cli_harness / "admission.patch.gz").read_bytes())).hexdigest(),
                   "benchmark_sha256": workers.PEAK_SHA,
                   "configuration": {"active_roles": 60, "rounds": 3, "background_cases": 300, "poll_seconds": 5.0,
                                     "pool_size": cli.FORMAL_POOL, "cli_options": [BOUNDED]},
                   "synthetic_seed_sha256": seed})
    cli.write_json(run / "summary.json", report)
    result = report["reports"]
    roles = report["roles"].values()
    if (report["failures"] or report["first_attempt_classification"]["requests"] != 830 or
            sum(role["workflows_passed"] for role in roles) != 180 or
            sum(role.get("poll_sessions_passed", 0) for role in roles) != 108 or
            result["durable_exactly_one"] != result["lookup_matches_row"] or result["durable_exactly_one"] != 36 or
            any(report["durability"][k] for k in ("missing", "duplicate", "wrong", "foreign_key_errors")) or
            report["durability"]["sqlite_integrity"] != ["ok"]):
        raise SystemExit("Mixed workload or report reconciliation did not pass")


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "output", "cli-harness", "worker-harness"):
        parser.add_argument("--" + name, type=Path, required=True)
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(replay(arguments()))
