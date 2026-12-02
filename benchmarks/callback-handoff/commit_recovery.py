"""Exercise abrupt process loss during one synthetic nurse callback completion."""

import multiprocessing
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
import uvicorn
from test_callback_register import booked, open_followup
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — synthetic shift clock

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import stamp
from continucare_v2.pilot_store import PilotStore


def serve(listener, database, moment, phase, signal):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

    address = "http://127.0.0.1:" + str(listener.getsockname()[1])
    app = create_pilot_app(database, origin=address)
    original = PilotStore.connect
    reached = Event()
    release = Event()

    def hold():
        if not reached.is_set():
            reached.set()
            signal.send(phase)
            release.wait(30)

    def connect(self, *, timeout=5):
        db = original(self, timeout=timeout)
        if phase in {"before_link", "before_close"}:
            prefix = {"before_link": "INSERT INTO FOLLOWUP_CALLBACK_BOOKING_COMPLETIONS",
                      "before_close": "UPDATE FOLLOWUP_CADENCE_TASKS SET OUTCOME="}[phase]

            def trace(statement):
                if statement.lstrip().upper().startswith(prefix):
                    hold()

            db.set_trace_callback(trace)
        return db

    async def instrumented(scope, receive, send):
        async def reply(message):
            if (phase == "before_response" and scope.get("path", "").endswith("/cadence/action")
                    and message["type"] == "http.response.start" and message["status"] == 200):
                hold()
            await send(message)
        await app(scope, receive, reply)

    with (
        patch.object(PilotStore, "connect", connect),
        patch("continucare_v2.pilot_cadence.datetime", Clock),
        patch("continucare_v2.pilot_store.datetime", Clock),
        patch("continucare_v2.pilot_store.utc_now", lambda: stamp(moment)),
    ):
        uvicorn.Server(uvicorn.Config(instrumented, log_level="error", access_log=False)).run(sockets=[listener])


@contextmanager
def worker(database, moment, phase):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    address = "http://127.0.0.1:" + str(listener.getsockname()[1])
    process = context.Process(target=serve, args=(listener, database, moment, phase, sender))
    process.start()
    listener.close()
    sender.close()
    try:
        with httpx.Client(trust_env=False, timeout=2) as probe:
            for _ in range(180):
                if not process.is_alive():
                    raise RuntimeError("Temporary service exited during startup.")
                try:
                    if probe.get(address + "/healthz").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            else:
                raise TimeoutError("Temporary service did not become ready.")
        yield process, receiver, address
    finally:
        if process.is_alive():
            process.terminate()
            process.join(3)
        if process.is_alive():
            process.kill()
        process.join(3)
        receiver.close()
        process.close()


def counts(store, request, booking, task):
    with store.tx() as db:
        return tuple(db.execute(
            """SELECT (SELECT count(*) FROM followup_cadence_actions WHERE id=:request AND task_id=:task),
                      (SELECT count(*) FROM followup_callback_booking_completions WHERE booking_id=:booking AND action_id=:request),
                      (SELECT count(*) FROM followup_cadence_tasks WHERE id=:task AND outcome='contacted' AND closed_at IS NOT NULL),
                      (SELECT count(*) FROM access_events WHERE visit_id=(SELECT visit_id FROM followup_cadence_tasks WHERE id=:task)
                           AND action='handled_checkin_task_contacted')""",
            {"task": task, "booking": booking, "request": request},
        ).fetchone())


@pytest.mark.parametrize("phase", ["before_link", "before_close", "before_response"])
def test_completion_is_atomic_across_service_loss(cadence, phase):
    scheduler, visit, day, nurse, nurse_key, desk_key, _, task = open_followup(cadence)
    original = booked(scheduler, visit, nurse, day, "18:00")
    moment = cadence[1](0, 18, 1)
    status = scheduler.status(nurse, visit)["tasks"][0]
    request = uuid4().hex
    values = {"task": task, "outcome": "contacted", "request_id": request, "basis": status["basis"],
              "message": "", "completed_booking": original}
    action_path = f"/api/visits/{visit}/cadence/action"
    db = scheduler.store.path
    with (
        worker(db, moment, "observe") as (_, _, survivor),
        worker(db, moment, phase) as (process, signal, interrupted),
        httpx.Client(trust_env=False, timeout=15) as caller,
        httpx.Client(trust_env=False, timeout=8) as desk,
    ):
        def post(client, origin, path, payload):
            return client.post(origin + path, json=payload, headers={"Origin": origin})
        assert post(caller, survivor, "/api/login", {"code": nurse_key}).is_success
        assert post(desk, survivor, "/api/login", {"code": desk_key}).is_success

        def observed():
            response = desk.get(survivor + "/api/team/callback-register", params={"visit": visit, "day": day})
            assert response.is_success
            [row] = response.json()["entries"]
            assert row["id"] == original
            return row["completed_by"] is not None

        with ThreadPoolExecutor(max_workers=1) as pending:
            lost = pending.submit(post, caller, interrupted, action_path, values)
            assert signal.poll(10) and signal.recv() == phase
            committed = phase == "before_response"
            assert counts(scheduler.store, request, original, task) == (int(committed),) * 4
            assert observed() == committed
            process.kill()
            process.join(3)
            assert process.exitcode is not None and process.exitcode < 0
            with pytest.raises(httpx.TransportError):
                lost.result(timeout=5)
        assert observed() == committed
        assert counts(scheduler.store, request, original, task) == (int(committed),) * 4

        with worker(db, moment, "restarted") as (_, _, restarted), ThreadPoolExecutor(max_workers=2) as retries:
            attempts = [retries.submit(post, caller, origin, action_path, values) for origin in (survivor, restarted)]
            assert [job.result().status_code for job in attempts] == [200, 200]
        assert observed()
        assert counts(scheduler.store, request, original, task) == (1, 1, 1, 1)
        with scheduler.store.tx() as check:
            assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert check.execute("PRAGMA foreign_key_check").fetchall() == []
