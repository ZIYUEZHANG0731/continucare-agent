"""Run terminal handoffs in two browsers through a calibrated local TCP relay."""

import argparse
import json
import shutil
import socket
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from itertools import permutations
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, perf_counter, sleep, thread_time
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import uvicorn
from loopback_link import PROFILES, linked_socket
from playwright.sync_api import expect, sync_playwright

from continucare_v2 import pilot_terminal_gzip
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day

PATH = "/api/terminal"
TRANSFER = PATH + "/reassign"
RECEIPT = PATH + "/reassign-receipt"
MODES = {"identity": 0, "gzip-1": 1, "gzip-5": 5}
ENGINES = ("chromium", "webkit")
CALIBRATION_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Fixture:
    terminal_access: str
    terminal_id: str
    peer_token: str
    peer_id: str
    outgoing: str
    recipient: str
    first: str
    second: str
    sentinel: str
    sentinel_basis: str
    background: str


def seed(database):
    store = PilotStore(database)
    _, doctor_key = store.issue_staff("合成主治医生", "doctor")
    doctor = store.login(doctor_key)
    outgoing, _ = store.issue_staff("合成原班护士", "nurse")
    recipient, _ = store.issue_staff("合成接班护士", "nurse")
    background, _ = store.issue_staff("合成背景护士", "nurse")
    for index in range(58):
        store.issue_staff("合成队列医护 " + str(index), ("doctor", "nurse")[index % 2])
    terminal, access = store.issue_staff("合成交接终端", "terminal")
    peer, peer_access = store.issue_staff("合成另一终端", "terminal")
    peer_token = store.login(peer_access)

    def publish(nurse, label, offset):
        fields = {"kind": "check-appointment", "label": label, "instruction": "合成随访安排。",
                  "provenance": "合成签署", "contact": "010-55550123",
                  "appointment": (local_day() + timedelta(days=offset)).isoformat()}
        return store.publish(doctor, fields, uuid4().hex, nurse=nurse)["id"]

    sentinel = publish(background, "合成哨兵随访", 2)
    first = publish(outgoing, "合成正常交班", 3)
    second = publish(outgoing, "合成需核对回执", 4)
    for index in range(477):
        publish(background, f"合成背景病例 {index:03}", 6)
    board = store.terminal_status(peer_token)
    assert len(board["visits"]) == 480 and len(board["staff"]) == 62 and board["visits"][0]["id"] == sentinel
    basis = board["visits"][0]["nurse_basis"]
    return Fixture(access, terminal, peer_token, peer, outgoing, recipient, first, second, sentinel, basis, background)


class Observation:
    def __init__(self, app):
        self.app = app
        self.http = []
        self.projection_ms = []
        self.compression_ms = []

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path in ("/_bench/link", "/_bench/tiny"):
            if scope["method"] == "POST":
                received = 0
                while True:
                    message = await receive()
                    received += len(message.get("body", b""))
                    if not message.get("more_body"):
                        break
                assert received == CALIBRATION_BYTES
                body = b"OK"
            else:
                body = bytes(CALIBRATION_BYTES if path == "/_bench/link" else 10)
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return

        if not path.startswith("/api/"):
            await self.app(scope, receive, send)
            return

        packet = {"path": path, "method": scope["method"], "bytes": 0}

        async def observed(message):
            if message["type"] == "http.response.start":
                headers = dict(message["headers"])
                packet.update(status=message["status"], coding=headers.get(b"content-encoding", b"").decode(),
                              etag=headers.get(b"etag", b"").decode())
                received = dict(scope["headers"])
                packet["validated"] = b"if-none-match" in received
            if message["type"] == "http.response.body":
                packet["bytes"] += len(message.get("body", b""))
                if not message.get("more_body"):
                    self.http.append(packet)
            await send(message)

        await self.app(scope, receive, observed)


