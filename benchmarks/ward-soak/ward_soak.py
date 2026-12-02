"""Run the real-clock pilot HTTP soak against an isolated source snapshot."""
import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import json
import math
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

HERE = Path(__file__).resolve().parent
SNAPSHOT = HERE / "repo"
sys.path.insert(0, str(SNAPSHOT))

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

LOOPBACK = "127.0.0.1"
SHANGHAI = ZoneInfo("Asia/Shanghai")
SQL = {
    "publish": "SELECT publish_key,id FROM visits",
    "invite": "SELECT request_id,visit_id FROM invitation_requests",
    "report": "SELECT request_id,id FROM followup_checkins",
    "review": "SELECT checkin_id,nurse_id FROM followup_checkin_reviews",
    "transfer": "SELECT request_id,new_owner FROM followup_staff_transfers",
}


def utc():
    return datetime.now(UTC)


def ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for listen in sockets:
            listen.bind((LOOPBACK, 0))
        return [listen.getsockname()[1] for listen in sockets]


class ScenarioFailure(RuntimeError):
    pass


def require(condition, label):
    if not condition:
        raise ScenarioFailure(label)


def origin(port):
    return f"http://{LOOPBACK}:{port}"


def pctl(values, q):
    return round(sorted(values)[math.ceil(q * len(values)) - 1], 2)


def measure(samples):
    by_status = Counter(status for _, status, _ in samples)
    times = [latency for latency, _, _ in samples]
    failures = sum(failed for _, _, failed in samples)
    return {
        "n": len(samples), "unexpected": failures, "unexpected_pct": round(failures * 100 / len(samples), 5),
        "p50_ms": pctl(times, .5), "p95_ms": pctl(times, .95), "max_ms": round(max(times), 2),
        "status": dict(sorted(by_status.items())),
    }


@dataclass
class Worker:
    index: int
    port: int
    process: subprocess.Popen | None = None
    generation: int = 0
    accepting: bool = False


@dataclass
class Actor:
    account: str
    client: httpx.AsyncClient
    route: str
    poll_label: str
    offset: int = 0
    validator: str = ""
    ticks: int = 0


