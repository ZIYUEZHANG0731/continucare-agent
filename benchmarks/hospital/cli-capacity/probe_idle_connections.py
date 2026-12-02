"""Verify the ordinary CLI can reject a health read with only idle peers."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import httpx

from run_cli_capacity import SOURCE, cli, response_class, write_json


def client(origin):
    # This probe only targets HTTP on the private loopback listener.
    return httpx.AsyncClient(base_url=origin, trust_env=False, timeout=5, verify=False)


async def probe(archive, directory):
    async with cli(archive, directory) as origin:
        async with AsyncExitStack() as listeners:
            started = monotonic()
            idle = []
            for _ in range(31):
                http = await listeners.enter_async_context(client(origin))
                response = await http.get("/healthz")
                idle.append(response.status_code)
                await asyncio.sleep(0.01)
            async with client(origin) as http:
                measured = await http.get("/healthz")
                label = await response_class(measured)
            duration = monotonic() - started
            if duration >= 3:
                raise RuntimeError("Probe took too long to establish the idle connections")
        await asyncio.sleep(0.1)
        async with client(origin) as http:
            recovered = await http.get("/healthz")
    return {"source": SOURCE, "warm_statuses": idle, "other_requests_pending_during_probe": 0,
            "held_warmed_connections": len(idle), "probe_status": measured.status_code, "classified": label,
            "probe_after_closing_connections": recovered.status_code, "warm_and_probe_seconds": round(duration, 3),
            "server_concurrency_warnings": (directory / "service.log").read_text().count("Exceeded concurrency limit.")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continucare-idle-probe-") as temporary:
        result = asyncio.run(probe(args.archive.resolve(), Path(temporary)))
    write_json(args.output, result)
    return 0 if (result["warm_statuses"] == [200] * 31 and result["classified"] == "uvicorn_concurrency"
                 and result["probe_after_closing_connections"] == 200 and result["server_concurrency_warnings"] == 1) else 1


if __name__ == "__main__":
    raise SystemExit(main())