@contextmanager
def served(database, profile, level):
    with socket.socket() as relay, socket.socket() as upstream:
        relay.bind(("127.0.0.1", 0))
        upstream.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{relay.getsockname()[1]}"
        observed = Observation(create_pilot_app(database, origin=origin, terminal_gzip_level=level))
        terminal_status, compression = PilotStore.terminal_status, pilot_terminal_gzip.compress

        def measured_projection(store, *args, **kwargs):
            start = thread_time()
            try:
                return terminal_status(store, *args, **kwargs)
            finally:
                observed.projection_ms.append((thread_time() - start) * 1000)

        def measured_compression(*args, **kwargs):
            start = thread_time()
            try:
                return compression(*args, **kwargs)
            finally:
                observed.compression_ms.append((thread_time() - start) * 1000)

        with (
            patch.object(PilotStore, "terminal_status", measured_projection),
            patch.object(pilot_terminal_gzip, "compress", measured_compression),
            linked_socket(relay, upstream.getsockname()[1], profile) as link,
        ):
            server = uvicorn.Server(uvicorn.Config(observed, access_log=False, log_level="warning", ws="none"))
            worker = Thread(target=server.run, kwargs={"sockets": [upstream]}, daemon=True)
            worker.start()
            try:
                deadline = monotonic() + 6
                while not server.started:
                    if not worker.is_alive() or monotonic() > deadline:
                        raise RuntimeError("Local pilot failed to start")
                    sleep(0.02)
                yield origin, observed, link
            finally:
                server.should_exit = True
                worker.join(8)
                if worker.is_alive():
                    raise RuntimeError("Local pilot did not stop")


def measure_link(database, profile):
    with served(database, profile, 0) as (origin, _, _), httpx.Client(base_url=origin, trust_env=False) as client:
        client.get("/_bench/tiny").raise_for_status()

        def timed(method, target, content=None):
            began = perf_counter()
            response = client.request(method, target, content=content)
            response.raise_for_status()
            return perf_counter() - began, len(response.content)

        latency, received = timed("GET", "/_bench/tiny")
        assert received == 10
        down, received = timed("GET", "/_bench/link")
        assert received == CALIBRATION_BYTES
        up, received = timed("POST", "/_bench/link", bytes(CALIBRATION_BYTES))
        assert received == 2
    nominal = CALIBRATION_BYTES * 8 / (profile.mbps * 1_000_000) if profile.mbps else None
    if nominal is not None:
        assert all(0.95 <= (measured - latency) / nominal <= 1.18 for measured in (down, up))
    return {"tiny_warm_ms": round(latency * 1000, 2), "download_1mib_ms": round(down * 1000, 2),
            "upload_1mib_ms": round(up * 1000, 2)}


def peer_handoff(origin, fixture):
    headers = {"Origin": origin, "Cookie": "continucare_pilot=" + fixture.peer_token,
               "X-Continu-Actor": fixture.peer_id}
    command = {"visit": fixture.sentinel, "nurse": fixture.recipient, "basis": fixture.sentinel_basis,
               "request_id": uuid4().hex}
    with httpx.Client(base_url=origin, trust_env=False) as client:
        response = client.post(TRANSFER, headers=headers, json=command)
        assert response.status_code == 200 and response.json() == {"saved": True}
    return command


def verify_records(database, commands, fixture):
    with sqlite3.connect(database) as db:
        for command in commands:
            records = db.execute("""SELECT visit_id,actor_id,new_owner FROM followup_staff_transfers
                                    WHERE request_id=?""", (UUID(command["request_id"]).hex,)).fetchall()
            actor = fixture.peer_id if command["visit"] == fixture.sentinel else fixture.terminal_id
            assert records == [(command["visit"], actor, command["nurse"])]


