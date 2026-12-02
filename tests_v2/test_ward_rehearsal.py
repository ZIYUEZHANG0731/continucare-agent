"""Calibrated by workload and durable outcomes. All records and upstream responses are synthetic."""

import asyncio
import json
import os
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil
from time import perf_counter
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared controlled clock
from test_handoff_review import stub_api

from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.handoff_bench import appointment, bundle
from continucare_v2.pilot_cadence import SHANGHAI


@dataclass
class Account:
    id: str
    token: str


@dataclass
class Case:
    number: int
    visit: str
    patient: str
    doctor: Account
    before: Account
    after: Account
    report: str = ""
    submitted_wall: float = 0

    @property
    def route(self):
        return f"/api/visits/{self.visit}"

    @property
    def cohort(self):
        return self.number % 8

    @property
    def note(self):
        return f"合成病例 {self.number} 的近况"

    @property
    def answer(self):
        return f"合成病例 {self.number} 的署名回复"


def seed(scheduler, dates, move, reader, count):
    store = scheduler.store

    def account(role, label):
        ident, code = store.issue_staff(label, role)
        return Account(ident, store.login(code))

    doctors = [account("doctor", f"合成医生 {n}") for n in range(4)]
    before = [account("nurse", f"合成早班 {n}") for n in range(4)]
    after = [account("nurse", f"合成晚班 {n}") for n in range(4)]
    ops, other_ops = [account("terminal", f"合成终端 {n}") for n in range(2)]
    day = move(0, 8).date()
    cases = []
    for number in range(count):
        slot = number // 8 % len(doctors)
        doctor, initial, incoming = doctors[slot], before[slot], after[slot]
        subject = f"SIM-{number}"
        label = f"合成病例 {number}"
        source = read_visit(reader, subject)
        for staff in (doctor, initial, incoming):
            store.set_hospital_scope(staff.id, source["namespace"], subject, label)
        visit = store.publish(doctor.token, {
            "kind": "check-appointment", "label": label, "instruction": "合成出院安排",
            "provenance": "院内预约 · " + source["reference"], "appointment": source["slot"]["day"],
            "contact": "010-55550123",
        }, uuid4().hex, source, nurse=initial.id)["id"]
        if number % 8 == 7:
            scheduler.sign(doctor.token, visit, {**dates, "ends": day.isoformat(), "threshold": "0"})
        invite = store.release_invitation(initial.token, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        store.detail(patient, visit)
        cases.append(Case(number, visit, patient, doctor, initial, incoming))
    return cases, doctors + before + after, ops, other_ops


class Replay:
    def __init__(self, concurrency):
        self.concurrency = concurrency
        self.latencies = defaultdict(list)
        self.busy_responses = 0
        self.lost_receipts = 0
        self.conflicts = 0
        self.unchanged_polls = 0
        self.polled = 0
        self.handoff_waiting = 0
        self.peak_backlog = 0

    async def request(self, label, token, path, payload=None, *, statuses=(200,), tag=None):
        headers = {"Cookie": "continucare_pilot=" + token}
        if tag:
            headers["If-None-Match"] = tag
        started = perf_counter()
        for attempt in range(3):
            async with self.limit:
                response = await self.client.request("GET" if payload is None else "POST", path, json=payload,
                                                     headers=headers)
            if response.status_code != 503 or response.json().get("code") != "storage_busy":
                break
            self.busy_responses += 1
            # The same request identifier and body are kept for a bounded retry.
            await asyncio.sleep(0.05 * (attempt + 1))
        self.latencies[label].append((perf_counter() - started) * 1000)
        assert response.status_code in statuses, (label, response.status_code, response.text)
        return response

    async def report(self, case):
        payload = {"revision": "1", "trend": "worse" if case.cohort == 2 else "same",
                   "body": case.note, "request_id": uuid4().hex}
        path = case.route + "/checkins"
        if case.cohort == 5:
            # Close the response stream without consuming the committed record ID, then recover it by lookup.
            async with self.limit, self.client.stream("POST", path, json=payload, headers={
                "Cookie": "continucare_pilot=" + case.patient,
            }) as response:
                assert response.status_code == 201
            receipt = await self.request("recover_report", case.patient, case.route + "/checkin-receipt",
                                         {"request_id": payload["request_id"], "action": "lookup"})
            assert receipt.json()["state"] == "recorded"
            case.report = receipt.json()["id"]
            self.lost_receipts += 1
        else:
            result = await self.request("submit_report", case.patient, path, payload, statuses=(201,))
            case.report = result.json()["id"]
        case.submitted_wall = perf_counter()
        duplicate = await self.request("replay_report", case.patient, path, payload, statuses=(201,))
        assert duplicate.json()["id"] == case.report

    async def ask(self, case):
        await self.request("submit_question", case.patient, case.route + "/action", {
            "revision": "1", "version": "0", "request_id": uuid4().hex, "action": "ask", "detail": case.note,
        })

    async def handle_report(self, case, nurse, *, outage=False):
        async with self.staff_slots[nurse.id]:
            detail = (await self.request("open_case", nurse.token, case.route)).json()
            assert detail["appointment_status"] == ("unavailable" if outage else "current")
            reports = (await self.request("read_report", nurse.token, case.route + "/checkins")).json()["entries"]
            assert [(entry["id"], entry["body"]) for entry in reports] == [(case.report, case.note)]
            await self.request("refer", nurse.token, case.route + "/checkins/refer", {
                "checkin": case.report, "assignment": detail["reply_draft_scope"],
            })
        self.latencies["report_to_referral"].append((perf_counter() - case.submitted_wall) * 1000)
        async with self.staff_slots[case.doctor.id]:
            draft = (await self.request("draft", case.doctor.token, case.route + "/checkins/reply-draft", {
                "revision": "1", "checkin": case.report, "amendment": "",
            })).json()
            payload = {"checkin": case.report, "body": case.answer, "draft_basis": draft["basis"], "request_id": uuid4().hex}
            signed = await self.request("sign", case.doctor.token, case.route + "/checkins/reply", payload)
            assert signed.json()["checkin"] == case.report
            if case.cohort == 3:
                replayed = await self.request("replay_signature", case.doctor.token, case.route + "/checkins/reply", payload)
                assert replayed.json() == signed.json()
        visible = (await self.request("patient_reads", case.patient, case.route + "/checkins")).json()["entries"]
        assert visible[0]["reply"] == case.answer
        await self.request("patient_opens", case.patient, case.route + "/checkins/reply-open", {"checkin": case.report})

    async def answer(self, case):
        async with self.staff_slots[case.after.id]:
            detail = (await self.request("open_question", case.after.token, case.route)).json()
            assert detail["inbox"]["question"] == 1
            await self.request("answer_question", case.after.token, case.route + "/action", {
                "revision": "1", "version": "1", "request_id": uuid4().hex, "action": "answer",
                "detail": case.answer, "assignment": detail["reply_draft_scope"],
            })
        await self.request("open_answer", case.patient, case.route + "/question-answer-open", {
            "revision": "1", "version": "2",
        })

    async def call(self, case, day):
        async with self.staff_slots[case.after.id]:
            async def contact():
                tasks = (await self.request("read_callback", case.after.token, case.route + "/cadence")).json()["tasks"]
                task, = [task for task in tasks if task["kind"] == "contact" and not task.get("closed_at")]
                return task

            task = await contact()
            # Half of these patients do not answer. The incoming nurse books a follow-up for those cases.
            answered = case.number // 8 % 2 == 0
            await self.request("record_callback", case.after.token, case.route + "/cadence/action", {
                "task": task["id"], "outcome": "contacted" if answered else "no_answer", "basis": task["basis"],
                "message": "", "request_id": uuid4().hex,
            })
            if not answered:
                task = await contact()
                await self.request("book_retry", case.after.token, case.route + "/cadence/callback", {
                    "task": task["id"], "time": day + "T18:30", "basis": task["basis"], "request_id": uuid4().hex,
                })

    async def transfer(self, case, terminal, basis, other_terminal):
        payload = {"visit": case.visit, "nurse": case.after.id, "basis": basis, "request_id": uuid4().hex}
        path = "/api/terminal/reassign"
        if case.cohort == 2:
            # Two terminals send distinct commands with exactly the same version.
            competing = {**payload, "request_id": uuid4().hex}
            outcomes = await asyncio.gather(
                self.request("handoff", terminal.token, path, payload, statuses=(200, 409)),
                self.request("handoff", other_terminal.token, path, competing, statuses=(200, 409)),
            )
            assert sorted(response.status_code for response in outcomes) == [200, 409]
            self.conflicts += 1
            if outcomes[0].status_code != 200:
                payload, terminal = competing, other_terminal
        else:
            await self.request("handoff", terminal.token, path, payload)
        if case.cohort == 2:
            await self.request("replay_handoff", terminal.token, path, payload)

    async def snapshots(self, staff, terminal, cases):
        tags = {}
        while True:
            workbenches = await asyncio.gather(
                *(self.request("poll_staff", staffer.token, "/api/visits", statuses=(200, 304), tag=tags.get(staffer.id))
                  for staffer in staff),
                self.request("poll_terminal", terminal.token, "/api/terminal", statuses=(200, 304), tag=tags.get(terminal.id)),
            )
            for staffer, response in zip([*staff, terminal], workbenches, strict=True):
                tags[staffer.id] = response.headers["etag"]
                self.polled += 1
                if response.status_code == 304:
                    assert not response.content
                    self.unchanged_polls += 1
            operational = workbenches[-1]
            if operational.status_code == 200:
                rows = operational.json()["visits"]
                assert len(rows) == len(cases) and cases[0].note not in operational.text
                count = sum(bool(row["unread_checkins"] or row["referred_checkins"]
                                 or row["last_action"] == "ask" or row["contact_due"]) for row in rows)
                self.peak_backlog = max(self.peak_backlog, count)
            await asyncio.sleep(0.10)

    async def phase(self, origin, operations, staff, terminal, cases):
        self.limit = asyncio.Semaphore(self.concurrency)
        self.staff_slots = defaultdict(asyncio.Lock)
        limits = httpx.Limits(max_connections=self.concurrency, max_keepalive_connections=self.concurrency)
        async with httpx.AsyncClient(base_url=origin, headers={"Origin": origin}, timeout=15,
                                     limits=limits, trust_env=False) as self.client:
            poll = asyncio.create_task(self.snapshots(staff, terminal, cases))
            try:
                await operations()
            finally:
                poll.cancel()
                with suppress(asyncio.CancelledError):
                    await poll

    def timing(self):
        return {kind: {"n": len(samples), "p95_ms": round(sorted(samples)[ceil(len(samples) * .95) - 1], 1)}
                for kind, samples in sorted(self.latencies.items())}


def reconcile(store, cases):
    reports = [case for case in cases if case.cohort < 6]
    questions = [case for case in cases if case.cohort == 6]
    missed = [case for case in cases if case.cohort == 7]
    with store.tx() as db:
        patients = dict(db.execute("SELECT id,patient_id FROM visits"))
        rows = db.execute(
            """SELECT f.visit_id,f.id,f.body,r.nurse_id,s.doctor_id,s.body AS answer,o.patient_id,
                      f.by_patient,f.at AS submitted,r.at AS referred,s.at AS signed,o.at AS opened
               FROM followup_checkins f LEFT JOIN followup_checkin_referrals r ON r.checkin_id=f.id
               LEFT JOIN followup_checkin_replies s ON s.checkin_id=f.id
               LEFT JOIN followup_checkin_reply_opens o ON o.checkin_id=f.id"""
        ).fetchall()
        assert len(rows) == len(reports)
        known = {case.visit: case for case in reports}
        for row in rows:
            case = known.pop(row["visit_id"])
            expected_nurse = case.before.id if case.cohort < 2 else case.after.id
            assert tuple(row)[:8] == (case.visit, case.report, case.note, expected_nurse, case.doctor.id,
                                      case.answer, patients[case.visit], patients[case.visit])
            assert row["submitted"] <= row["referred"] <= row["signed"] <= row["opened"]
        assert not known
        expected = {
            "ask": [(case.visit, 1, 1, patients[case.visit], case.note) for case in questions],
            "answer": [(case.visit, 1, 2, case.after.id, case.answer) for case in questions],
        }
        for action, expected_rows in expected.items():
            rows = list(db.execute("SELECT visit_id,revision,sequence,actor_id,detail FROM actions WHERE action=?", (action,)))
            assert sorted(map(tuple, rows)) == sorted(expected_rows)
        opens = list(db.execute("SELECT visit_id,revision,answer_sequence,patient_id FROM followup_question_reply_opens"))
        assert sorted(map(tuple, opens)) == sorted((case.visit, 1, 2, patients[case.visit]) for case in questions)
        calls = {row["visit_id"]: row for row in db.execute(
            """SELECT t.visit_id, a.actor_id,t.closed_at,a.outcome,t.opened_at,a.at
               FROM followup_cadence_tasks t JOIN followup_cadence_actions a ON a.task_id=t.id
               WHERE t.kind='contact'"""
        )}
        assert len(calls) == db.execute("SELECT count(*) FROM followup_cadence_actions").fetchone()[0] == len(missed)
        for case in missed:
            row = calls[case.visit]
            assert row["actor_id"] == case.after.id and row["opened_at"] <= row["at"]
            answered = case.number // 8 % 2 == 0
            assert row["outcome"] == ("contacted" if answered else "no_answer")
            assert bool(row["closed_at"]) == answered
        transfers = list(db.execute("SELECT visit_id,previous_owner,new_owner FROM followup_staff_transfers"))
        assert len(transfers) == sum(case.cohort >= 2 for case in cases)
        assert {tuple(row) for row in transfers} == {(case.visit, case.before.id, case.after.id)
                                                        for case in cases if case.cohort >= 2}
        bookings = list(db.execute(
            """SELECT t.visit_id,b.nurse_id,b.next_at FROM followup_cadence_callbacks b
               JOIN followup_cadence_tasks t ON t.id=b.task_id"""
        ))
        assert sorted((visit, nurse, datetime.fromisoformat(at).astimezone(SHANGHAI).strftime("%H:%M"))
                      for visit, nurse, at in bookings) == sorted(
            (case.visit, case.after.id, "18:30") for case in missed if case.number // 8 % 2
        )
        return {"reports_opened": len(reports), "questions_opened": len(questions), "callbacks_attempted": len(calls),
                "callbacks_still_open": len(bookings), "handoffs": len(transfers)}


@pytest.mark.parametrize("groups,concurrency", [(3, 12), (12, 48)], ids=["normal", "peak"])
def test_two_shift_ward(cadence, groups, concurrency):
    dates, move, scheduler = cadence
    count = groups * 8
    if os.environ.get("CONTINUCARE_WARD_STRESS") == "1" and groups == 12:
        groups, concurrency = 24, 96
        count = groups * 8
    day = (move(0, 8).date() + timedelta(days=4)).isoformat()
    available = True
    unavailable_calls = 0

    def hospital(method, path, *_):
        nonlocal unavailable_calls
        assert method == "GET"
        if not available:
            unavailable_calls += 1
            return 503, {}
        patient = parse_qs(urlsplit(path).query)["patient"][0].removeprefix("Patient/")
        return 200, bundle(appointment("AP-" + patient, patient=patient, start=day + "T09:40:00+08:00"))

    replay = Replay(concurrency)
    store = scheduler.store
    with stub_api(hospital) as upstream:
        reader = HospitalReader(upstream)
        cases, staff, terminal, other_terminal = seed(scheduler, dates, move, reader, count)
        stale = next(case for case in cases if case.cohort == 2)
        prior_assignment = ""

        async def before_and_at_handoff():
            nonlocal prior_assignment
            await asyncio.gather(*(replay.report(case) for case in cases if case.cohort < 4),
                                 *(replay.ask(case) for case in cases if case.cohort == 6))
            move(0, 16, 50)
            await asyncio.gather(*(replay.handle_report(case, case.before) for case in cases if case.cohort < 2))
            move(0, 17)
            status = (await replay.request("handoff_snapshot", terminal.token, "/api/terminal")).json()
            by_visit = {row["id"]: row for row in status["visits"]}
            replay.handoff_waiting = sum(bool(row["unread_checkins"] or row["last_action"] == "ask" or row["contact_due"])
                                         for row in by_visit.values())
            assert replay.handoff_waiting == groups * 4
            outgoing = await replay.request("outgoing_case_before_transfer", stale.before.token, stale.route)
            prior_assignment = outgoing.json()["reply_draft_scope"]
            assert prior_assignment
            await asyncio.gather(
                *(replay.transfer(case, terminal, by_visit[case.visit]["nurse_basis"], other_terminal)
                  for case in cases if case.cohort >= 2),
                *(replay.report(case) for case in cases if case.cohort in (4, 5)),
            )

        async def after_handoff():
            nonlocal available
            by_staff = {}
            for person in {case.after.id: case.after for case in cases}.values():
                result = (await replay.request("incoming_queue", person.token, "/api/visits")).json()
                by_staff[person.id] = {row["id"]: row for row in result["visits"]}
            for case in cases:
                expected = case.cohort >= 2
                assert (case.visit in by_staff[case.after.id]) == expected
                if expected:
                    row = by_staff[case.after.id][case.visit]
                    assert bool(row["unread_checkins"] or row["last_request"] == "ask" or row["contact_due"])
            await replay.request("stale_nurse_read", stale.before.token, stale.route + "/checkins", statuses=(404,))
            await replay.request("stale_nurse_write", stale.before.token, stale.route + "/checkins/refer",
                                 {"checkin": stale.report, "assignment": prior_assignment}, statuses=(404,))
            at = move(0, 17, 10)
            await asyncio.gather(
                *(replay.handle_report(case, case.after, outage=True) for case in cases if 2 <= case.cohort < 6),
                *(replay.answer(case) for case in cases if case.cohort == 6),
                *(replay.call(case, at.date().isoformat()) for case in cases if case.cohort == 7),
            )
            move(0, 18, 30)
            final_queue = (await replay.request("repeat_callback_due", terminal.token, "/api/terminal")).json()["visits"]
            assert not any(row["unread_checkins"] or row["referred_checkins"] or row["last_action"] == "ask" for row in final_queue)
            expected_due = [case for case in cases if case.cohort == 7 and case.number // 8 % 2]
            assert {row["id"] for row in final_queue if row["contact_due"] and not row["callback_planned"]} == {
                case.visit for case in expected_due
            }
            for person in {case.after.id: case.after for case in expected_due}.values():
                work = (await replay.request("nurse_callback_due", person.token, "/api/visits")).json()["visits"]
                assert {row["id"] for row in work if row["contact_due"] and not row["callback_planned"]} == {
                    case.visit for case in expected_due if case.after.id == person.id
                }
            case = next(case for case in cases if case.cohort == 7)
            assert unavailable_calls > 0
            available = True
            recovered = await replay.request("his_recovers", case.patient, case.route)
            assert recovered.json()["appointment_status"] == "current"
            assert recovered.json()["slot"]["day"] == day

        move(0, 16, 40)
        with voice_browser_server(store.path, None, hospital=reader) as origin:
            asyncio.run(replay.phase(origin, before_and_at_handoff, staff, terminal, cases))
        available = False
        # Restart the service with the original database before the incoming shift acts.
        with voice_browser_server(store.path, None, hospital=reader) as origin:
            asyncio.run(replay.phase(origin, after_handoff, staff, terminal, cases))
    result = reconcile(store, cases)
    print(json.dumps({
        "cases": count, "http_concurrency": concurrency, "waiting_at_handoff": replay.handoff_waiting,
        "observed_peak_queued_cases": replay.peak_backlog, "ownership_races_rejected": replay.conflicts,
        "lost_report_receipts_recovered": replay.lost_receipts, "his_unavailable_responses": unavailable_calls,
        "unchanged_polls": replay.unchanged_polls, "polls": replay.polled, "storage_busy_attempts": replay.busy_responses,
        **result, "http_timing": replay.timing(),
    }, ensure_ascii=False))
