"""Compare normal SQLite write admission with one process-local entrant."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ORDER = (False, True, True, False)


async def compare(args):
    sys.path.insert(0, str(HERE.parent))
    import run_capacity as base

    trial = iter(ORDER)
    original = base.measure

    async def measure(peak, archive, directory, store, fixture, controls, workers):
        enabled = next(trial)
        with patch.dict(os.environ, {"CONTINUCARE_BENCH_SERIAL_WRITES": "1" if enabled else "0"}):
            result = await original(peak, archive, directory, store, fixture, controls, workers)
        (path,) = directory.glob("writer-gate-*.json")
        waits = json.loads(path.read_text())
        request_waits = [sample for op, rows in waits.items() if op != "background" for sample in rows]
        result["writer_admission"] = {
            "serial": enabled, "request_wait_ms": peak.quantiles(request_waits),
            "by_operation": {op: peak.quantiles(rows) for op, rows in waits.items()},
        }
        base.write_json(directory / "summary.json", result)
        return result

    args.smoke = False
    with patch.object(base, "HERE", HERE), patch.object(base, "ORDER", (1,) * len(ORDER)), patch.object(base, "measure", measure):
        await base.compare(args)
    path = args.output / "summary.json"
    payload = json.loads(path.read_text())
    payload["writer_admission_order"] = ORDER
    base.write_json(path, payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(compare(parser.parse_args()))


if __name__ == "__main__":
    main()