def workflow(browser, database, profile, level, fixture):
    with (
        served(database, profile, level) as (origin, observed, link),
        browser.new_context(viewport={"width": 1200, "height": 825}) as context,
    ):
        page = context.new_page()
        page.set_default_timeout(15_000)
        page.add_init_script("""(() => {
          const previous = window.setInterval;
          window.setInterval = (callback, period, ...args) => {
            if (period === 5000 && !window.replayBoardPoll) {
              window.replayBoardPoll = () => callback(...args);
              return 0;
            }
            return previous(callback, period, ...args);
          };
        })()""")
        errors = []
        page.on("pageerror", lambda exception: errors.append(str(exception)))
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(fixture.terminal_access)
        queue = page.get_by_role("region", name="随访运营")
        read_start = len(observed.http)
        frame_start = [direction.bytes_forwarded for direction in link]
        checkpoints = {}
        began = checkpoint = perf_counter()

        def checkpoint_at(name):
            nonlocal checkpoint
            after = perf_counter()
            checkpoints[name] = round((after - checkpoint) * 1000, 2)
            checkpoint = after

        page.get_by_role("button", name="进入工作区", exact=True).click()
        expect(queue.get_by_role("heading", name="随访交接", exact=True)).to_be_visible(timeout=15_000)
        checkpoint_at("login")
        board_count = sum(packet["path"] == PATH for packet in observed.http)
        with page.expect_response(lambda response: response.url.endswith(PATH)):
            page.evaluate("window.replayBoardPoll()")
        assert sum(packet["path"] == PATH for packet in observed.http) == board_count + 1
        checkpoint_at("unchanged_poll")

        commands = [peer_handoff(origin, fixture)]
        with page.expect_response(lambda response: response.url.endswith(PATH)):
            page.evaluate("window.replayBoardPoll()")
        expect(queue.locator("#staffing-" + fixture.sentinel)).to_contain_text("合成接班护士", timeout=15_000)
        checkpoint_at("dirty_poll_with_peer_change")

        page.get_by_label("按负责护士查看").select_option(fixture.outgoing)
        expect(queue.get_by_role("heading", name="合成原班护士的交班清单")).to_be_visible()

        def select_new_owner(visit):
            row = queue.get_by_role("listitem").filter(has=page.locator("#staffing-" + visit))
            row.get_by_text("交接给另一位护士", exact=True).click()
            row.get_by_label("接手护士", exact=True).select_option(fixture.recipient)
            return row

        first_row = select_new_owner(fixture.first)
        with page.expect_response(lambda response: response.url.endswith(TRANSFER)) as saved:
            first_row.get_by_role("button", name="确认交接", exact=True).click()
        assert saved.value.ok
        commands.append(saved.value.request.post_data_json)
        expect(queue.locator("#terminal-shift-receipt")).to_contain_text("当前由合成接班护士负责", timeout=15_000)
        checkpoint_at("normally_confirmed_transfer")

        second_row = select_new_owner(fixture.second)
        page.evaluate("""() => {
          const actual = window.fetch;
          window.fetch = async (url, options) => {
            const response = await actual(url, options);
            if (url !== "/api/terminal/reassign" || !response.ok) return response;
            window.fetch = actual;
            await response.text();
            throw new TypeError("Synthetic response loss after server commit");
          };
        }""")
        with page.expect_response(lambda response: response.url.endswith(TRANSFER)) as lost:
            second_row.get_by_role("button", name="确认交接", exact=True).click()
        assert lost.value.ok
        commands.append(lost.value.request.post_data_json)
        expect(second_row.locator("#review-nurse-" + fixture.second)).to_contain_text("交接结果待确认")
        with page.expect_response("**/api/terminal/reassign-receipt?*") as checked:
            second_row.get_by_role("button", name="核对本次交接", exact=True).click()
        assert checked.value.ok and checked.value.json()["saved"] is True
        receipt = queue.locator("#verified-terminal-handoff")
        expect(receipt).to_contain_text("当前负责护士是 合成接班护士", timeout=15_000)
        expect(receipt).to_be_focused()
        checkpoint_at("recovered_transfer_receipt")
        elapsed = round((perf_counter() - began) * 1000, 2)
        frames = [direction.bytes_forwarded - before for direction, before in zip(link, frame_start, strict=True)]
        network = observed.http[read_start:]
        board = [packet for packet in network if packet["path"] == PATH]
        assert not errors, errors
        assert [packet["status"] for packet in board] == [200, 304, 200, 200, 200], board
        assert board[1]["validated"] and board[1]["etag"] == board[0]["etag"]
        assert board[1]["bytes"] == 0 and not board[1]["coding"]
        assert all(packet["coding"] == ("gzip" if level else "") for packet in board if packet["status"] == 200)
        assert all(packet["status"] in (200, 304) for packet in network)
        assert len(observed.projection_ms) == 4 and len(observed.compression_ms) == (4 if level else 0)
        assert [item["visit"] for item in commands] == [fixture.sentinel, fixture.first, fixture.second]
        verify_records(database, commands, fixture)
        return {"elapsed_ms": elapsed, "phases": checkpoints, "api_response_bytes": sum(p["bytes"] for p in network),
                "terminal_response_bytes": sum(p["bytes"] for p in board), "tcp_up": frames[0], "tcp_down": frames[1],
                "api_calls": len(network), "terminal_statuses": [p["status"] for p in board],
                "projection_cpu_ms": observed.projection_ms, "compression_cpu_ms": observed.compression_ms}


