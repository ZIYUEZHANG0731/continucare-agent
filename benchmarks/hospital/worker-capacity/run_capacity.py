"""Run the frozen hospital peak contract through one or two Uvicorn workers."""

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
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from time import monotonic, process_time

import httpx

HERE = Path(__file__).resolve().parent
SOURCE = "03e2b7e6a827e5be508aece0de6e2bb1c6f53b56"
PEAK_SHA = "1ef2dc866f9a77ae684e0e5f176d5fb6f40e4a91a00c32d1005db00db0cf7948"
ACTIVE = ContextVar("active_peak_request", default=None)
ORDER = (1, 2, 2, 1)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


class TraceClient:
    def __init__(self):
        self.attempts = defaultdict(list)
        self.reports = {}

    async def prepare(self, request):
        active = ACTIVE.get()
        if not active:
            return
        operation, trace = active
        request.headers["X-Capacity-Operation"] = operation
        if not trace:
            return
        request.headers["X-Capacity-Report"] = trace["attempt"]
        trace["body_bytes"] = len(request.content)

        async def trace_event(name, _info):
            trace["transport_events"].append([name, monotonic()])

        request.extensions["trace"] = trace_event

    async def receive(self, response):
        active = ACTIVE.get()
        if active and (trace := active[1]):
            trace["headers_status"] = response.status_code

    def peak_type(self, peak):
        tracer = self

        class TracedPeak(peak.Peak):
            async def body(self, actor, op, path, **options):
                value = await super().body(actor, op, path, **options)
                if op == "patient_history":
                    # The archived application added the exact version to its displayed history.
                    entries = value["entries"]
                    peak.check(len(entries) == 1 and entries[0].get("revision") == 1,
                               "wrong_patient_history_revision")
                    value = value | {"entries": [{key: cell for key, cell in entries[0].items() if key != "revision"}]}
                return value

            async def request(self, actor, op, path, **options):
                report = None
                if op in {"submit_report", "replay_report"}:
                    spec = tracer.reports[options["payload"]["request_id"]]
                    attempts = tracer.attempts[spec["label"]]
                    report = {"attempt": f"{spec['label']}-{len(attempts) + 1}", "operation": op,
                              "started": monotonic(), "transport_events": []}
                    attempts.append(report)
                token = ACTIVE.set((op, report))
                try:
                    response = await super().request(actor, op, path, **options)
                    if report:
                        report["completed_status"] = response.status_code
                        report["response_id"] = response.json().get("id")
                    return response
                except peak.ContractError as error:
                    if report:
                        report["failure"] = str(error)
                    raise
                finally:
                    if report:
                        report["ended"] = monotonic()
                    ACTIVE.reset(token)

        return TracedPeak

    def plan(self, rounds):
        for group in rounds:
            for work in group:
                for key, visit in (("report", work.near), ("routine", work.routine)):
                    self.reports[work.keys[key]] = {
                        "label": f"R{work.round_number + 1}L{work.lane.key:02d}-{key}", "visit": visit,
                    }

    async def receipts(self, client, origin):
        ledger = []
        for request_id, spec in self.reports.items():
            visit, label = spec["visit"], spec["label"]
            headers = {"Cookie": f"continucare_pilot={visit.patient.token}", "Origin": origin,
                       "X-Continu-Actor": visit.patient.id, "X-Capacity-Operation": "post_run_receipt"}
            status, state, found, error = None, None, None, None
            try:
                reply = await client.post(visit.api + "/checkin-receipt", headers=headers,
                                          json={"request_id": request_id, "action": "lookup"})
                status = reply.status_code
                if status == 200:
                    content = reply.json()
                    state, found = content.get("state"), content.get("id")
            except (httpx.TransportError, ValueError) as problem:
                error = type(problem).__name__
            row = {"report": label, "attempts": self.attempts[label], "lookup_status": status,
                   "lookup_state": state, "lookup_error": error}
            ledger.append((row, request_id, visit, found))
        return ledger

    @staticmethod
    def reconcile(database, lookups):
        ledger = []
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            for row, request_id, visit, found in lookups:
                rows = db.execute("SELECT id,by_patient FROM followup_checkins WHERE visit_id=? AND request_id=?",
                                  (visit.id, request_id)).fetchall()
                row["durable_rows"] = len(rows)
                row["lookup_matches_row"] = rows == [(found, visit.patient.id)]
                for attempt in row["attempts"]:
                    original = attempt.pop("response_id", None)
                    attempt["client_receipt_matches"] = rows == [(original, visit.patient.id)]
                ledger.append(row)
        return ledger


