"""Independently check queued and lost near-term patient report receipts over real local TCP."""

import argparse
import asyncio
import json
import socket
import sqlite3
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol

SEAL = "6d7c34e057c727b0e5a8a21bd9b2a584a09119ccb0aed66539db8e8f8d35a833"
LIMITS = {"active": 1, "waiting": 1, "wait_seconds": 0.8}
HEADER = b"x-continucare-lab-probe"
HERE = Path(__file__).resolve().parent


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


@dataclass
class Probe:
    mode: str
    expected: bytes | None = None
    timeline: list[str] = field(default_factory=list)
    admission: Event = field(default_factory=Event)
    wire: Event = field(default_factory=Event)
    disconnect: Event = field(default_factory=Event)
    reached_gate: Event = field(default_factory=Event)
    finished: Event = field(default_factory=Event)
    gate: asyncio.Event | None = None
    entered: float = 0
    responded: float = 0
    wire_complete: bool = False
    downstream: bool = False
    response_status: int | None = None
    cancelled: bool = False
    error: str | None = None
    receive_types: list[str] = field(default_factory=list)
    receive_bytes: int = 0


def saw(event):
    assert event.wait(timeout=5), "local observation event missing"


class Lab:
    def __init__(self, app_factory, admission, outer_limit):
        self.app_factory, self.admission, self.outer_limit = (
            app_factory,
            admission,
            outer_limit,
        )
        self.probes = {}
        self.loop = None

    def add(self, mode, expected=None):
        tag = uuid4().hex
        probe = Probe(mode, expected)
        self.probes[tag.encode()] = probe
        return tag, probe

    def from_scope(self, scope):
        if scope and scope.get("type") == "http":
            return self.probes.get(dict(scope["headers"]).get(HEADER))

    def snapshot(self):
        async def in_loop():
            return {
                "waiting": self.throttle._waiting,
                "free_activity": self.throttle._active._value,
            }

        return asyncio.run_coroutine_threadsafe(in_loop(), self.loop).result(timeout=5)

    def release(self, probe):
        assert probe.gate is not None
        self.loop.call_soon_threadsafe(probe.gate.set)

    @contextmanager
    def serve(self, database, hospital):
        lab = self

        class WireWitness(H11Protocol):
            def data_received(self, data):
                super().data_received(data)
                probe = lab.from_scope(self.scope)
                if (
                    probe
                    and probe.expected is not None
                    and self.cycle
                    and not self.cycle.more_body
                    and not probe.wire.is_set()
                ):
                    probe.wire_complete = bytes(self.cycle.body) == probe.expected
                    probe.timeline.append("transport_full_request")
                    probe.wire.set()

            def connection_lost(self, exc):
                super().connection_lost(exc)
                probe = lab.from_scope(self.scope)
                if probe and self.cycle and self.cycle.disconnected:
                    probe.timeline.append("transport_disconnected")
                    probe.disconnect.set()

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
            app = self.app_factory(database, origin=origin, hospital=hospital)

            async def downstream(scope, receive, send):
                probe = lab.from_scope(scope)
                if probe is None:
                    await app(scope, receive, send)
                    return
                probe.downstream = True
                probe.timeline.append("downstream_enter")
                if probe.mode == "hold_read":
                    probe.gate = asyncio.Event()
                    probe.timeline.append("read_held")
                    probe.reached_gate.set()
                    await probe.gate.wait()

                async def through_receive():
                    message = await receive()
                    kind = message["type"]
                    probe.receive_types.append(kind)
                    probe.receive_bytes += len(message.get("body", b""))
                    probe.timeline.append(kind)
                    return message

                async def through_send(message):
                    if (
                        probe.mode == "hold_receipt"
                        and message["type"] == "http.response.body"
                        and probe.gate is None
                    ):
                        probe.gate = asyncio.Event()
                        probe.timeline.append("pre_body_gate")
                        probe.reached_gate.set()
                        await probe.gate.wait()
                        probe.timeline.append("response_body_released")
                    await send(message)

                await app(scope, through_receive, through_send)

            self.throttle = self.admission(downstream, **LIMITS)

            async def observed(scope, receive, send):
                probe = lab.from_scope(scope)
                if probe is None:
                    await self.throttle(scope, receive, send)
                    return
                self.loop = asyncio.get_running_loop()
                probe.entered = monotonic()
                probe.timeline.append("admission_enter")
                probe.admission.set()

                async def witnessed_send(message):
                    if message["type"] == "http.response.start":
                        probe.response_status = message["status"]
                        probe.responded = monotonic()
                        probe.timeline.append("application_response_start")
                    await send(message)

                try:
                    await self.throttle(scope, receive, witnessed_send)
                except asyncio.CancelledError:
                    probe.cancelled = True
                    raise
                except Exception as problem:
                    probe.error = type(problem).__name__
                    raise
                finally:
                    probe.timeline.append("application_finally")
                    probe.finished.set()

            server = uvicorn.Server(
                uvicorn.Config(
                    observed,
                    http=WireWitness,
                    ws="none",
                    lifespan="off",
                    log_level="critical",
                    limit_concurrency=self.outer_limit,
                    access_log=False,
                )
            )
            thread = Thread(
                target=server.run, kwargs={"sockets": [listener]}, daemon=True
            )
            thread.start()
            try:
                deadline = monotonic() + 6
                while not server.started:
                    if not thread.is_alive() or monotonic() >= deadline:
                        raise RuntimeError("Uvicorn did not start")
                    sleep(0.01)
                yield origin
            finally:
                if self.loop:
                    for probe in self.probes.values():
                        if probe.gate and not probe.finished.is_set():
                            self.release(probe)
                server.should_exit = True
                thread.join(timeout=6)
                if thread.is_alive():
                    raise RuntimeError("Uvicorn did not stop")


