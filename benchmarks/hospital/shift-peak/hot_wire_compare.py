"""Measure unconditional terminal reads with counterbalanced cases and transport modes."""

import argparse
import asyncio
import json
import shutil
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx
import peak_wire

from continucare_v2 import terminal_wire_experiment as transport
from continucare_v2.pilot_store import PilotStore


async def measure(origin, terminals, mode, concurrency, count):
    peak_wire.WIRE = mode
    transport.GZIP_LEVEL = 5 if mode == "gzip-5" else 1
    selected_headers = peak_wire.fixture_headers()
    timings, decoded, wire = [], [], []
    statuses = Counter()
    pending = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=25,
                                 limits=httpx.Limits(max_keepalive_connections=concurrency,
                                                     max_connections=concurrency)) as client:
        async def once(index):
            actor = terminals[index % len(terminals)]
            headers = {**selected_headers, "Cookie": f"continucare_pilot={actor.token}", "X-Continu-Actor": actor.id}
            async with pending:
                started = perf_counter()
                response = await client.get(peak_wire.TERMINAL, headers=headers)
                elapsed = (perf_counter() - started) * 1000
                response.raise_for_status()
                assert response.status_code == 200
                assert response.num_bytes_downloaded == int(response.headers["content-length"])
                statuses[response.status_code] += 1
                return elapsed, len(response.content), response.num_bytes_downloaded

        await asyncio.gather(*(once(index) for index in range(concurrency)))
        transport.STAGES.clear()
        start = perf_counter()
        for values in await asyncio.gather(*(once(index) for index in range(count))):
            elapsed, text, transported = values
            timings.append(elapsed)
            decoded.append(text)
            wire.append(transported)
        wall = perf_counter() - start
    return {"mode": mode, "concurrency": concurrency, "n": count, "ms": peak_wire.quantiles(timings),
            "throughput_rps": round(count / wall, 2), "decoded": sum(decoded), "wire": sum(wire),
            "status_with_warmup": statuses, "stages": peak_wire.stage_summary()}


async def run(args, root):
    cases = ((20, 300), (120, 300), (120, 800))
    order = ("identity", "gzip", "gzip-5", "compact", "compact-gzip")
    measurements = []
    for roles, backgrounds in cases:
        source = root / f"{roles}-{backgrounds}.sqlite"
        peak_wire.BACKGROUND = backgrounds
        frozen = peak_wire.fixture(PilotStore(source), roles // 10, 3)
        actors = tuple(work.lane.terminal for work in frozen[0])
        for block, modes in enumerate((order, order[::-1]), 1):
            for index, mode in enumerate(modes, 1):
                target = root / f"{roles}-{backgrounds}-{block}-{index}.sqlite"
                shutil.copy2(source, target)
                with peak_wire.server(target) as origin:
                    for concurrency in ((1, 12) if block == 1 else (12, 1)):
                        row = await measure(origin, actors, mode, concurrency, args.requests)
                        measurements.append({"roles": roles, "background": backgrounds, "block": block, **row})
                        print(f"{roles}/{backgrounds} block {block} {mode} c{concurrency}: "
                              f"{row['throughput_rps']} req/s", flush=True)
                args.output.write_text(json.dumps({"measurements": measurements}, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=24)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continucare-wire-hot-") as path:
        asyncio.run(run(args, Path(path)))


if __name__ == "__main__":
    main()
