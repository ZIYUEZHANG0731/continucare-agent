"""Counterbalance terminal representations on the same frozen mixed hospital workload."""

import argparse
import asyncio
import copy
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import peak_wire

from continucare_v2 import terminal_wire_experiment as transport
from continucare_v2.pilot_store import PilotStore


async def compare(args, directory):
    cases = directory / "frozen.sqlite"
    original_fixture = peak_wire.fixture
    peak_wire.BACKGROUND = args.background
    frozen = original_fixture(PilotStore(cases), args.roles // 10, args.rounds)

    def replay(_store, _groups, _rounds):
        return copy.deepcopy(frozen)

    peak_wire.fixture = replay
    data = []
    orders = (args.modes, args.modes[::-1])
    try:
        for block, order in enumerate(orders, 1):
            for index, mode in enumerate(order, 1):
                target = directory / f"block-{block}-{index}"
                target.mkdir()
                shutil.copy2(cases, target / "ward.sqlite")
                peak_wire.WIRE = mode
                transport.GZIP_LEVEL = 5 if mode == "gzip-5" else 1
                result = await peak_wire.measure(args.roles, args.rounds, 5.0, target)
                data.append({"block": block, **result})
                args.output.write_text(json.dumps({"orders": orders, "measurements": data}, ensure_ascii=False,
                                                 indent=2) + "\n")
                summary = result["operations"]["terminal_poll"]
                print(f"{block} {mode}: terminal p95 {summary['p95']}ms; {result['failures']}", flush=True)
                await asyncio.sleep(3)
    finally:
        peak_wire.fixture = original_fixture


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--roles", type=int, default=120)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--background", type=int, default=300)
    parser.add_argument("--modes", nargs="+", choices=(*peak_wire.WIRE_MODES, "gzip-5"), default=["identity", "gzip", "compact-gzip"])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continucare-wire-mixed-") as path:
        asyncio.run(compare(args, Path(path)))


if __name__ == "__main__":
    main()