def command_on(client, path, command, lab, mode):
    request = client.build_request("POST", path, json=command)
    tag, probe = lab.add(mode, request.content)
    request.headers[HEADER.decode()] = tag
    request.headers["Connection"] = "close"
    return request, probe


@contextmanager
def stream(request):
    assert request.url.host == "127.0.0.1"
    with socket.create_connection(("127.0.0.1", request.url.port), timeout=5) as tcp:
        start = request.method.encode() + b" " + request.url.raw_path + b" HTTP/1.1\r\n"
        headers = b"".join(
            key + b": " + value + b"\r\n" for key, value in request.headers.raw
        )
        tcp.sendall(start + headers + b"\r\n" + request.content)
        yield tcp


def response_head(tcp):
    raw = b""
    while b"\r\n\r\n" not in raw:
        more = tcp.recv(4096)
        assert more
        raw += more
    head, initial = raw.split(b"\r\n\r\n", 1)
    status, *raw_headers = head.decode("ascii").split("\r\n")
    return (
        int(status.split()[1]),
        {
            name.lower(): value.strip()
            for name, value in (item.split(":", 1) for item in raw_headers)
        },
        initial,
    )


def body_from(tcp, length, initial):
    data = initial
    while len(data) < length:
        more = tcp.recv(4096)
        assert more
        data += more
    assert len(data) == length
    return json.loads(data)


@contextmanager
def hold_reader(lab, client):
    tag, monitor = lab.add("hold_read")
    request = client.build_request(
        "GET", "/healthz", headers={HEADER.decode(): tag, "Connection": "close"}
    )
    with stream(request) as tcp:
        saw(monitor.reached_gate)
        assert lab.snapshot() == {"waiting": 0, "free_activity": 0}
        yield monitor
        lab.release(monitor)
        saw(monitor.finished)
        status, _, _ = response_head(tcp)
        assert status == 200


def ordinary_client(ward):
    visit = ward.publish()
    base = f"/api/visits/{visit}"
    invite = ward.api(
        "day", base + "/deliver", {"revision": "1", "request_id": uuid4().hex}
    )
    return visit, ward.client(invite["access_code"], invite=True)


def lookup(client, visit, command):
    response = client.post(
        f"/api/visits/{visit}/checkin-receipt",
        json={"request_id": command["request_id"], "action": "lookup"},
    )
    assert response.status_code == 200
    return response.json()


def exact_records(ward, visit, command):
    with closing(
        sqlite3.connect(f"{ward.database.resolve().as_uri()}?mode=ro", uri=True)
    ) as db:
        rows = db.execute(
            "SELECT id, revision, trend, body FROM followup_checkins WHERE visit_id=? AND request_id=?",
            (visit, command["request_id"]),
        ).fetchall()
    assert len(rows) <= 1
    if rows:
        assert tuple(rows[0][1:]) == (
            int(command["revision"]),
            command["trend"],
            command["body"],
        )
    return rows


