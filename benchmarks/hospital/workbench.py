"""Compare hospital workbench and register reads on fresh synthetic SQLite copies."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory, gettempdir
from time import perf_counter, sleep
from uuid import uuid4

import httpx

from continucare_v2.pilot_store import PilotStore, local_day

REGISTER = "/api/team/plan-register"


def seed(path, cases):
    store = PilotStore(path)
    staff = {role: store.issue_staff("合成" + role, role) for role in ("doctor", "nurse", "terminal")}
    doctor = store.login(staff["doctor"][1])
    nurse = store.login(staff["nurse"][1])
    appointment = (local_day() + timedelta(days=3)).isoformat()
    for index in range(cases):
        fields = {"kind": "check-appointment", "appointment": appointment, "label": f"合成病例{index:05}",
                  "instruction": "合成随访安排", "provenance": "合成签署", "contact": "010-55550123"}
        visit = store.publish(doctor, fields, uuid4().hex, nurse=staff["nurse"][0])["id"]
        if index == 0:
            target = visit
            for revision in range(1, 13):
                store.replace(doctor, visit, revision, False, fields)
        elif index % 3 == 2:
            invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
            patient = store.login(invite, role="patient")
            store.detail(patient, visit)
            report = store.record_checkin(patient, visit, 1, "worse" if index % 2 else "same", "合成近况", uuid4().hex)
            if index % 6 == 2:
                store.refer_checkin(nurse, visit, report)
    return store, staff, target


def execute_with(repo, args, **options):
    env = {**os.environ, "PYTHONPATH": str(repo)}
    return [sys.executable, str(Path(__file__).resolve()), *map(str, args)], {"cwd": repo, "env": env, **options}


def serve_worker(database, origin, port, observations):
    import uvicorn

    from continucare_v2.pilot import create_pilot_app

    calls = 0
    original = PilotStore.terminal_status

    def counted(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        return original(self, *args, **kwargs)

    PilotStore.terminal_status = counted
    app = create_pilot_app(database, origin=origin)
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def record(application):
        try:
            async with lifespan(application):
                yield
        finally:
            observations.write_text(str(calls))

    app.router.lifespan_context = record
    uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, log_level="warning")


@contextmanager
def server(repo, database, observations):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    command, options = execute_with(repo, ["--worker", database, origin, port, observations])
    process = subprocess.Popen(command, **options)
    try:
        with httpx.Client(base_url=origin, trust_env=False, timeout=0.5) as api:
            for _ in range(100):
                try:
                    if api.get("/preparation").status_code == 200:
                        break
                except httpx.TransportError:
                    sleep(0.05)
            else:
                raise RuntimeError("Local workbench did not start")
        yield origin
    finally:
        process.terminate()
        if process.wait(timeout=12) not in (0, -15):
            raise RuntimeError("Local workbench did not stop cleanly")


def register_probe(database, visit):
    from continucare_v2.pilot_plan_register import read_plan_register

    store = PilotStore(database)
    terminal = store.issue_staff("合成查询计划检查", "terminal")
    session = store.login(terminal[1])
    traced = []
    original = store.connect

    def listen(*args, **kwargs):
        db = original(*args, **kwargs)
        db.set_trace_callback(traced.append)
        return db

    store.connect = listen
    lookup = read_plan_register(store, session, "", visit[:12])
    statement = next(sql for sql in traced if "FROM visits v" in sql and "GLOB" in sql)
    store.connect = original
    steps = 0
    def count():
        nonlocal steps
        steps += 1

    with store.tx() as db:
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + statement)]
        db.set_progress_handler(count, 100)
        db.execute(statement).fetchall()
    print(json.dumps({"returned": len(lookup["entries"]), "query_plan": plan, "vm_steps_lower_bound": steps * 100}))


def read(api, path, status, *, headers=None, params=None):
    start = perf_counter()
    result = api.get(path, headers=headers, params=params)
    elapsed = (perf_counter() - start) * 1000
    if result.status_code != status:
        raise RuntimeError(f"{path} returned {result.status_code}, expected {status}")
    return result, elapsed


def summary(measurements):
    durations = sorted(observed for _, observed in measurements)
    return {"n": len(measurements), "p50_ms": round(median(durations), 2),
            "p95_ms": round(durations[ceil(len(durations) * 0.95) - 1], 2),
            "response_bytes": sorted({len(response.content) for response, _ in measurements})}


@contextmanager
def signed_in(origin, staff):
    with httpx.Client(base_url=origin, trust_env=False, timeout=20) as api:
        result = api.post("/api/login", headers={"Origin": origin}, json={"code": staff[1]})
        result.raise_for_status()
        api.headers["X-Continu-Actor"] = staff[0]
        yield api


def active_reads(repo, path, result_file, staff, target, cases, repeats, polls):
    results = {}
    with server(repo, path, result_file) as origin:
        for role in ("doctor", "nurse", "terminal"):
            queue = "/api/terminal" if role == "terminal" else "/api/visits"
            with signed_in(origin, staff[role]) as api:
                initial, _ = read(api, queue, 200)
                assert len(initial.json()["visits"]) == cases
                tag = {"If-None-Match": initial.headers["etag"]}
                results[role] = {
                    "home": summary([read(api, queue, 200) for _ in range(repeats)]),
                    "conditional": summary([read(api, queue, 304, headers=tag) for _ in range(repeats)]),
                }
                if role == "terminal":
                    params = {"number": target[:12].upper()}
                    results["active_register"] = summary([read(api, REGISTER, 200, params=params) for _ in range(repeats)])
                    if polls:
                        observed = []
                        started = perf_counter()
                        for index in range(1, polls + 1):
                            sleep(max(0, started + 5 * index - perf_counter()))
                            observed.append(read(api, queue, 304, headers=tag))
                        results["five_second_poll"] = {**summary(observed),
                                                         "latencies_ms": [round(ms, 2) for _, ms in observed]}
    results["terminal_full_projections"] = int(result_file.read_text())
    return results


def internal_path(value, *, existing=True):
    path = Path(value).resolve(strict=existing)
    root = path.parent
    if (root.parent != Path(gettempdir()).resolve()
            or not root.name.startswith("continucare-workbench-benchmark-")
            or not (root / ".synthetic-workbench").is_file()):
        raise ValueError("Internal worker accepts only the benchmark's new temporary directory")
    return path


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        database, origin, port, observations = sys.argv[2:]
        return serve_worker(internal_path(database), origin, int(port), internal_path(observations, existing=False))
    if len(sys.argv) > 1 and sys.argv[1] == "--probe":
        database, visit = sys.argv[2:]
        return register_probe(internal_path(database), visit)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--cases", type=int, nargs="+", default=(100, 1000, 3000))
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--polls", type=int, default=0, help="5-second polls per variant and case count")
    parser.add_argument("--candidate-first", action="store_true")
    args = parser.parse_args()
    if any(not 1 <= count <= 5000 for count in args.cases) or not 1 <= args.repeats <= 100 or not 0 <= args.polls <= 30:
        parser.error("cases must be 1–5000, repeats 1–100, polls 0–30")
    variants = [("baseline", args.baseline.resolve()), ("candidate", args.candidate.resolve())]
    if args.candidate_first:
        variants.reverse()
    report = {}
    with TemporaryDirectory(prefix="continucare-workbench-benchmark-") as temporary:
        root = Path(temporary)
        (root / ".synthetic-workbench").touch()
        for cases in args.cases:
            store, staff, target = seed(root / f"seed-{cases}.sqlite", cases)
            archive = root / f"stopped-{cases}.sqlite"
            store.backup(archive)
            restored_staff = PilotStore(archive).issue_staff("合成备份终端", "terminal")
            report[cases] = {}
            for label, repo in variants:
                active = root / f"{label}-{cases}.sqlite"
                stopped = root / f"{label}-stopped-{cases}.sqlite"
                observations = root / f"{label}-{cases}.count"
                shutil.copy2(store.path, active)
                shutil.copy2(archive, stopped)
                result = active_reads(repo, active, observations, staff, target, cases, args.repeats, args.polls)
                with server(repo, stopped, observations) as origin, signed_in(origin, restored_staff) as api:
                    first, _ = read(api, REGISTER, 200, params={"number": target[:12]})
                    assert first.json()["backup_stopped"]
                    result["stopped_register"] = summary([
                        read(api, REGISTER, 200, params={"number": target[:12]}) for _ in range(args.repeats)
                    ])
                command, options = execute_with(repo, ["--probe", stopped, target], capture_output=True, text=True)
                result["stopped_register_sql"] = json.loads(subprocess.run(command, check=True, **options).stdout)
                report[cases][label] = result
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