@dataclass
class Run:
    args: argparse.Namespace
    directory: Path
    store: PilotStore
    workers: list[Worker]
    started: float = field(default_factory=time.monotonic)
    started_at: datetime = field(default_factory=utc)
    complete_samples: dict = field(default_factory=lambda: defaultdict(list))
    block_samples: dict = field(default_factory=lambda: defaultdict(list))
    business: Counter = field(default_factory=Counter)
    expected: dict = field(default_factory=lambda: {category: {} for category in SQL})
    planned: dict = field(default_factory=lambda: {category: set() for category in SQL})
    actors: list[Actor] = field(default_factory=list)
    patients: list = field(default_factory=list)
    staff: dict = field(default_factory=lambda: defaultdict(list))
    active: bool = True
    cycle: int = 0
    phase: str = "boot"
    restarts: int = 0
    backups: int = 0

    def event(self, kind, **payload):
        event = {"utc": utc().isoformat(timespec="milliseconds"),
                 "elapsed_s": round(time.monotonic() - self.started, 3), "event": kind, **payload}
        with (self.directory / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")

    def sample(self, label, worker, status, latency, failed):
        item = (latency, status, failed)
        for series in (self.complete_samples, self.block_samples):
            for key in ("_all", label, f"_worker_{worker.index}", f"_{self.phase}"):
                series[key].append(item)
        if failed:
            self.event("unexpected_http", label=label, worker=worker.index, generation=worker.generation,
                       status=status, latency_ms=round(latency, 3), cycle=self.cycle, phase=self.phase)

    async def request(self, actor, method, path, label, *, worker=None, expected=(200,), data=None, headers=None, params=None):
        if worker is None:
            worker = self.workers[actor.ticks % len(self.workers)]
        if not worker.accepting:
            fallback = next((candidate for candidate in self.workers if candidate.accepting), worker)
            if fallback is not worker:
                self.business["poll_failovers"] += 1
            worker = fallback
        started = time.monotonic()
        try:
            response = await actor.client.request(
                method, origin(worker.port) + path, json=data, params=params,
                headers={**(headers or {}), "Origin": origin(worker.port)},
            )
        except httpx.RequestError as error:
            self.sample(label, worker, type(error).__name__, (time.monotonic() - started) * 1000, True)
            return None
        status = response.status_code
        self.sample(label, worker, str(status), (time.monotonic() - started) * 1000, status not in expected)
        return response if status in expected else None

    async def result(self, actor, method, path, label, **options):
        response = await self.request(actor, method, path, label, **options)
        require(response is not None, label + "_transport_or_status")
        return response

    async def call(self, actor, method, path, label, **options):
        return (await self.result(actor, method, path, label, **options)).json()

    async def both(self, actor, path, label, data, status):
        responses = await asyncio.gather(*(
            self.request(actor, "POST", path, label, worker=worker, expected=(status,), data=data)
            for worker in self.workers
        ))
        require(all(response is not None for response in responses), label + "_cross_worker_status")
        return [response.json() for response in responses]

    async def login(self, code, route, label, worker, patient=False):
        client = httpx.AsyncClient(trust_env=False, timeout=4,
                                   limits=httpx.Limits(max_connections=4, max_keepalive_connections=2))
        actor = Actor("", client, route, label, offset=len(self.actors), ticks=len(self.actors))
        self.actors.append(actor)
        session = await self.call(actor, "POST", "/api/invite" if patient else "/api/login",
                                  "login", data={"code": code}, worker=worker)
        actor.account = session["account"]
        client.headers["X-Continu-Actor"] = actor.account
        return actor

    def ledger_plan(self, category, key):
        self.planned[category].add(key)
        self.business[category + "_attempted"] += 1

    def ledger_pass(self, category, key, value):
        self.expected[category][key] = value
        self.business[category + "_verified"] += 1

    async def publish(self, doctor, nurse, label):
        request_id = uuid4().hex
        self.ledger_plan("publish", request_id)
        data = {"label": label, "kind": "check-appointment", "appointment": self.args.appointment,
                "contact": "合成随访", "instruction": "合成医嘱", "provenance": "合成签署",
                "nurse": nurse.account, "request_id": request_id}
        one, two = await self.both(doctor, "/api/visits", "publish_retry", data, 201)
        require(one["id"] == two["id"], "publish_distinct_case_ids")
        self.ledger_pass("publish", request_id, one["id"])
        return one["id"]

    async def seed(self):
        for role, count in (("doctor", 2), ("nurse", 2), ("terminal", 2)):
            for index in range(count):
                account, code = self.store.issue_staff(f"合成{role}-{index}", role)
                actor = await self.login(code, "/api/terminal" if role == "terminal" else "/api/visits",
                                         role + "_poll", self.workers[index])
                require(actor.account == account, "staff_login_account")
                self.staff[role].append(actor)
        for case in range(self.args.patients):
            index = case % 2
            nurse = self.staff["nurse"][index]
            visit = await self.publish(self.staff["doctor"][index], nurse, f"合成病区 Ｃａｆé {case:02}")
            endpoint = "/api/visits/" + visit
            request_id = uuid4().hex
            self.ledger_plan("invite", request_id)
            one, two = await self.both(nurse, endpoint + "/deliver", "invite_retry",
                                       {"revision": "1", "request_id": request_id}, 200)
            codes = [reply["access_code"] for reply in (one, two) if reply["access_code"]]
            require(len(codes) == 1, "invite_exactly_one_code")
            self.ledger_pass("invite", request_id, visit)
            actor = await self.login(codes[0], "/api/visits", "patient_poll", self.workers[1 - index], patient=True)
            self.patients.append((visit, actor))
            await self.result(actor, "GET", endpoint, "patient_initial_detail", worker=self.workers[index])

    async def watch(self, actor, deadline):
        moment = time.monotonic() + actor.offset * self.args.poll_seconds / len(self.actors)
        while self.active and moment < deadline:
            await asyncio.sleep(max(0, moment - time.monotonic()))
            if not self.active or time.monotonic() >= deadline:
                return
            actor.ticks += 1
            headers = {"If-None-Match": actor.validator} if actor.validator else {}
            response = await self.request(actor, "GET", actor.route, actor.poll_label, expected=(200, 304), headers=headers)
            if response is not None and "etag" in response.headers:
                actor.validator = response.headers["etag"]
            moment += self.args.poll_seconds
            # Preserve the configured rate even if the host temporarily stalls.
            if moment < time.monotonic():
                missed = math.ceil((time.monotonic() - moment) / self.args.poll_seconds)
                self.business["poll_slots_skipped"] += missed
                moment += self.args.poll_seconds * missed

    async def search(self, actor, visit, worker, label, *, query=None, validator=None):
        data = {"q": query or visit[:12].upper(), "page": "1"}
        if validator:
            data["validator"] = validator
        return await self.result(actor, "POST", "/api/team/desk-search", label, worker=worker, data=data,
                                 expected=(200, 204) if validator else (200,))

    async def cycle_once(self, cycle):
        visit, patient = self.patients[cycle % len(self.patients)]
        endpoint = "/api/visits/" + visit
        left, right = self.workers
        terminal = self.staff["terminal"][cycle % 2]
        result = await self.search(terminal, visit, left, "terminal_case_search")
        rows = result.json()["visits"]
        require(len(rows) == 1 and rows[0]["id"] == visit and "label" not in rows[0], "terminal_case_projection")
        row = rows[0]
        doctor = next(actor for actor in self.staff["doctor"] if actor.account == row["doctor_id"])
        old = next(actor for actor in self.staff["nurse"] if actor.account == row["nurse_id"])
        incoming = next(actor for actor in self.staff["nurse"] if actor.account != old.account)
        before = await self.search(old, visit, left, "old_nurse_before_transfer")
        require([entry["id"] for entry in before.json()["visits"]] == [visit], "old_nurse_missing_initial_case")
        register = await self.call(doctor, "GET", "/api/team/plan-register", "doctor_plan_register", worker=right,
                                   params={"number": visit[:12].upper()})
        require(register["visit"] == visit and [item["revision"] for item in register["entries"]] == [1],
                "doctor_plan_register_identity")
        old_context = await self.call(old, "GET", endpoint + "/checkins", "nurse_read_checkins", worker=left)
        report_key = uuid4().hex
        self.ledger_plan("report", report_key)
        one, two = await self.both(patient, endpoint + "/checkins", "patient_report_retry",
                                   {"revision": "1", "trend": "same", "body": f"合成耐久近况 {cycle:04d}",
                                    "request_id": report_key, "separate": "1"}, 201)
        require(one["id"] == two["id"], "checkin_distinct_report_ids")
        checkin = one["id"]
        self.ledger_pass("report", report_key, checkin)
        receipt = await self.call(patient, "POST", endpoint + "/checkin-receipt", "patient_checkin_receipt",
                                  worker=right, data={"request_id": report_key, "action": "lookup"})
        require(receipt.get("state") == "recorded" and receipt.get("id") == checkin, "patient_receipt_missing")
        transfer_key = uuid4().hex
        transfer = {"visit": visit, "nurse": incoming.account, "basis": row["nurse_basis"], "request_id": transfer_key}
        self.ledger_plan("transfer", transfer_key)
        replies = await self.both(terminal, "/api/terminal/reassign", "nurse_transfer_retry", transfer, 200)
        require(all(reply == {"saved": True} for reply in replies), "transfer_missing_saved_receipt")
        self.ledger_pass("transfer", transfer_key, incoming.account)
        handoff = await self.call(terminal, "GET", "/api/terminal/reassign-receipt", "nurse_transfer_receipt",
                                  worker=right, params={"role": "nurse", "basis": transfer["basis"], "visit": visit,
                                                        "recipient": incoming.account, "request_id": transfer_key})
        require(handoff == {"saved": True}, "handoff_receipt_missing")
        await self.result(terminal, "POST", "/api/terminal/reassign", "stale_terminal_transfer_rejected",
                          worker=left, expected=(409,), data={**transfer, "request_id": uuid4().hex, "nurse": old.account})
        former = await self.search(old, visit, right, "old_nurse_search_revoked", validator=before.headers["etag"])
        require(former.status_code == 200 and former.json()["total"] == 0, "old_nurse_search_exposes_case")
        await self.result(old, "GET", "/api/team/plan-register", "old_nurse_register_rejected", expected=(404,),
                          worker=right, params={"number": visit})
        await self.result(old, "POST", endpoint + "/checkins/review", "old_nurse_review_rejected", worker=left,
                          expected=(404,), data={"checkin": checkin, "assignment": old_context["reply_draft_scope"]})
        now = await self.search(incoming, visit, left, "incoming_nurse_search")
        require([entry["id"] for entry in now.json()["visits"]] == [visit], "incoming_nurse_missing_case")
        found = await self.call(incoming, "GET", endpoint + "/checkins", "incoming_nurse_reads_report", worker=right)
        require(any(entry["id"] == checkin for entry in found["entries"]), "incoming_nurse_missing_report")
        await self.result(incoming, "POST", endpoint + "/checkins/review", "stale_nurse_write_rejected", worker=left,
                          expected=(409,), data={"checkin": checkin, "assignment": old_context["reply_draft_scope"]})
        self.ledger_plan("review", checkin)
        await self.both(incoming, endpoint + "/checkins/review", "incoming_review_retry",
                        {"checkin": checkin, "assignment": found["reply_draft_scope"]}, 200)
        self.ledger_pass("review", checkin, incoming.account)
        verified = await self.call(doctor, "GET", endpoint + "/checkins", "doctor_verified_review", worker=right)
        require(any(entry["id"] == checkin and entry["reviewed_at"] for entry in verified["entries"]),
                "doctor_missing_nurse_review")
        if cycle % 6 == 0:
            await self.publish(doctor, incoming, f"合成新增计划 {cycle:04d}")
            reference = f"ＣＡＦＥ\u0301 {cycle % len(self.patients):02}"
            probe = await self.search(incoming, visit, right, "unicode_case_search", query=reference)
            require([entry["id"] for entry in probe.json()["visits"]] == [visit], "unicode_case_not_found")
        self.business["cycles_verified"] += 1

    async def spawn(self, worker, client):
        worker.generation += 1
        with (self.directory / f"worker-{worker.index}-{worker.generation}.log").open("wb") as log:
            worker.process = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--worker", str(self.store.path), str(worker.port)],
                cwd=SNAPSHOT, stdout=log, stderr=subprocess.STDOUT,
                env={"PATH": os.defpath, "LANG": "en_US.UTF-8", "PYTHONUNBUFFERED": "1"},
            )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and worker.process.poll() is None:
            try:
                response = await client.get(origin(worker.port) + "/healthz")
                if response.status_code == 200 and response.json() == {"ready": True}:
                    worker.accepting = True
                    self.event("worker_ready", worker=worker.index, generation=worker.generation, pid=worker.process.pid,
                               port=worker.port)
                    return
            except httpx.RequestError:
                pass
            await asyncio.sleep(.10)
        raise ScenarioFailure(f"worker_{worker.index}_startup_failed")

    async def stop(self, worker):
        worker.accepting = False
        if not worker.process or worker.process.poll() is not None:
            return
        worker.process.terminate()
        try:
            await asyncio.to_thread(worker.process.wait, timeout=8)
        except subprocess.TimeoutExpired:
            worker.process.kill()
            await asyncio.to_thread(worker.process.wait)

    async def rolling_restart(self, health_client):
        self.phase = "restarting"
        index = self.restarts % len(self.workers)
        for turn in range(len(self.workers)):
            worker = self.workers[(index + turn) % len(self.workers)]
            peer = next(candidate for candidate in self.workers if candidate is not worker)
            terminal = self.staff["terminal"][0]
            started = time.monotonic()
            self.event("restart_begin", worker=worker.index, generation=worker.generation, pid=worker.process.pid)
            stopping = asyncio.create_task(self.stop(worker))
            try:
                await self.result(terminal, "GET", "/api/terminal", "restart_peer_probe",
                                  worker=peer, expected=(200, 304))
            finally:
                await stopping
            await asyncio.sleep(.5)
            await self.spawn(worker, health_client)
            await self.result(terminal, "GET", "/api/terminal", "restart_replaced_probe", worker=worker, expected=(200, 304))
            self.event("restart_end", worker=worker.index, generation=worker.generation, pid=worker.process.pid,
                       worker_unavailable_ms=round((time.monotonic() - started) * 1000, 2))
            await asyncio.sleep(min(10, self.args.poll_seconds))
        self.restarts += 1
        self.phase = "post_restart"

    def reconcile(self, database, backup=False):
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=4)) as db:
            db.execute("BEGIN")
            integrity_ok = db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            foreign_errors = len(db.execute("PRAGMA foreign_key_check").fetchall())
            counts = {}
            for name, query in SQL.items():
                entries = db.execute(query).fetchall()
                rows = dict(entries)
                planned = self.planned[name]
                confirmed = self.expected[name]
                counts[name] = {
                    "records": len(entries), "planned": len(planned), "confirmed": len(confirmed),
                    "duplicate_keys": len(entries) - len(rows), "missing": len(planned - rows.keys()),
                    "extra": len(rows.keys() - planned),
                    "incorrect_value": sum(rows.get(key) != value for key, value in confirmed.items()),
                    "committed_without_confirmed_response": len((planned & rows.keys()) - confirmed.keys()),
                }
            safeguards = {}
            if backup:
                safeguards = {
                    "sessions": db.execute("SELECT count(*) FROM account_sessions").fetchone()[0],
                    "live_cases": db.execute("SELECT count(*) FROM visits WHERE withdrawn=0").fetchone()[0],
                    "backup_snapshots": db.execute("SELECT count(*) FROM followup_backup_snapshots").fetchone()[0],
                    "snapshot_cases": db.execute("SELECT count(*) FROM followup_backup_cases").fetchone()[0],
                }
            return {"integrity_ok": integrity_ok, "foreign_key_errors": foreign_errors, "tables": counts,
                    "backup_safeguards": safeguards}

    def verify_reconciliation(self, result, backup=False):
        require(result["integrity_ok"] and not result["foreign_key_errors"], "sqlite_integrity")
        for name, stats in result["tables"].items():
            require(not any(stats[key] for key in ("duplicate_keys", "missing", "extra", "incorrect_value",
                                                   "committed_without_confirmed_response")), name + "_ledger_mismatch")
        if backup:
            control = result["backup_safeguards"]
            require(control == {"sessions": 0, "live_cases": 0, "backup_snapshots": 1,
                                "snapshot_cases": len(self.expected["publish"])}, "backup_safety_controls")

    async def backup(self):
        path = self.directory / f"backup-{self.backups + 1}.sqlite"
        began = time.monotonic()
        await asyncio.to_thread(self.store.backup, path)
        proof = await asyncio.to_thread(self.reconcile, path, True)
        self.event("backup_opened", size_bytes=path.stat().st_size,
                   latency_ms=round((time.monotonic() - began) * 1000, 2), **proof)
        self.verify_reconciliation(proof, backup=True)
        self.backups += 1

    def os_metrics(self, pid):
        ps = subprocess.run(["/bin/ps", "-o", "rss=,pcpu=", "-p", str(pid)], capture_output=True, text=True, check=False)
        cells = ps.stdout.strip().split()
        lsof = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-iTCP",
                               "-sTCP:ESTABLISHED", "-F", "f"], capture_output=True, text=True, check=False)
        return {"rss_kib": int(cells[0]) if cells else None, "cpu_pct": float(cells[1]) if cells else None,
                "tcp_established": sum(line.startswith("f") for line in lsof.stdout.splitlines())
                if lsof.returncode in (0, 1) and not lsof.stderr else None}

    async def checkpoint(self, final=False):
        metrics = await asyncio.gather(*(asyncio.to_thread(self.os_metrics, worker.process.pid)
                                         for worker in self.workers if worker.process))
        workers = []
        for worker, measured in zip((worker for worker in self.workers if worker.process), metrics, strict=True):
            workers.append({"worker": worker.index, "pid": worker.process.pid, "generation": worker.generation,
                            "accepting": worker.accepting, **measured})
        db_sizes = {}
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.store.path) + suffix)
            db_sizes[suffix or "main"] = path.stat().st_size if path.exists() else 0
        proof = await asyncio.to_thread(self.reconcile, self.store.path)
        payload = {
            "phase": self.phase, "cycle": self.cycle, "deadline_utc": self.args.deadline.isoformat(),
            "workers": workers, "db_bytes": db_sizes, "business": dict(self.business), "ledger": proof,
            "block": {key: measure(self.block_samples[key]) for key in sorted(self.block_samples)},
            "cumulative": {key: measure(self.complete_samples[key]) for key in sorted(self.complete_samples)},
            "rolling_restarts": self.restarts, "verified_backups": self.backups,
            "skips": self.business.get("poll_slots_skipped", 0), "final": final,
        }
        self.event("sample", **payload)
        partial = self.directory / "progress.tmp"
        partial.write_text(json.dumps({"utc": utc().isoformat(), **payload}, indent=2) + "\n", encoding="utf-8")
        partial.replace(self.directory / "progress.json")
        self.block_samples.clear()

    async def exercise(self):
        self.event("start", pid=os.getpid(), duration_s=self.args.duration, deadline_utc=self.args.deadline.isoformat(),
                   patients=self.args.patients, active_roles=self.args.patients + 6,
                   polling_s=self.args.poll_seconds, business_s=self.args.business_seconds)
        watchers = []
        result = 1
        async with httpx.AsyncClient(trust_env=False, timeout=.5) as health:
            try:
                await asyncio.gather(*(self.spawn(worker, health) for worker in self.workers))
                await self.seed()
                self.phase = "pre_restart"
                active_at = time.monotonic()
                deadline = active_at + min(self.args.duration, (self.args.deadline - utc()).total_seconds())
                self.event("load_started", planned_seconds=round(deadline - active_at, 3))
                watchers = [asyncio.create_task(self.watch(actor, deadline)) for actor in self.actors]
                cycle_at = active_at + 1
                restart_at = active_at + self.args.restart_seconds
                backup_at = active_at + self.args.backup_seconds
                sample_at = active_at + min(self.args.sample_seconds, 10)
                while True:
                    current = time.monotonic()
                    if current >= deadline:
                        break
                    if current >= restart_at:
                        try:
                            await self.rolling_restart(health)
                        except ScenarioFailure as error:
                            self.business["restart_failures"] += 1
                            self.event("restart_failure", check=str(error))
                        restart_at = math.inf
                    elif current >= backup_at:
                        try:
                            await self.backup()
                        except (ScenarioFailure, sqlite3.Error) as error:
                            self.business["backup_failures"] += 1
                            self.event("backup_failure", check=str(error) if isinstance(error, ScenarioFailure) else type(error).__name__)
                        backup_at = math.inf
                    elif current >= cycle_at:
                        self.cycle += 1
                        self.business["cycles_attempted"] += 1
                        try:
                            await self.cycle_once(self.cycle - 1)
                        except (ScenarioFailure, KeyError, ValueError, StopIteration) as error:
                            self.business["cycle_failures"] += 1
                            self.event("cycle_failure", cycle=self.cycle, check=str(error)
                                       if isinstance(error, ScenarioFailure) else type(error).__name__)
                        cycle_at += self.args.business_seconds
                        if cycle_at <= current:
                            self.business["business_slots_skipped"] += 1
                            cycle_at = current + self.args.business_seconds
                    elif current >= sample_at:
                        await self.checkpoint()
                        sample_at = current + self.args.sample_seconds
                    else:
                        await asyncio.sleep(min(deadline, cycle_at, restart_at, backup_at, sample_at) - current)
                self.active = False
                await asyncio.gather(*watchers)
                await self.backup()
                live = await asyncio.to_thread(self.reconcile, self.store.path)
                self.verify_reconciliation(live)
                require(self.restarts == 1 and self.backups == 2, "maintenance_not_completed")
                require(not self.business["cycle_failures"], "business_assertions_failed")
                require(not any(failed for _, _, failed in self.complete_samples["_all"]), "unexpected_http_outcomes")
                result = 0
            except (ScenarioFailure, KeyError, ValueError, sqlite3.Error) as error:
                self.event("failure", phase=self.phase, check=str(error) if isinstance(error, ScenarioFailure) else type(error).__name__)
            finally:
                self.active = False
                for watch in watchers:
                    watch.cancel()
                await asyncio.gather(*watchers, return_exceptions=True)
                await self.checkpoint(final=True)
                for actor in self.actors:
                    await actor.client.aclose()
                await asyncio.gather(*(self.stop(worker) for worker in self.workers))
                self.event("end", exit_code=result)
        return result


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        from uvicorn import run

        path, port = Path(sys.argv[2]), int(sys.argv[3])
        run(create_pilot_app(path, origin=origin(port)), host=LOOPBACK, port=port,
            access_log=False, log_level="warning", timeout_keep_alive=18)
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--duration", type=float, required=True)
    parser.add_argument("--deadline", type=datetime.fromisoformat, required=True)
    parser.add_argument("--patients", type=int, default=12)
    parser.add_argument("--poll-seconds", type=float, default=5)
    parser.add_argument("--business-seconds", type=float, default=50)
    parser.add_argument("--sample-seconds", type=float, default=300)
    parser.add_argument("--restart-seconds", type=float, default=6300)
    parser.add_argument("--backup-seconds", type=float, default=3600)
    args = parser.parse_args()
    args.deadline = args.deadline.astimezone(UTC)
    args.appointment = (utc().astimezone(SHANGHAI).date() + timedelta(days=7)).isoformat()
    if not 2 <= args.patients <= 18 or min(args.duration, args.poll_seconds, args.business_seconds,
                                           args.sample_seconds, args.restart_seconds, args.backup_seconds) <= 0:
        parser.error("require 2 to 18 patients and positive durations")
    path = args.output.resolve()
    if not path.is_relative_to(HERE):
        parser.error("output must be inside the independent snapshot directory")
    path.mkdir(mode=0o700, exist_ok=False)
    os.umask(0o077)
    (path / "pid").write_text(str(os.getpid()) + "\n", encoding="utf-8")
    run = Run(args, path, PilotStore(path / "ward.sqlite"), [Worker(index, port) for index, port in enumerate(ports(2))])
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    return asyncio.run(run.exercise())


if __name__ == "__main__":
    sys.exit(main())
