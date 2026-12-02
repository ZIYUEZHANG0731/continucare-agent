"""Replay the original mixed work against the ordinary ContinuCare pilot CLI."""

import argparse
import asyncio
import copy
import json
import os
import platform
import shutil
import signal
import socket
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import asynccontextmanager, closing
from contextvars import ContextVar
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from time import monotonic

import httpx

HERE = Path(__file__).resolve().parent
SOURCE = "c0d2be75ad66b8c7a3dcca082480ccacca863a21"
FIRST = ContextVar("cli_request", default=None)
FORMAL_POOL = 128
BOUNDED_POOL = 24


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


@asynccontextmanager
async def cli(archive, directory):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TZ", "TMPDIR") if key in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1")
    command = [sys.executable, "-m", "continucare_v2", "--pilot", "--port", str(port), "--db",
               str(directory / "ward.sqlite")]
    with (directory / "service.log").open("wb") as log:
        service = await asyncio.create_subprocess_exec(*command, cwd=archive, env=env, stdout=log, stderr=log,
                                                      start_new_session=True)
        try:
            async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=1) as prober:
                end = monotonic() + 20
                while service.returncode is None and monotonic() < end:
                    try:
                        response = await prober.get("/healthz")
                        if response.status_code == 200 and response.json() == {"ready": True}:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.04)
                else:
                    raise RuntimeError(f"Ordinary CLI failed to start; see {directory / 'service.log'}")
            await asyncio.sleep(0.05)
            yield origin
        finally:
            if service.returncode is None:
                service.terminate()
                try:
                    await asyncio.wait_for(service.wait(), timeout=12)
                except TimeoutError:
                    os.killpg(service.pid, signal.SIGKILL)
                    await service.wait()
                    raise RuntimeError(f"Ordinary CLI did not stop; see {directory / 'service.log'}") from None
            if service.returncode not in (0, -signal.SIGTERM):
                raise RuntimeError(f"Ordinary CLI exited with {service.returncode}; see {directory / 'service.log'}")


async def response_class(response):
    if response.status_code != 503:
        return None
    body = await response.aread()
    if (body == b"Service Unavailable" and response.headers.get("content-type") == "text/plain; charset=utf-8"
            and response.headers.get("connection", "").lower() == "close"):
        return "uvicorn_concurrency"
    if response.headers.get("content-type", "").startswith("application/json"):
        try:
            if response.json().get("code") == "storage_busy":
                return "sqlite_busy"
        except (ValueError, AttributeError):
            pass
    return "other_503"


class Requests:
    def __init__(self):
        self.events = defaultdict(list)

    async def headers(self, response):
        state = FIRST.get()
        if state is not None:
            state["status"] = response.status_code
            state["classified"] = await response_class(response)

    def client_type(self, peak, trace):
        requests = self

        class Counted(trace.peak_type(peak)):
            async def request(self, actor, op, path, **options):
                state = {"status": None, "classified": None}
                entry = FIRST.set(state)
                started = monotonic()
                try:
                    reply = await super().request(actor, op, path, **options)
                except peak.ContractError as error:
                    cause = error.__cause__
                    if isinstance(cause, httpx.TransportError):
                        state["transport"] = type(cause).__name__
                    state["passed"] = False
                    raise
                else:
                    state["passed"] = True
                    return reply
                finally:
                    state["wall_ms"] = (monotonic() - started) * 1000
                    requests.events[op].append(state)
                    FIRST.reset(entry)

        return Counted

    @staticmethod
    def summarize(peak, rows):
        labels = Counter(row["classified"] for row in rows if row["classified"])
        transport = Counter(row["transport"] for row in rows if row.get("transport"))
        return {"requests": len(rows), "http_statuses": Counter(row["status"] or "no_headers" for row in rows),
                "classified_503": labels, "transport": transport,
                "complete_contract_responses": peak.quantiles([row["wall_ms"] for row in rows if row["passed"]]),
                "failed_responses": peak.quantiles([row["wall_ms"] for row in rows if not row["passed"]])}

    def summary(self, peak):
        return {**self.summarize(peak, [row for rows in self.events.values() for row in rows]),
                "by_operation": {op: self.summarize(peak, rows) for op, rows in self.events.items()}}


def report_totals(ledger):
    first_outcomes = Counter()
    durable_by_first = Counter()
    for row in ledger:
        first = row["attempts"][0] if row["attempts"] else None
        label = ("not_attempted" if first is None else first.get("completed_status")
                 or first.get("headers_status") or first.get("failure", "no_status"))
        first_outcomes[str(label)] += 1
        if row["durable_rows"] == 1:
            durable_by_first[str(label)] += 1
    return {"planned": len(ledger), "first_outcomes": first_outcomes, "durable_by_first": durable_by_first,
            "durable_exactly_one": sum(row["durable_rows"] == 1 for row in ledger),
            "durable_zero": sum(row["durable_rows"] == 0 for row in ledger),
            "durable_more_than_one": sum(row["durable_rows"] > 1 for row in ledger),
            "lookups": Counter(row["lookup_state"] or row["lookup_status"] or "unconfirmed" for row in ledger),
            "lookup_matches_row": sum(row["lookup_matches_row"] for row in ledger)}


