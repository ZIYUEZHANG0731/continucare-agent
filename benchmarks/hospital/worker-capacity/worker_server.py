"""Benchmark-only Uvicorn factory and process-local instrumentation."""

import asyncio
import json
import os
import re
import socket
import sqlite3
import sys
from collections import Counter
from contextlib import suppress
from contextvars import ContextVar
from pathlib import Path
from time import monotonic, process_time, thread_time

import anyio.to_thread
import uvicorn
from continucare_v2 import pilot
from uvicorn.supervisors import Multiprocess

OPERATION = ContextVar("operation", default="background")
TRACE = ContextVar("report_trace", default=None)
LABEL = re.compile(rb"[A-Za-z0-9_-]{1,80}")


def benchmark_header(scope, key, default):
    value = next((value for name, value in scope["headers"] if name == key), None)
    return value.decode("ascii") if value and LABEL.fullmatch(value) else default


class Meter:
    def __init__(self, directory):
        self.directory = directory
        self.pid = os.getpid()
        self.sqlite_errors = []
        self.transactions = []
        self.offloads = []
        self.samples = []
        self.reports = []
        self.requests = []

    def sql_hook(self):
        meter = self
        connect = sqlite3.connect

        class ObservedConnection(sqlite3.Connection):
            acquired = None

            def execute(self, sql, parameters=()):
                started = monotonic() if sql == "BEGIN IMMEDIATE" else None
                try:
                    result = super().execute(sql, parameters)
                except sqlite3.Error as error:
                    name = getattr(error, "sqlite_errorname", type(error).__name__)
                    meter.sqlite_errors.append(name)
                    if started is not None:
                        meter.transactions.append([OPERATION.get(), started, monotonic() - started, None, name])
                    raise
                if started is not None:
                    self.acquired = started, monotonic()
                return result

            def __exit__(self, exc_type, exc, traceback):
                outcome = "commit" if exc_type is None else "rollback"
                acquired = self.acquired
                self.acquired = None
                try:
                    return super().__exit__(exc_type, exc, traceback)
                except sqlite3.Error as error:
                    outcome = getattr(error, "sqlite_errorname", type(error).__name__)
                    meter.sqlite_errors.append(outcome)
                    raise
                finally:
                    if acquired:
                        started, locked = acquired
                        meter.transactions.append([OPERATION.get(), started, locked - started, monotonic() - locked, outcome])

        def observed_connect(*args, **kwargs):
            return connect(*args, **{**kwargs, "factory": ObservedConnection})

        sqlite3.connect = observed_connect

    def thread_hook(self):
        original = pilot.run_in_threadpool

        async def observe(fn, *args, **kwargs):
            enqueued = monotonic()
            operation, name = OPERATION.get(), fn.__name__
            report = TRACE.get()

            def run(*inner_args, **inner_kwargs):
                started, cpu = monotonic(), thread_time()
                result = "returned"
                try:
                    return fn(*inner_args, **inner_kwargs)
                except Exception as error:
                    result = type(error).__name__
                    raise
                finally:
                    finished = monotonic()
                    self.offloads.append([operation, name, enqueued, started - enqueued, finished - started,
                                          thread_time() - cpu])
                    if report is not None and name == "record_checkin":
                        report["store"] = {"started": started, "finished": finished, "outcome": result}

            return await original(run, *args, **kwargs)

        pilot.run_in_threadpool = observe

    async def sample(self, limiter):
        interval = 0.1
        expected = monotonic()
        while True:
            now = monotonic()
            stats = limiter.statistics()
            self.samples.append([now, process_time(), max(0.0, now - expected),
                                 stats.borrowed_tokens, stats.tasks_waiting])
            expected = now + interval
            await asyncio.sleep(interval)

    def lifespan(self, app, scope, receive, send):
        async def run():
            sampler = None

            async def save():
                nonlocal sampler
                if sampler is None:
                    return
                sampler.cancel()
                with suppress(asyncio.CancelledError):
                    await sampler
                sampler = None
                value = {"pid": self.pid, "tokens": self.tokens, "samples": self.samples,
                         "thread_work": self.offloads, "transactions": self.transactions,
                         "sqlite_errors": Counter(self.sqlite_errors), "reports": self.reports,
                         "requests": self.requests}
                (self.directory / f"worker-{self.pid}.json").write_text(json.dumps(value))

            async def lifecycle(message):
                nonlocal sampler
                kind = message["type"]
                if kind == "lifespan.startup.complete":
                    limiter = anyio.to_thread.current_default_thread_limiter()
                    self.tokens = limiter.total_tokens
                    sampler = asyncio.create_task(self.sample(limiter))
                    (self.directory / f"ready-{self.pid}").touch(exist_ok=False)
                elif kind == "lifespan.shutdown.complete":
                    await save()
                await send(message)

            try:
                await app(scope, receive, lifecycle)
            finally:
                await save()

        return run()

    async def http(self, app, scope, receive, send):
        operation = benchmark_header(scope, b"x-capacity-operation", "unmetered")
        marker = benchmark_header(scope, b"x-capacity-report", None)
        self.requests.append([operation, monotonic()])
        report = None
        if marker:
            report = {"attempt": marker, "started": monotonic(), "body_bytes": 0}
            self.reports.append(report)
        operation_token, trace_token = OPERATION.set(operation), TRACE.set(report)

        async def observed_receive():
            message = await receive()
            if message["type"] == "http.request":
                report["body_bytes"] += len(message.get("body", b""))
                if not message.get("more_body", False):
                    report["body_complete"] = monotonic()
            elif message["type"] == "http.disconnect":
                report["disconnect"] = monotonic()
            return message

        async def observed_send(message):
            await send(message)
            if message["type"] == "http.response.start":
                report["response_status"] = message["status"]
                report["response_start"] = monotonic()
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                report["response_end"] = monotonic()

        try:
            await app(scope, observed_receive if report else receive, observed_send if report else send)
        except Exception as error:
            if report:
                report["failure"] = type(error).__name__
            raise
        finally:
            OPERATION.reset(operation_token)
            TRACE.reset(trace_token)


def create():
    directory = Path(os.environ["CONTINUCARE_BENCH_DIRECTORY"])
    app = pilot.create_pilot_app(directory / "ward.sqlite", origin=os.environ["CONTINUCARE_BENCH_ORIGIN"])
    meter = Meter(directory)
    meter.sql_hook()
    meter.thread_hook()

    async def measured(scope, receive, send):
        if scope["type"] == "lifespan":
            await meter.lifespan(app, scope, receive, send)
        elif scope["type"] == "http":
            await meter.http(app, scope, receive, send)
        else:
            await app(scope, receive, send)

    return measured


def serve(fd, workers):
    # Inherit the reserved TCP socket so both arms use the same listener setup.
    config = uvicorn.Config("worker_server:create", factory=True, workers=workers, ws="none",
                            log_level="warning", access_log=False, loop="asyncio", http="h11")
    with socket.socket(fileno=fd) as listener:
        if workers == 1:
            uvicorn.Server(config).run(sockets=[listener])
        else:
            Multiprocess(config, sockets=[listener]).run()


if __name__ == "__main__":
    serve(int(sys.argv[1]), int(sys.argv[2]))
