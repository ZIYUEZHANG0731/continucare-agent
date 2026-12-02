"""Exercise normal hospital work at three active-user levels over real loopback HTTP."""

import argparse
import asyncio
import json
import os
import platform
import socket
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, perf_counter, process_time, sleep
from unittest.mock import patch
from uuid import uuid4

import httpx
import uvicorn
from continucare_v2.terminal_wire_experiment import FORMAT_HEADER, OWNER_SETS, STAGES

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day

REGISTER = "/api/team/plan-register"
TERMINAL = "/api/terminal"
SHIFT = TERMINAL + "/reassign"
VISITS = "/api/visits"
BACKGROUND = 300
ROUNDS = 3
POLL_INTERVAL = 5.0
READ_P95_MS = 1_500
WRITE_P95_MS = 2_500
REPLY = "合成随访回复，已核对该条记录。"
REPORT = "合成随访近况，供操作回放。"
WIRE_MODES = ("identity", "gzip", "compact", "compact-gzip")
WIRE = "identity"


def fixture_headers():
    return {"Accept-Encoding": "gzip" if "gzip" in WIRE else "identity",
            **({FORMAT_HEADER: OWNER_SETS} if "compact" in WIRE else {})}


def client_payload(response):
    value = response.json()
    if isinstance(value, dict) and "eligible_owner_sets" in value:
        groups = value.pop("eligible_owner_sets")
        for row in value["visits"]:
            row["eligible_owner_ids"] = groups[row.pop("eligible_owner_set")]
    return value


def stage_summary():
    return {stage: {"wall_ms": quantiles([sample[0] for sample in samples]),
                    "cpu_ms": quantiles([sample[1] for sample in samples])}
            for stage, samples in STAGES.items()}


@dataclass(frozen=True)
class Actor:
    id: str
    token: str
    label: str
    role: str


@dataclass(frozen=True)
class Visit:
    id: str
    patient: Actor | None = None

    @property
    def api(self):
        return f"{VISITS}/{self.id}"


@dataclass
class Lane:
    key: int
    terminal: Actor
    plan_doctor: Actor
    reply_doctor: Actor
    outgoing: Actor
    incoming: Actor
    triage: Actor

    @property
    def staff(self):
        return (self.terminal, self.plan_doctor, self.reply_doctor, self.outgoing, self.incoming, self.triage)


@dataclass
class Work:
    lane: Lane
    round_number: int
    history: Visit
    near: Visit
    routine: Visit
    prior: Visit
    handoff: Visit
    prior_report: str
    earlier_date: str
    later_date: str
    initial_signed_at: str
    primer: dict
    keys: dict = field(default_factory=lambda: {key: uuid4().hex for key in (
        "publish", "report", "routine", "signature", "handoff",
    )})
    milestones: dict = field(default_factory=lambda: {key: asyncio.Event() for key in (
        "displayed", "revised", "reported", "referred", "signed", "transferred",
    )})
    observed: dict = field(default_factory=dict)

    @property
    def replay(self):
        return (self.lane.key + self.round_number) % 4 == 1


class ContractError(RuntimeError):
    """A failed expected application outcome with a nonidentifying label."""


def check(condition, label):
    if not condition:
        raise ContractError(label)


def actor(store, role, label):
    id_, code = store.issue_staff(label, role)
    return Actor(id_, store.login(code), label, role)