async def measure(peak, base, archive, directory, fixture, pool_size):
    database = directory / "ward.sqlite"
    trace = base.TraceClient()
    trace.plan(fixture)
    requests = Requests()
    active_store = peak.PilotStore(database)
    async with cli(archive, directory) as origin:
        hooks = {"request": [trace.prepare], "response": [trace.receive, requests.headers]}
        limits = httpx.Limits(max_connections=pool_size, max_keepalive_connections=pool_size)
        async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=12, limits=limits,
                                     event_hooks=hooks) as http:
            performer = requests.client_type(peak, trace)(http, origin, peak.POLL_INTERVAL)
            load_before = os.getloadavg()
            started_utc, started = datetime.now(UTC).isoformat(), monotonic()
            for group in fixture:
                await performer.run_round(group)
            duration = monotonic() - started
            ended_utc = datetime.now(UTC).isoformat()
            load_after = os.getloadavg()
        await asyncio.sleep(0.15)
        async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=12) as reconciler:
            lookups = await trace.receipts(reconciler, origin)
    ledger = trace.reconcile(database, lookups)
    allocation = requests.summary(peak)
    warning_count = (directory / "service.log").read_text().count("Exceeded concurrency limit.")
    durable = peak.verify(active_store, fixture)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as sql:
        durable["sqlite_integrity"] = [row[0] for row in sql.execute("PRAGMA integrity_check")]
    output = {**performer.summary(), "pool_size": pool_size, "started_utc": started_utc, "ended_utc": ended_utc,
              "elapsed_s": round(duration, 3), "host_load_before": load_before, "host_load_after": load_after,
              "first_attempt_classification": allocation, "server_concurrency_warnings": warning_count,
              "durability": durable, "reports": report_totals(ledger)}
    write_json(directory / "summary.json", output)
    write_json(directory / "report-ledger.json", ledger)
    return output


async def compare(args):
    archive, output = args.archive.resolve(), args.output.resolve()
    formal = archive / "benchmarks/hospital/shift-peak/peak.py"
    sys.path[:0] = [str(args.worker_harness.resolve()), str(archive), str(formal.parent)]
    import peak
    import run_capacity as base

    if Path(peak.__file__).resolve() != formal or base.seed_identity(formal) != base.PEAK_SHA:
        raise ValueError("Official shift-peak harness differs from the pinned input")
    output.mkdir(parents=True)
    result = {"source": SOURCE, "formal_workload_sha256": base.PEAK_SHA, "workers": 1, "server_limit_concurrency": 32,
              "poll_seconds": peak.POLL_INTERVAL, "fixed_background_cases": peak.BACKGROUND, "rounds": peak.ROUNDS,
              "environment": {"python": platform.python_version(), "system": platform.system(), "release": platform.release(),
                              "machine": platform.machine(), "sqlite": sqlite3.sqlite_version, "nice": os.nice(0),
                              "packages": {name: version(name) for name in ("uvicorn", "starlette", "anyio", "httpx", "httpcore", "h11")}},
              "measurements": []}
    for roles in args.roles:
        seed = output / f"seed-{roles}.sqlite"
        prepared = peak.fixture(peak.PilotStore(seed), roles // 10, peak.ROUNDS)
        with closing(sqlite3.connect(seed)) as sql:
            sql.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        expected_sha = base.seed_identity(seed)

        async def trial(label, pool_size, *, seed=seed, expected_sha=expected_sha, prepared=prepared, roles=roles):
            directory = output / label
            directory.mkdir()
            snapshot = directory / "ward.sqlite"
            shutil.copy2(seed, snapshot)
            if base.seed_identity(snapshot) != expected_sha:
                raise ValueError("Trial seed differs from the sealed source")
            record = await measure(peak, base, archive, directory, copy.deepcopy(prepared), pool_size)
            result["measurements"].append({"trial": label, "roles_mixed": roles, "seed_sha256": expected_sha, **record})
            write_json(output / "summary.json", result)
            print(f"{label}: 503={dict(record['first_attempt_classification']['classified_503'])}, "
                  f"reports={record['reports']['durable_exactly_one']}/{record['reports']['planned']}, "
                  f"failures={dict(record['failures'])}", flush=True)
            return record

        baseline = await trial(f"{roles}-ordinary-a1", FORMAL_POOL)
        if roles == 120 and args.pool_check and baseline["first_attempt_classification"]["classified_503"].get("uvicorn_concurrency"):
            for label, size in (("120-bounded-b1", BOUNDED_POOL), ("120-bounded-b2", BOUNDED_POOL), ("120-ordinary-a2", FORMAL_POOL)):
                await asyncio.sleep(4)
                await trial(label, size)
        if roles != args.roles[-1]:
            await asyncio.sleep(4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--roles", nargs="+", type=int, choices=(20, 60, 120), default=[20, 60, 120])
    parser.add_argument("--worker-harness", type=Path, default=HERE.parent / "worker-capacity")
    parser.add_argument("--pool-check", action="store_true")
    asyncio.run(compare(parser.parse_args()))


if __name__ == "__main__":
    main()