def fields(name):
    return {
        "revision": "1",
        "trend": "same",
        "body": "合成患者本地核对，步行情况如常。 " + name,
        "request_id": uuid4().hex,
    }


def compact(probe):
    return {
        "wire_complete": probe.wire_complete,
        "wire_bytes": len(probe.expected),
        "timeline": probe.timeline,
        "downstream": probe.downstream,
        "asgi_receive": probe.receive_types,
        "asgi_body_bytes": probe.receive_bytes,
        "asgi_response_status": probe.response_status,
        "task_cancelled": probe.cancelled,
        "application_exception": probe.error,
    }


def queued_disconnect(ward, lab, client, visit, path, command):
    before_lookup = lookup(client, visit, command)
    assert before_lookup == {"state": "unknown"}
    request, queued = command_on(client, path, command, lab, "watch")
    with hold_reader(lab, client):
        with stream(request) as tcp:
            saw(queued.wire)
            saw(queued.admission)
            queued_state = lab.snapshot()
            assert queued.wire_complete and queued_state == {
                "waiting": 1,
                "free_activity": 0,
            }
            assert not queued.downstream
            tcp.shutdown(socket.SHUT_RDWR)
        saw(queued.disconnect)
        after_fin = lab.snapshot()
        assert (
            after_fin == queued_state
            and not queued.downstream
            and not queued.finished.is_set()
        )
        rows_before_release = len(exact_records(ward, visit, command))
        assert rows_before_release == 0

    saw(queued.finished)
    final_capacity = lab.snapshot()
    after_lookup = lookup(client, visit, command)
    durable = exact_records(ward, visit, command)
    assert final_capacity == {"waiting": 0, "free_activity": 1}
    assert (
        queued.downstream
        and queued.receive_types == ["http.disconnect"]
        and queued.receive_bytes == 0
    )
    assert not queued.cancelled and after_lookup == {"state": "unknown"} and not durable
    return {
        "probe": compact(queued),
        "queued_state": queued_state,
        "after_transport_close": after_fin,
        "after_unblocking": final_capacity,
        "lookup": [before_lookup["state"], after_lookup["state"]],
        "sqlite_rows_before_unblocking": rows_before_release,
        "sqlite_rows_final": len(durable),
    }


def wait_expires(ward, lab, client, visit, path, command):
    request, queued = command_on(client, path, command, lab, "watch")
    with hold_reader(lab, client):
        with stream(request) as tcp:
            saw(queued.wire)
            saw(queued.admission)
            assert queued.wire_complete and lab.snapshot() == {
                "waiting": 1,
                "free_activity": 0,
            }
            status, headers, start = response_head(tcp)
            error = body_from(tcp, int(headers["content-length"]), start)
            saw(queued.finished)
        duration_matches = (
            queued.responded - queued.entered >= LIMITS["wait_seconds"] * 0.98
        )
        expired_state = lab.snapshot()
        assert expired_state == {"waiting": 0, "free_activity": 0}
        assert (
            not queued.downstream
            and not queued.receive_types
            and not exact_records(ward, visit, command)
        )
    assert status == 503 and error["code"] == "pilot_overloaded" and duration_matches
    assert headers["cache-control"] == "no-store" and headers["retry-after"] == "1"
    before = lookup(client, visit, command)
    saved = client.post(path, json=command)
    repeated = client.post(path, json=command)
    after = lookup(client, visit, command)
    [row] = exact_records(ward, visit, command)
    assert (
        before == {"state": "unknown"}
        and saved.status_code == repeated.status_code == 201
    )
    assert saved.json() == repeated.json() == {"id": row[0]}
    assert after["state"] == "recorded" and after["id"] == row[0]
    return {
        "probe": compact(queued),
        "http": [status, saved.status_code, repeated.status_code],
        "overload": {
            "code": error["code"],
            "wait_matches_limit": duration_matches,
            "retry_after": headers["retry-after"],
            "cache_control": headers["cache-control"],
        },
        "after_expiration_while_active_held": expired_state,
        "lookup": [before["state"], after["state"]],
        "sqlite_rows_at_timeout": 0,
        "sqlite_rows_final": 1,
        "same_receipt_id": True,
        "original_content_exact": True,
    }