def fixture(store, groups, rounds):
    background_doctor = actor(store, "doctor", "合成排队医生")
    background_nurse = actor(store, "nurse", "合成排队护士")
    today = local_day()
    base_date, later_date = ((today + timedelta(days=offset)).isoformat() for offset in (4, 9))
    primer = {
        "kind": "check-appointment", "label": "合成随访", "instruction": "合成随访安排。",
        "provenance": "合成授权签发", "contact": "合成科室", "appointment": base_date,
    }

    def publish(doctor, nurse, *, invite=False, versions=1):
        visit = store.publish(doctor.token, primer, uuid4().hex, nurse=nurse.id)["id"]
        for version in range(1, versions):
            store.replace(doctor.token, visit, version, False, {**primer, "appointment": later_date})
        if not invite:
            return Visit(visit)
        code = store.release_invitation(nurse.token, visit, versions, uuid4().hex)
        token = store.login(code, role="patient")
        return Visit(visit, Actor(store.session_account(token), token, "合成患者", "patient"))

    for _ in range(BACKGROUND):
        publish(background_doctor, background_nurse)
    lanes = [
        Lane(index, *(actor(store, role, f"合成{index:02d}号{label}") for role, label in (
            ("terminal", "终端"), ("doctor", "计划医生"), ("doctor", "回复医生"),
            ("nurse", "早班护士"), ("nurse", "接班护士"), ("nurse", "分诊护士"),
        ))) for index in range(groups)
    ]
    prepared = [[] for _ in range(rounds)]
    for number, group in enumerate(prepared):
        for team in lanes:
            history = publish(team.plan_doctor, team.outgoing, invite=True)
            near = publish(team.reply_doctor, team.triage, invite=True)
            routine = publish(team.plan_doctor, team.triage, invite=True)
            prior = publish(team.reply_doctor, team.triage, invite=True)
            handoff = publish(team.plan_doctor, team.outgoing, versions=21)
            prior_report = store.record_checkin(prior.patient.token, prior.id, 1, "same", REPORT, uuid4().hex)
            store.refer_checkin(team.triage.token, prior.id, prior_report)
            store.reply_checkin(team.reply_doctor.token, prior.id, prior_report, REPLY)
            with store.tx() as db:
                initial_signed_at = db.execute(
                    "SELECT published_at FROM plans WHERE visit_id=? AND revision=1", (history.id,),
                ).fetchone()[0]
            group.append(Work(team, number, history, near, routine, prior, handoff, prior_report,
                              base_date, later_date, initial_signed_at, primer))
    return prepared


