"""Check personal timeline bookmarks across cold patient sessions and a pilot restart."""

import argparse
import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from continucare_v2.pilot_store import PilotStore

from .roster_burst import seed, server


async def exercise(database, options, patients, assignments, saved):
    with server(database, *options) as origin:
        async with AsyncExitStack() as stack:
            clients = []
            for account, code, _ in patients:
                client = await stack.enter_async_context(httpx.AsyncClient(
                    base_url=origin, headers={"Origin": origin}, trust_env=False, timeout=12,
                ))
                login = await client.post("/api/invite", json={"code": code})
                if login.raise_for_status().json()["account"] != account:
                    raise RuntimeError("Unexpected account")
                visit, = assignments[account]
                clients.append((client, "/api/visits/" + visit + "/timeline"))

            async def read(client, path):
                response = await client.get(path, params={"revision": "1"})
                result = response.raise_for_status().json()
                if not result["events"] or result["bookmark"] != saved.get(path, ""):
                    raise RuntimeError("Missing, stale or unexpected bookmark")
                if path in saved and result["snapshot"] != saved[path]:
                    raise RuntimeError("Unchanged timeline did not retain its bookmark")
                return result["snapshot"]

            async def mark(client, path, snapshot):
                response = await client.post(path + "/bookmark", json={
                    "revision": "1", "snapshot": snapshot, "previous": "",
                })
                if response.raise_for_status().json()["bookmark"] != snapshot:
                    raise RuntimeError("Save did not match the timeline")
                saved[path] = snapshot

            snapshots = await asyncio.gather(*(read(*pair) for pair in clients))
            if len(set(snapshots)) != len(clients):
                raise RuntimeError("Expected a separate snapshot for each patient")
            if not saved:
                await asyncio.gather(*(mark(*pair, snapshot)
                                       for pair, snapshot in zip(clients, snapshots, strict=True)))
            return len(snapshots)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--progress-url", help="Local Java timeline progress endpoint. Default: SQLite.")
    args = parser.parse_args()
    options = ("--pilot-timeline-progress-url", args.progress_url) if args.progress_url else ()
    with TemporaryDirectory(prefix="synthetic-timeline-") as folder:
        database = Path(folder) / "pilot.sqlite"
        store = PilotStore(database)
        counts = {"doctor": 6, "nurse": 6, "terminal": 0, "patient": 120}
        groups, assignments, _ = seed(store, counts)
        saved = {}
        opened = await exercise(database, options, groups["patient"], assignments, saved)
        recovered = await exercise(database, options, groups["patient"], assignments, saved)
        with store.tx() as db:
            local = db.execute("SELECT count(*) FROM timeline_progress").fetchone()[0]
        if local != (0 if options else counts["patient"]):
            raise RuntimeError("Unexpected local write count")
        print(json.dumps({"opened": opened, "saved": len(saved), "after_restart": recovered, "sqlite_rows": local}))


if __name__ == "__main__":
    asyncio.run(main())