def lost_receipt(ward, lab, client, visit, path, command):
    original = lookup(client, visit, command)
    assert original == {"state": "unknown"}
    request, accepted = command_on(client, path, command, lab, "hold_receipt")
    with stream(request) as tcp:
        saw(accepted.wire)
        received, headers, body = response_head(tcp)
        saw(accepted.reached_gate)
        [committed] = exact_records(ward, visit, command)
        assert (
            accepted.wire_complete
            and received == 201
            and int(headers["content-length"]) > 0
            and not body
        )
        assert (
            lab.snapshot() == {"waiting": 0, "free_activity": 0}
            and not accepted.finished.is_set()
        )
        tcp.shutdown(socket.SHUT_RDWR)
    saw(accepted.disconnect)
    held_capacity = lab.snapshot()
    assert (
        held_capacity == {"waiting": 0, "free_activity": 0}
        and not accepted.finished.is_set()
    )
    assert exact_records(ward, visit, command) == [committed]
    lab.release(accepted)
    saw(accepted.finished)
    assert (
        lab.snapshot() == {"waiting": 0, "free_activity": 1} and not accepted.cancelled
    )
    before_retry = lookup(client, visit, command)
    retried = client.post(path, json=command)
    after_retry = lookup(client, visit, command)
    assert before_retry == after_retry and before_retry["state"] == "recorded"
    assert (
        retried.status_code == 201
        and retried.json() == {"id": committed[0]}
        and before_retry["id"] == committed[0]
    )
    assert exact_records(ward, visit, command) == [committed]
    return {
        "probe": compact(accepted),
        "real_response_head": {
            "status": received,
            "body_received": len(body),
            "body_expected": int(headers["content-length"]),
        },
        "after_transport_close": held_capacity,
        "lookup": [original["state"], before_retry["state"], after_retry["state"]],
        "retry_status": retried.status_code,
        "sqlite_rows_before_close": 1,
        "sqlite_rows_final": 1,
        "same_receipt_id": True,
        "original_content_exact": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, required=True)
    parser.add_argument("--ward-base", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    app, ward_base = args.app.resolve(), args.ward_base.resolve()
    assert sha(HERE / "scenarios.json") == SEAL
    assert (
        sha(ward_base / "synthetic.py")
        == "17e0924224ef0fe78a5fbedb888e952eb0cc9c5fae06960090373f90ad3c27ed"
    )
    sys.path[:0] = [str(app), str(ward_base)]

    import synthetic

    from continucare_v2 import pilot, pilot_admission

    assert Path(pilot.__file__).resolve().parents[1] == app
    assert Path(pilot_admission.__file__).resolve().parents[1] == app
    assert Path(synthetic.__file__).resolve().parent == ward_base
    tests = {
        operation.__name__: operation
        for operation in (queued_disconnect, wait_expires, lost_receipt)
    }
    policy = json.loads((HERE / "scenarios.json").read_text())
    rounds = []
    with TemporaryDirectory(prefix="tcp-near-term-receipts-") as directory:
        for sequence, ordering in enumerate(policy["repeat"], start=1):
            order = ordering.split(",")
            outcomes = {}
            for name in order:
                folder = Path(directory) / f"{sequence}-{name}"
                folder.mkdir()
                lab = Lab(
                    pilot.create_pilot_app,
                    pilot_admission.PilotHttpAdmission,
                    pilot_admission.HTTP_CONNECTION_LIMIT,
                )
                with (
                    patch.object(synthetic, "serve", lab.serve),
                    synthetic.Ward(folder, day="2026-12-03", population=0).online(
                        seed=False
                    ) as ward,
                ):
                    visit, client = ordinary_client(ward)
                    path = f"/api/visits/{visit}/checkins"
                    outcomes[name] = tests[name](
                        ward, lab, client, visit, path, fields(name)
                    )
                    print(f"{sequence} {name} verified", flush=True)
            rounds.append({"order": order, "outcomes": outcomes})
    for name in tests:
        assert rounds[0]["outcomes"][name] == rounds[1]["outcomes"][name]
    report = {
        "seal": SEAL,
        "application": {
            "admission": sha(app / "continucare_v2/pilot_admission.py"),
            "pilot": sha(app / "continucare_v2/pilot.py"),
            "store": sha(app / "continucare_v2/pilot_store.py"),
        },
        "limits": LIMITS,
        "uvicorn": uvicorn.__version__,
        "transport": "loopback TCP, Uvicorn h11, no transport body pre-read",
        "rounds": rounds,
        "stable_reverse_order": True,
    }
    with args.output.open("x") as stream:
        stream.write(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )


if __name__ == "__main__":
    main()