@asynccontextmanager
async def server(archive, directory, workers):
    logfile = directory / "service.log"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, logfile.open("wb") as log:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        fd = listener.fileno()
        environment = {
            **os.environ,
            "PYTHONPATH": str(archive),
            "PYTHONDONTWRITEBYTECODE": "1",
            "CONTINUCARE_BENCH_DIRECTORY": str(directory),
            "CONTINUCARE_BENCH_ORIGIN": origin,
        }
        command = [sys.executable, str(HERE / "worker_server.py"), str(fd), str(workers)]
        process = await asyncio.create_subprocess_exec(*command, cwd=archive, stdout=log, stderr=log,
                                                      env=environment, pass_fds=(fd,), start_new_session=True)
        listener.close()
        try:
            async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=1) as prober:
                deadline = monotonic() + 20
                while monotonic() < deadline and process.returncode is None:
                    if len(tuple(directory.glob("ready-*"))) == workers:
                        try:
                            reply = await prober.get("/healthz")
                            if reply.status_code == 200 and reply.json() == {"ready": True}:
                                break
                        except httpx.TransportError:
                            pass
                    await asyncio.sleep(0.04)
                else:
                    raise RuntimeError(f"Uvicorn startup failed. See {logfile}")
            yield origin
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=12)
                except TimeoutError:
                    os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
                    raise RuntimeError(f"Uvicorn shutdown timed out. See {logfile}") from None
            if process.returncode not in (0, -signal.SIGTERM):
                raise RuntimeError(f"Uvicorn exited with {process.returncode}. See {logfile}")


def seed_identity(path):
    return sha256(path.read_bytes()).hexdigest()


def nearest_cpu(samples, timestamp):
    return min(samples, key=lambda row: abs(row[0] - timestamp))[1]


def summarize_workers(peak, pids, started, ended):
    errors = defaultdict(int)
    offloads = defaultdict(lambda: defaultdict(list))
    sql = defaultdict(list)
    samples = {}
    server_cpu_s = 0
    for pid, info in pids.items():
        for name, n in info["sqlite_errors"].items():
            errors[name] += n
        for op, function, ts, queued, wall, cpu in info["thread_work"]:
            if started <= ts <= ended:
                offloads[op][function].append((queued, wall, cpu))
        for op, ts, begin, hold, outcome in info["transactions"]:
            if started <= ts <= ended:
                sql[op].append((begin, hold, outcome))
        rows = info["samples"]
        selected = [row for row in rows if started <= row[0] <= ended]
        cpu = nearest_cpu(rows, ended) - nearest_cpu(rows, started)
        server_cpu_s += cpu
        samples[pid] = {
            "n": len(selected), "cpu_s": round(cpu, 3), "thread_tokens": info["tokens"],
            "thread_tokens_occupied_max": max(row[3] for row in selected),
            "thread_tasks_waiting_max": max(row[4] for row in selected),
            "thread_tasks_waiting_sample_percent": round(100 * sum(row[4] > 0 for row in selected) / len(selected), 1),
            "event_loop_lag_ms": peak.quantiles([row[2] * 1000 for row in selected]),
            "requests_by_operation": dict(Counter(op for op, ts in info["requests"] if started <= ts <= ended)),
        }
    all_sql = [row for rows in sql.values() for row in rows]

    def sql_stats(rows):
        return {
            "begin_ms": peak.quantiles([row[0] * 1000 for row in rows]),
            "through_commit_ms": peak.quantiles([row[1] * 1000 for row in rows if row[1] is not None]),
            "outcomes": dict(Counter(row[2] for row in rows)),
        }

    return {
        "worker_cpu_s": round(server_cpu_s, 3),
        "workers": samples,
        "thread_offloads": {
            op: {fn: {label: peak.quantiles([row[index] * 1000 for row in rows])
                      for index, label in enumerate(("queue_ms", "thread_wall_ms", "thread_cpu_ms"))}
                 for fn, rows in functions.items()} for op, functions in offloads.items()
        },
        "sqlite": {"native_errors": dict(errors), "total": sql_stats(all_sql),
                   "operations": {op: sql_stats(rows) for op, rows in sql.items()}},
    }


