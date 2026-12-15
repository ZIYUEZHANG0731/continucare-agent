"""Exercise the pilot server's application slots, waiting slots and cancellation."""

import asyncio
import json
import sys
from collections import Counter
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from urllib.parse import urlsplit

import httpx
import pytest
from starlette.responses import PlainTextResponse
from test_browser import live_url
from test_patient_question_history import publish

from continucare_v2 import __main__ as cli
from continucare_v2.pilot_admission import PilotHttpAdmission
from continucare_v2.pilot_store import PilotStore


class ControlledService:
    def __init__(self, *, active=1, waiting=1, wait_seconds=1.0):
        self.entered = {}
        self.release = {}
        self.running = 0
        self.maximum = 0
        self.admission = PilotHttpAdmission(
            self.service, active=active, waiting=waiting, wait_seconds=wait_seconds
        )

    async def service(self, scope, receive, send):
        path = scope["path"]
        self.entered[path].set()
        self.running += 1
        self.maximum = max(self.running, self.maximum)
        try:
            if scope["type"] == "lifespan":
                await send({"type": "lifespan.startup.complete"})
                return
            if path == "/application-error":
                raise LookupError(path)
            request = await receive()
            if request["type"] == "http.request":
                await PlainTextResponse(request["body"])(scope, receive, send)
        finally:
            self.running -= 1

    def request(self, path, *, hold=False, kind="http", send_failure=False, disconnected=False):
        self.entered[path] = asyncio.Event()
        self.release[path] = asyncio.Event()
        if not hold:
            self.release[path].set()
        messages = []

        async def send(message):
            if message["type"] == "http.response.body" and messages[0]["status"] == 200:
                await self.release[path].wait()
                if send_failure:
                    raise BrokenPipeError(path)
            messages.append(message)

        async def receive():
            if disconnected:
                return {"type": "http.disconnect"}
            return {"type": "http.request", "body": path.encode()}

        async def run():
            await self.admission({"type": kind, "method": "POST", "path": path}, receive, send)
            return messages

        return asyncio.create_task(run())


def assert_busy(messages):
    start, body = messages
    assert start["status"] == 503
    assert json.loads(body["body"])["code"] == "pilot_overloaded"
    headers = dict(start["headers"])
    assert headers[b"retry-after"] == b"1"
    assert headers[b"cache-control"] == b"no-store"


def test_waiting_request_can_be_cancelled_while_last_response_send_is_held():
    async def scenario():
        service = ControlledService()
        active = service.request("/first", hold=True)
        await service.entered["/first"].wait()
        waiting = service.request("/waiting")
        await asyncio.sleep(0)
        assert_busy(await service.request("/overflow"))
        assert not service.entered["/overflow"].is_set()
        assert not service.entered["/waiting"].is_set()
        assert await service.request("/life", kind="lifespan") == [{"type": "lifespan.startup.complete"}]

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        replacement = service.request("/replacement")
        await asyncio.sleep(0)
        service.release["/first"].set()
        assert (await active)[1]["body"] == b"/first"
        assert (await replacement)[1]["body"] == b"/replacement"

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_timeout_and_downstream_errors_leave_service_available():
    async def scenario():
        service = ControlledService(wait_seconds=0.02)
        active = service.request("/first", hold=True)
        await service.entered["/first"].wait()
        assert_busy(await service.request("/overdue"))
        assert not service.entered["/overdue"].is_set()
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        with pytest.raises(LookupError):
            await service.request("/application-error")
        with pytest.raises(BrokenPipeError):
            await service.request("/send-error", send_failure=True)
        assert await service.request("/gone", disconnected=True) == []
        assert (await service.request("/recovered"))[1]["body"] == b"/recovered"

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_overflow_and_cancelled_waiters_respect_active_limit_under_burst():
    async def scenario():
        service = ControlledService(active=2, waiting=5)
        held = [service.request(f"/held-{i}", hold=True) for i in range(2)]
        await asyncio.gather(*(service.entered[f"/held-{i}"].wait() for i in range(2)))
        burst = [service.request(f"/burst-{i}") for i in range(30)]
        await asyncio.sleep(0)
        burst[1].cancel()
        burst[3].cancel()
        for i in range(2):
            service.release[f"/held-{i}"].set()
        responses = await asyncio.gather(*burst, return_exceptions=True)
        cancelled = sum(isinstance(result, asyncio.CancelledError) for result in responses)
        statuses = Counter(result[0]["status"] for result in responses if isinstance(result, list))
        assert cancelled == 2 and statuses == {200: 3, 503: 25}
        assert service.maximum == 2
        await asyncio.gather(*held)
        assert (await service.request("/tail"))[1]["body"] == b"/tail"

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize(("flags", "idle"), [((), 31), (("--pilot-bounded-http",), 159)])
def test_idle_keepalives_do_not_block_patient_sign_in(tmp_path, flags, idle):
    store = PilotStore(tmp_path / "pilot.sqlite")
    visit, invite, *_ = publish(store)
    assert visit and invite
    with live_url(store.path, "--pilot", *flags) as origin, ExitStack() as stack:
        clients = [stack.enter_context(closing(HTTPConnection(urlsplit(origin).netloc, timeout=5))) for _ in range(idle)]
        for conn in clients:
            conn.request("GET", "/healthz")
            assert json.loads(conn.getresponse().read()) == {"ready": True}
        first = clients[0].sock
        assert first is not None
        with httpx.Client(base_url=origin, trust_env=False, headers={"Origin": origin}) as patient:
            login = patient.post("/api/invite", json={"code": invite})
            assert login.status_code == 200
            assert patient.get("/api/visits/" + visit).raise_for_status().json()["id"] == visit
            clients[0].request("GET", "/healthz")
            assert json.loads(clients[0].getresponse().read()) == {"ready": True}
            assert clients[0].sock is first


@pytest.mark.parametrize("flags", [(), ("--pilot-bounded-http",)])
def test_pilot_cli_still_bounds_active_work_and_queue(monkeypatch, tmp_path, flags):
    service = ControlledService()
    monkeypatch.setattr(sys, "argv", ["continucare_v2", "--db", str(tmp_path / "pilot.sqlite"), "--pilot", *flags])
    monkeypatch.setattr(cli, "create_pilot_app", lambda *a, **kw: service.service)
    calls = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **options: calls.append((app, options)))
    cli.main()
    (service.admission, options), = calls
    assert 160 < options["limit_concurrency"] <= 4096

    async def scenario():
        active = [service.request(f"/active-{i}", hold=True) for i in range(24)]
        await asyncio.gather(*(service.entered[f"/active-{i}"].wait() for i in range(24)))
        waiting = [service.request(f"/waiting-{i}") for i in range(104)]
        await asyncio.sleep(0)
        assert_busy(await service.request("/overflow"))
        for i in range(24):
            service.release[f"/active-{i}"].set()
        results = await asyncio.gather(*active, *waiting)
        assert all(messages[0]["status"] == 200 for messages in results)
        assert service.maximum == 24
        assert (await service.request("/later"))[1]["body"] == b"/later"

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))