@contextmanager
def server(path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_pilot_app(path, origin=origin)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False, ws="none"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 8
            while not server.started:
                if not worker.is_alive() or monotonic() > deadline:
                    raise RuntimeError("Synthetic pilot failed to start on loopback")
                sleep(0.02)
            yield origin
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            if worker.is_alive():
                raise RuntimeError("Synthetic pilot did not stop")


class Storage:
    def __init__(self):
        self.collect = False
        self.errors = Counter()
        self.write_lock_ms = []
        self.write_busy = []

    @contextmanager
    def observe(self):
        connect, tx = sqlite3.connect, PilotStore.tx
        meter = self

        class Connection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                try:
                    return super().execute(sql, parameters)
                except sqlite3.Error as error:
                    if meter.collect:
                        meter.errors[getattr(error, "sqlite_errorname", type(error).__name__)] += 1
                    raise

            def __exit__(self, exc_type, value, traceback):
                try:
                    return super().__exit__(exc_type, value, traceback)
                except sqlite3.Error as error:
                    if meter.collect:
                        meter.errors[getattr(error, "sqlite_errorname", type(error).__name__)] += 1
                    raise

        def monitored_connect(*args, **kwargs):
            return connect(*args, **{**kwargs, "factory": Connection})

        @contextmanager
        def measured_tx(store, *, write=False, timeout=5):
            measured = write and meter.collect
            started = perf_counter() if measured else None
            acquired = False
            try:
                with tx(store, write=write, timeout=timeout) as db:
                    if measured:
                        meter.write_lock_ms.append((perf_counter() - started) * 1000)
                    acquired = True
                    yield db
            except sqlite3.Error:
                if measured and not acquired:
                    meter.write_busy.append((perf_counter() - started) * 1000)
                raise

        with patch.object(sqlite3, "connect", monitored_connect), patch.object(PilotStore, "tx", measured_tx):
            yield


def quantiles(values):
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    return {"n": len(ordered), **{f"p{q}": round(ordered[ceil(len(ordered) * q / 100) - 1], 2) for q in (50, 95, 99)}}


class Peak:
    def __init__(self, client, origin, interval):
        self.client = client
        self.origin = origin
        self.interval = interval
        self.results = defaultdict(list)
        self.roles = defaultdict(Counter)
        self.failures = Counter()
        self.active = self.max_active = 0

    async def request(self, actor, op, path, *, kind="read", payload=None, params=None, expected=(200,), tag=None, view=None):
        headers = {"Cookie": f"continucare_pilot={actor.token}", "Origin": self.origin, "X-Continu-Actor": actor.id}
        if path == TERMINAL:
            headers.update(fixture_headers())
        if tag:
            headers["If-None-Match"] = tag
        if view:
            headers["X-Continu-View"] = view
        started = perf_counter()
        self.active += 1
        self.max_active = max(self.active, self.max_active)
        try:
            reply = await self.client.request("GET" if payload is None else "POST", path,
                                              headers=headers, params=params, json=payload)
        except httpx.TransportError as error:
            self.results[op].append((kind, (perf_counter() - started) * 1000, 0, 0, 0))
            raise ContractError(f"{op}:{type(error).__name__}") from error
        finally:
            self.active -= 1
        self.results[op].append((kind, (perf_counter() - started) * 1000, reply.status_code, len(reply.content), reply.num_bytes_downloaded))
        if reply.status_code not in expected:
            code = "storage_busy" if reply.status_code == 503 and b"storage_busy" in reply.content else "unexpected"
            raise ContractError(f"{op}:{reply.status_code}:{code}")
        return reply

    async def body(self, actor, op, path, **options):
        return client_payload(await self.request(actor, op, path, **options))

    async def exact(self, actor, visit, revision, *, expected=None, hidden=False):
        response = await self.request(actor, "register_denied" if hidden else "register_exact", REGISTER,
                                      params={"number": visit.id[:12].upper(), "revision": str(revision)},
                                      expected=(404,) if hidden else (200,))
        if hidden:
            return
        value = response.json()
        check(value["visit"] == visit.id and value["next_before"] is None, "register_identity_or_cursor")
        rows = value["entries"]
        if expected is None:
            check(rows == [], "register_missing_showed_other_version")
        else:
            check(len(rows) == 1 and rows[0]["revision"] == revision and rows[0]["appointment"] == expected
                  and rows[0]["source"] == "manual" and bool(rows[0]["published_at"]), "register_wrong_date_or_source")
        return rows

    async def signal(self, work, phase):
        try:
            await asyncio.wait_for(work.milestones[phase].wait(), timeout=14)
        except TimeoutError as error:
            raise ContractError(f"dependency:{phase}") from error

    async def patient_dates(self, work):
        visit = work.history
        for version, date in enumerate((work.earlier_date, work.later_date), start=1):
            if version == 2:
                await self.signal(work, "revised")
            view = "patient-opening" if version == 1 else "patient-current-plan"
            detail = await self.body(visit.patient, "open_patient_plan", visit.api, kind="audited_open", view=view)
            check(detail["id"] == visit.id and detail["revision"] == version and detail["appointment"] == date,
                  "wrong_patient_plan")
            await self.request(visit.patient, "record_display", visit.api + "/plan-history", kind="write",
                               payload={"revision": str(version), "proof": detail["plan_display_proof"]}, expected=(204,))
            if version == 1:
                work.milestones["displayed"].set()
        history = await self.body(visit.patient, "patient_history", visit.api + "/plan-history", params={"revision": "2"})
        check(history["entries"] == [{"appointment": work.earlier_date, "source": "manual",
                                      "published_at": work.initial_signed_at}], "wrong_patient_history")

    async def submit_report(self, visit, key, *, retry=False):
        payload = {"revision": "1", "trend": "same", "body": REPORT, "request_id": key}
        result = await self.body(visit.patient, "submit_report", visit.api + "/checkins",
                                 kind="write", payload=payload, expected=(201,))
        if retry:
            replay = await self.body(visit.patient, "replay_report", visit.api + "/checkins",
                                     kind="write", payload=payload, expected=(201,))
            check(replay == result, "report_replay_not_exact")
        return result["id"]

    async def read_reply(self, work, visit, checkin):
        op = "patient_signed_reply"
        reply = await self.body(visit.patient, op, visit.api + "/checkins/patient-signed-reply/" + checkin)
        check((reply["checkin"], reply["amendment"], reply["body"], reply["author"])
              == (checkin, None, REPLY, work.lane.reply_doctor.label), "wrong_signed_reply")
        check(bool(reply["at"]), "missing_signature_time")
        return reply

    async def patient_report(self, work):
        visit = work.near
        checkin = await self.submit_report(visit, work.keys["report"], retry=work.replay)
        work.observed["report"] = checkin
        work.milestones["reported"].set()
        await self.signal(work, "signed")
        reply = await self.read_reply(work, visit, checkin)
        check(reply["at"] == work.observed["signed_at"], "signed_reply_time_mismatch")
        opened = await self.body(visit.patient, "open_signed_reply", visit.api + "/checkins/reply-open", kind="write",
                                 payload={"checkin": checkin})
        check(opened == {"opened": True}, "reply_open_missing")

    async def patient_routine(self, work):
        visit = work.routine
        work.observed["routine"] = await self.submit_report(visit, work.keys["routine"])
        receipt = await self.body(visit.patient, "report_receipt", visit.api + "/checkin-receipt",
                                  payload={"request_id": work.keys["routine"], "action": "lookup"})
        check(receipt["id"] == work.observed["routine"] and receipt["state"] == "recorded", "wrong_report_receipt")

    async def patient_prior(self, work):
        await self.read_reply(work, work.prior, work.prior_report)

    async def doctor_plan(self, work):
        doc, nurse = work.lane.plan_doctor, work.lane.incoming
        payload = {**work.primer, "nurse": nurse.id, "request_id": work.keys["publish"]}
        issued = await self.body(doc, "publish_plan", VISITS, kind="write", payload=payload, expected=(201,))
        work.observed["publish"] = issued["id"]
        if work.replay:
            replay = await self.body(doc, "replay_publish", VISITS, kind="write", payload=payload, expected=(201,))
            check(replay["id"] == issued["id"], "publish_replay_not_exact")
        await self.signal(work, "displayed")
        update = {key: value for key, value in work.primer.items() if key != "label"}
        await self.request(doc, "revise_plan", work.history.api + "/revise", kind="write", payload={
            **update, "appointment": work.later_date, "revision": "1", "was_withdrawn": "0",
        })
        work.milestones["revised"].set()
        old, = await self.exact(doc, work.history, 1, expected=work.earlier_date)
        check(old["published_at"] == work.initial_signed_at, "register_old_timestamp_mismatch")

    async def nurse_triage(self, work):
        nurse, visit = work.lane.triage, work.near
        await self.signal(work, "reported")
        detail = await self.body(nurse, "open_staff_plan", visit.api, kind="audited_open")
        check(detail["id"] == visit.id, "triage_wrong_case")
        report = work.observed["report"]
        items = await self.body(nurse, "nurse_read_report", visit.api + "/checkins")
        check(any((value["id"], value["body"]) == (report, REPORT) for value in items["entries"]), "triage_wrong_report")
        await self.request(nurse, "refer_report", visit.api + "/checkins/refer", kind="write", payload={
            "checkin": report, "assignment": detail["reply_draft_scope"],
        })
        work.milestones["referred"].set()

    async def doctor_reply(self, work):
        doc, visit = work.lane.reply_doctor, work.near
        await self.signal(work, "referred")
        detail = await self.body(doc, "open_staff_plan", visit.api, kind="audited_open")
        report = work.observed["report"]
        draft = await self.body(doc, "doctor_draft", visit.api + "/checkins/reply-draft", payload={
            "revision": "1", "checkin": report, "amendment": "",
        })
        payload = {"revision": "1", "stopped": "0", "scope": detail["reply_draft_scope"], "checkin": report,
                   "body": REPLY, "request_id": work.keys["signature"], "draft_basis": draft["basis"]}
        receipt = await self.body(doc, "sign_reply", visit.api + "/checkins/reply", kind="write", payload=payload)
        check(receipt["saved"] and receipt["checkin"] == report, "wrong_signature_receipt")
        work.observed["signed_at"] = receipt["at"]
        work.milestones["signed"].set()
        if work.replay:
            replay = await self.body(doc, "replay_signature", visit.api + "/checkins/reply", kind="write", payload=payload)
            check(replay == receipt, "signature_replay_not_exact")

    async def terminal_transfer(self, work):
        terminal, visit = work.lane.terminal, work.handoff
        row, = (await self.body(terminal, "terminal_case_search", "/api/team/desk-search",
                                payload={"q": visit.id, "page": "1"}))["visits"]
        check(row["id"] == visit.id and row["nurse_id"] == work.lane.outgoing.id, "wrong_outgoing_nurse")
        command = {"visit": visit.id, "nurse": work.lane.incoming.id, "basis": row["nurse_basis"],
                   "request_id": work.keys["handoff"]}
        await self.request(terminal, "transfer_nurse", SHIFT, kind="write", payload=command)
        work.milestones["transferred"].set()
        if work.replay:
            await self.request(terminal, "replay_transfer", SHIFT, kind="write", payload=command)
        receipt = await self.body(terminal, "transfer_receipt", SHIFT + "-receipt", params={
            "visit": visit.id, "role": "nurse", "recipient": command["nurse"],
            "basis": command["basis"], "request_id": command["request_id"],
        })
        check(receipt == {"saved": True}, "wrong_transfer_receipt")
        await self.exact(terminal, visit, 1, expected=work.earlier_date)
        await self.exact(terminal, visit, 22)

    async def nurse_outgoing(self, work):
        await self.signal(work, "transferred")
        await self.exact(work.lane.outgoing, work.handoff, 1, hidden=True)

    async def nurse_incoming(self, work):
        await self.signal(work, "transferred")
        await self.exact(work.lane.incoming, work.handoff, 1, expected=work.earlier_date)

    async def poll(self, actor, delay_base):
        tag = None
        for number in range(3):
            at = delay_base + number * self.interval
            await asyncio.sleep(max(0, at - monotonic()))
            path = TERMINAL if actor.role == "terminal" else VISITS
            key = "terminal_poll" if actor.role == "terminal" else "staff_poll"
            response = await self.request(actor, key, path, tag=tag, expected=(200, 304) if tag else (200,))
            if response.status_code == 200:
                check(isinstance(response.json().get("visits"), list), "poll_wrong_workbench")
                tag = response.headers.get("etag")
                check(bool(tag), "poll_etag_missing")
            else:
                check(not response.content and response.headers.get("etag") == tag, "poll_invalid_304")

    async def counted(self, role, fn: Awaitable, *, label):
        self.roles[role][f"{label}_expected"] += 1
        try:
            await fn
        except ContractError as error:
            self.failures[str(error)] += 1
        except (KeyError, ValueError, TypeError):
            self.failures[f"{label}:invalid_contract_shape"] += 1
        else:
            self.roles[role][f"{label}_passed"] += 1

    async def run_round(self, group):
        tasks = []
        base_time = monotonic()
        for work in group:
            lane = work.lane
            jitter = ((lane.key * 73 + work.round_number * 31) % 350) / 1000
            tasks.extend(self.counted(actor.role, self.poll(actor, base_time + jitter), label="poll_sessions")
                         for actor in lane.staff)
            actions: tuple[tuple[str, Callable[[Work], Awaitable]], ...] = (
                ("doctor", self.doctor_plan), ("doctor", self.doctor_reply), ("nurse", self.nurse_outgoing),
                ("nurse", self.nurse_incoming), ("nurse", self.nurse_triage), ("terminal", self.terminal_transfer),
                ("patient", self.patient_dates), ("patient", self.patient_report), ("patient", self.patient_routine),
                ("patient", self.patient_prior),
            )
            for role, action in actions:
                tasks.append(self.counted(role, self.action_at(action, work, base_time + self.interval - 0.2 + jitter),
                                          label="workflows"))
        await asyncio.gather(*tasks)

    async def action_at(self, action, work, start):
        await asyncio.sleep(max(0, start - monotonic()))
        await action(work)

    def summary(self):
        samples = defaultdict(list)
        groups = {}
        for op, values in self.results.items():
            kind = values[0][0]
            groups[op] = self.measure(values)
            groups[op]["category"] = kind
            samples[kind].extend(values)
        return {"roles": self.roles, "failures": self.failures, "operations": groups,
                "categories": {kind: self.measure(values) for kind, values in samples.items()},
                "maximum_in_flight": self.max_active}

    @staticmethod
    def measure(values):
        return {**quantiles([item[1] for item in values]), "statuses": dict(Counter(item[2] for item in values)),
                "response_bytes": sum(item[3] for item in values),
                "wire_body_bytes": sum(item[4] for item in values)}


def verify(store, rounds):
    checked = Counter()
    missing = Counter()
    duplicate = Counter()
    wrong = Counter()

    def expect(db, name, sql, params, expected):
        checked[name] += 1
        rows = db.execute(sql, params).fetchall()
        if len(rows) < len(expected):
            missing[name] += len(expected) - len(rows)
        elif len(rows) > len(expected):
            duplicate[name] += len(rows) - len(expected)
        elif [tuple(row) for row in rows] != expected:
            wrong[name] += 1

    with store.tx() as db:
        foreign_keys = len(db.execute("PRAGMA foreign_key_check").fetchall())
        journal_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        for group in rounds:
            for work in group:
                lane = work.lane
                expect(db, "known_plan_versions", "SELECT revision, appointment FROM plans WHERE visit_id=? ORDER BY revision",
                       (work.history.id,), [(1, work.earlier_date), (2, work.later_date)])
                expect(db, "patient_displays", "SELECT revision,patient_id FROM followup_plan_displays WHERE visit_id=? ORDER BY revision",
                       (work.history.id,), [(1, work.history.patient.id), (2, work.history.patient.id)])
                expect(db, "new_plans", "SELECT v.id,v.coordinator_id,p.appointment,s.nurse_id FROM visits v "
                       "JOIN plans p ON p.visit_id=v.id JOIN visit_staffing s ON s.visit_id=v.id WHERE v.publish_key=?",
                       (work.keys["publish"],), [(work.observed.get("publish"), lane.plan_doctor.id, work.earlier_date, lane.incoming.id)])
                expect(db, "transfer", "SELECT request_id,actor_id,previous_owner,new_owner FROM followup_staff_transfers WHERE visit_id=?",
                       (work.handoff.id,), [(work.keys["handoff"], lane.terminal.id, lane.outgoing.id, lane.incoming.id)])
                expect(db, "current_nurse", "SELECT nurse_id FROM visit_staffing WHERE visit_id=?",
                       (work.handoff.id,), [(lane.incoming.id,)])
                for key, target in (("report", work.near), ("routine", work.routine)):
                    expect(db, "patient_reports", "SELECT id,request_id,by_patient,body FROM followup_checkins WHERE visit_id=?",
                           (target.id,), [(work.observed.get(key), work.keys[key], target.patient.id, REPORT)])
                report = work.observed.get("report")
                expect(db, "nurse_referral", "SELECT nurse_id FROM followup_checkin_referrals WHERE checkin_id=?",
                       (report,), [(lane.triage.id,)])
                expect(db, "doctor_signature", "SELECT doctor_id,body,at FROM followup_checkin_replies WHERE checkin_id=?",
                       (report,), [(lane.reply_doctor.id, REPLY, work.observed.get("signed_at"))])
                expect(db, "signature_receipt", "SELECT request_id,doctor_id,checkin FROM followup_checkin_reply_receipts WHERE visit_id=?",
                       (work.near.id,), [(work.keys["signature"], lane.reply_doctor.id, report)])
                expect(db, "patient_reply_open", "SELECT amendment_id,patient_id FROM followup_checkin_reply_opens WHERE checkin_id=?",
                       (report,), [(None, work.near.patient.id)])
    return {"checked": checked, "missing": missing, "duplicate": duplicate, "wrong": wrong,
            "journal_mode": journal_mode, "foreign_key_errors": foreign_keys}


async def measure(roles, rounds, interval, test_dir):
    path = test_dir / "ward.sqlite"
    store = PilotStore(path)
    work = fixture(store, roles // 10, rounds)
    storage = Storage()
    with storage.observe(), server(path) as origin:
        async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=12,
                                     limits=httpx.Limits(max_connections=128, max_keepalive_connections=128)) as client:
            peak = Peak(client, origin, interval)
            start_load, start_wall, start_cpu = os.getloadavg(), perf_counter(), process_time()
            storage.collect = True
            STAGES.clear()
            for group in work:
                await peak.run_round(group)
            storage.collect = False
            result = peak.summary()
            result["terminal_stages"] = stage_summary()
            result["mode"] = WIRE
            result["workload_wall_s"] = round(perf_counter() - start_wall, 2)
            result["process_cpu_s"] = round(process_time() - start_cpu, 2)
            result["host_load_before"] = start_load
            result["host_load_after"] = os.getloadavg()
    state = verify(store, work)
    counts = result["categories"]
    passed = (
        not any((result["failures"], storage.errors, state["missing"], state["duplicate"], state["wrong"],
                 state["foreign_key_errors"]))
        and counts["read"]["p95"] <= READ_P95_MS and counts["write"]["p95"] <= WRITE_P95_MS
    )
    return {**result, "role_count": roles, "rounds": rounds, "fixed_background_cases": BACKGROUND,
            "replay_cohorts": sum(item.replay for group in work for item in group),
            "sqlite": {"errors": storage.errors, "write_begin_ms": quantiles(storage.write_lock_ms),
                       "busy_before_transaction_ms": quantiles(storage.write_busy)},
            "durability": state, "passes_protocol": passed}


async def run(args):
    measurements = []
    for roles in args.roles:
        with TemporaryDirectory(prefix=f"continucare-peak-{roles}-") as folder:
            result = await measure(roles, args.rounds, args.poll_seconds, Path(folder))
        measurements.append(result)
        output = {"runtime": {"platform": platform.platform(), "python": platform.python_version(),
                              "sqlite": sqlite3.sqlite_version, "uid_niceness": os.nice(0)},
                  "measurements": measurements}
        args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
        print(f"{roles} roles: passed={result['passes_protocol']}, wall={result['workload_wall_s']}s", flush=True)
        if len(measurements) < len(args.roles):
            await asyncio.sleep(3)
    return all(result["passes_protocol"] for result in measurements)


def main():
    global BACKGROUND, WIRE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roles", type=int, nargs="+", choices=(10, 20, 60, 120), default=[20, 60, 120])
    parser.add_argument("--rounds", type=int, choices=(1, 3), default=ROUNDS)
    parser.add_argument("--poll-seconds", type=float, default=POLL_INTERVAL)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--wire-mode", choices=WIRE_MODES, required=True)
    parser.add_argument("--background", type=int, default=BACKGROUND)
    args = parser.parse_args()
    BACKGROUND, WIRE = args.background, args.wire_mode
    return 0 if asyncio.run(run(args)) else 1


if __name__ == "__main__":
    sys.exit(main())