async def measure(peak, archive, output, store, rounds, controls, workers):
    trace = TraceClient()
    trace.plan(rounds)
    async with server(archive, output, workers) as origin:
        events = {"request": [trace.prepare], "response": [trace.receive]}
        limits = httpx.Limits(max_connections=128, max_keepalive_connections=128)
        async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=12, limits=limits,
                                     event_hooks=events) as client:
            task = trace.peak_type(peak)(client, origin, peak.POLL_INTERVAL)
            before = os.getloadavg()
            started_iso = datetime.now(UTC).isoformat()
            started, client_cpu = monotonic(), process_time()
            for group in rounds:
                await task.run_round(group)
            ended, client_cpu = monotonic(), process_time() - client_cpu
            ended_iso = datetime.now(UTC).isoformat()
            after = os.getloadavg()
            await asyncio.sleep(0.15)
            lookups = await trace.receipts(client, origin)
    ledger = trace.reconcile(store.path, lookups)
    pids = {str(item["pid"]): item for file in sorted(output.glob("worker-*.json"))
            if (item := json.loads(file.read_text()))}
    if len(pids) != workers:
        raise RuntimeError(f"Expected evidence from {workers} workers, found {len(pids)}")
    measured = summarize_workers(peak, pids, started, ended)
    reports = {}
    for pid, info in pids.items():
        for seen in info["reports"]:
            if seen["attempt"] in reports:
                raise RuntimeError("Duplicate report attempt marker")
            reports[seen["attempt"]] = {"worker": pid, **seen}
    for row in ledger:
        for attempt in row["attempts"]:
            attempt["server"] = reports.pop(attempt["attempt"], None)
    if reports:
        raise RuntimeError("Unmatched server report attempts")
    durability = peak.verify(store, rounds)
    with closing(sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True)) as db:
        durability["sqlite_integrity"] = [row[0] for row in db.execute("PRAGMA integrity_check")]
    summary = task.summary()
    lost = [row["report"] for row in ledger if row["durable_rows"] != 1 or not row["lookup_matches_row"]]
    counts = summary["categories"]
    roles_ok = all(all(group[k] == group[k.replace("_expected", "_passed")] for k in list(group) if k.endswith("_expected"))
                   for group in summary["roles"].values())
    durable = not any(durability[k] for k in ("missing", "duplicate", "wrong", "foreign_key_errors"))
    passed = (not summary["failures"] and roles_ok and durable and not lost and
              not measured["sqlite"]["native_errors"] and durability["sqlite_integrity"] == ["ok"] and
              counts["read"]["p95"] <= peak.READ_P95_MS and counts["write"]["p95"] <= peak.WRITE_P95_MS)
    result = {**controls, **summary, "worker_count": workers, "started_utc": started_iso, "ended_utc": ended_iso,
              "host_load_before": before, "host_load_after": after, "elapsed_s": round(ended - started, 3),
              "client_cpu_s": round(client_cpu, 3), **measured, "durability": durability,
              "report_ledger_unconfirmed": lost, "passes_reference": passed}
    write_json(output / "summary.json", result)
    write_json(output / "report-ledger.json", ledger)
    return result


async def compare(args):
    archive, runs = args.archive.resolve(), args.output.resolve()
    peak_path = archive / "benchmarks/hospital/shift-peak/peak.py"
    if seed_identity(peak_path) != PEAK_SHA:
        raise ValueError("Formal benchmark checksum differs from the frozen revision")
    sys.path[:0] = [str(archive), str(peak_path.parent)]
    import peak

    if Path(peak.__file__).resolve() != peak_path:
        raise ValueError("Unexpected benchmark import location")
    roles, n_rounds = (10, 1) if args.smoke else (120, peak.ROUNDS)
    store_type = peak.PilotStore
    runs.mkdir(parents=True)
    seed = runs / "seed.sqlite"
    fixture = peak.fixture(store_type(seed), roles // 10, n_rounds)
    with closing(sqlite3.connect(seed)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    before = seed_identity(seed)
    controls = {"roles_mixed": roles, "rounds": n_rounds, "background_cases": peak.BACKGROUND,
                "poll_seconds": peak.POLL_INTERVAL, "seed_sha256": before}
    order = (1, 2) if args.smoke else ORDER
    combined = {"source": SOURCE, "formal_benchmark_sha256": PEAK_SHA, "order": order,
                "environment": {"machine": platform.machine(), "system": platform.system(), "os_release": platform.release(),
                                "logical_cpus": os.cpu_count(), "python": platform.python_version(),
                                "sqlite": sqlite3.sqlite_version, "nice": os.nice(0),
                                "packages": {name: version(name) for name in ("uvicorn", "starlette", "anyio", "httpx", "httpcore", "h11")}},
                "measurements": []}
    for trial, workers in enumerate(order, 1):
        label = f"{trial:02d}-workers-{workers}"
        directory = runs / label
        directory.mkdir()
        snapshot = directory / "ward.sqlite"
        shutil.copy2(seed, snapshot)
        if seed_identity(snapshot) != before:
            raise ValueError("Trial did not receive the identical SQLite seed")
        result = await measure(peak, archive, directory, store_type(snapshot), copy.deepcopy(fixture), controls, workers)
        combined["measurements"].append({"trial": label, **result})
        write_json(runs / "summary.json", combined)
        counts = result["categories"]
        print(f"{label}: read {counts['read']['p95']} ms, write {counts['write']['p95']} ms, "
              f"failures {dict(result['failures'])}, reference passed {result['passes_reference']}", flush=True)
        if trial < len(order):
            await asyncio.sleep(4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true", help="Verify the harness at 10 roles and one round per arm")
    asyncio.run(compare(parser.parse_args()))


if __name__ == "__main__":
    main()
