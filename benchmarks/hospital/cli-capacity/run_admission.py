"""Compare the original CLI with its opt-in bounded HTTP admission patch."""

import argparse
import asyncio
import copy
import os
import platform
import shutil
import sqlite3
import sys
from contextlib import closing
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

import run_cli_capacity as original

OPTIONS = ("--pilot-bounded-http",)


async def read_class(response):
    category = await original_response_class(response)
    if (category == "other_503" and response.headers.get("retry-after") == "1"
            and response.headers.get("content-type", "").startswith("application/json")):
        try:
            if response.json().get("code") == "pilot_overloaded":
                return "pilot_overloaded"
        except (ValueError, AttributeError):
            pass
    return category


original_response_class = original.response_class


async def compare(args):
    baseline, candidate, directory = args.archive.resolve(), args.candidate.resolve(), args.output.resolve()
    peak_file = baseline / "benchmarks/hospital/shift-peak/peak.py"
    sys.path[:0] = [str(args.worker_harness.resolve()), str(baseline), str(peak_file.parent)]
    import peak
    import run_capacity as base

    if base.seed_identity(peak_file) != base.PEAK_SHA or Path(peak.__file__).resolve() != peak_file:
        raise ValueError("Official shift-peak harness differs from its seal")
    if base.seed_identity(candidate / "benchmarks/hospital/shift-peak/peak.py") != base.PEAK_SHA:
        raise ValueError("Candidate does not contain the frozen workload")
    directory.mkdir(parents=True)
    data = {"source": original.SOURCE, "formal_workload_sha256": base.PEAK_SHA, "client_pool_size": original.FORMAL_POOL,
            "candidate_cli_options": OPTIONS, "candidate_hard_limit": 160, "candidate_active": 24,
            "candidate_queue": 104, "candidate_wait_seconds": 3, "poll_seconds": peak.POLL_INTERVAL,
            "fixed_background_cases": peak.BACKGROUND, "rounds": peak.ROUNDS,
            "environment": {"python": platform.python_version(), "machine": platform.machine(),
                            "sqlite": sqlite3.sqlite_version, "nice": os.nice(0), "uvicorn": version("uvicorn")},
            "measurements": []}
    spawn = asyncio.create_subprocess_exec

    async def spawn_candidate(*argv, **kwargs):
        if argv[1:3] != ("-m", "continucare_v2"):
            raise ValueError("Expected to start the ordinary project CLI")
        return await spawn(*argv, *OPTIONS, **kwargs)

    for roles in args.roles:
        seed = directory / f"seed-{roles}.sqlite"
        fixture = peak.fixture(peak.PilotStore(seed), roles // 10, peak.ROUNDS)
        with closing(sqlite3.connect(seed)) as sql:
            sql.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        digest = base.seed_identity(seed)
        order = (False, True, True, False) if roles == 120 else (False, True)
        for number, treatment in enumerate(order, 1):
            arm = f"{roles}-{number:02d}-{'bounded-http' if treatment else 'ordinary'}"
            folder = directory / arm
            folder.mkdir()
            snapshot = folder / "ward.sqlite"
            shutil.copy2(seed, snapshot)
            if base.seed_identity(snapshot) != digest:
                raise ValueError("Comparison seed checksum changed")
            selected = candidate if treatment else baseline
            with (patch.object(asyncio, "create_subprocess_exec", spawn_candidate if treatment else spawn),
                  patch.object(original, "response_class", read_class)):
                measurement = await original.measure(peak, base, selected, folder, copy.deepcopy(fixture), original.FORMAL_POOL)
            data["measurements"].append({"trial": arm, "roles_mixed": roles, "seed_sha256": digest,
                                         "bounded_http": treatment, **measurement})
            original.write_json(directory / "summary.json", data)
            counts = measurement["categories"]
            print(f"{arm}: {counts['read']['p95']}/{counts['write']['p95']} ms, "
                  f"failures={dict(measurement['failures'])}, "
                  f"reports={measurement['reports']['durable_exactly_one']}/{measurement['reports']['planned']}", flush=True)
            await asyncio.sleep(4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--roles", type=int, nargs="+", choices=(20, 60, 120), default=[20, 60])
    parser.add_argument("--worker-harness", type=Path, default=original.HERE.parent / "worker-capacity")
    asyncio.run(compare(parser.parse_args()))


if __name__ == "__main__":
    main()