def distribution(values):
    ordered = sorted(values)
    return {"n": len(ordered), "p50": round(median(ordered), 2), "p95": round(ordered[ceil(len(ordered) * 0.95) - 1], 2)}


def summaries(rows):
    result = []
    for engine, link, mode in sorted({(r["engine"], r["link"], r["mode"]) for r in rows}):
        found = [r for r in rows if (r["engine"], r["link"], r["mode"]) == (engine, link, mode)]
        result.append({"engine": engine, "link": link, "mode": mode,
                       "elapsed_ms": distribution([r["elapsed_ms"] for r in found]),
                       "terminal_response_bytes": distribution([r["terminal_response_bytes"] for r in found]),
                       "tcp_down": distribution([r["tcp_down"] for r in found]),
                       "phase_ms": {name: distribution([r["phases"][name] for r in found]) for name in found[0]["phases"]},
                       "projection_cpu_ms": distribution([m for r in found for m in r["projection_cpu_ms"]]),
                       "compression_cpu_ms": distribution([m for r in found for m in r["compression_cpu_ms"]])
                       if found[0]["compression_cpu_ms"] else None,
                       "api_calls": distribution([r["api_calls"] for r in found])})
    return result


def replay(args, root):
    initial = root / "initial.sqlite"
    fixture = seed(initial)
    profiles = [profile for profile in PROFILES if profile.name in args.links]
    calibration = {profile.name: measure_link(initial, profile) for profile in profiles}
    measurements = []
    orders = list(permutations(MODES)) if not args.smoke else [tuple(MODES)]
    engine_versions = {}
    with sync_playwright() as api:
        for engine in args.engines:
            with getattr(api, engine).launch() as browser:
                engine_versions[engine] = browser.version
                for profile in profiles:
                    for block, order in enumerate(orders, 1):
                        for trial in range(args.repeats):
                            for mode in order:
                                database = root / "trial.sqlite"
                                shutil.copy2(initial, database)
                                row = workflow(browser, database, profile, MODES[mode], fixture)
                                measurements.append({"engine": engine, "link": profile.name, "block": block,
                                                     "trial": trial + 1, "mode": mode, **row})
                                for file in root.glob("trial.sqlite*"):
                                    file.unlink()
                        print(engine, profile.name, block, "complete", flush=True)
                        args.output.write_text(json.dumps(
                            {"calibration": calibration, "engine_versions": engine_versions, "orders": orders,
                             "summary": summaries(measurements), "measurements": measurements}, indent=2,
                        ) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engines", nargs="+", choices=ENGINES, default=ENGINES)
    parser.add_argument("--links", nargs="+", choices=[profile.name for profile in PROFILES],
                        default=[profile.name for profile in PROFILES])
    parser.add_argument("--repeats", type=int, default=2, choices=(1, 2, 3))
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continu-terminal-gzip-replay-") as directory:
        replay(args, Path(directory))


if __name__ == "__main__":
    main()
