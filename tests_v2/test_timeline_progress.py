import json
import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from secrets import token_hex
from threading import Barrier, Thread
from urllib.parse import urlsplit

import pytest

from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError
from continucare_v2.timeline_progress import TimelineProgress


@pytest.fixture(params=["sqlite", "postgresql"])
def progress(request, tmp_path):
    endpoint = ""
    if request.param == "postgresql":
        endpoint = os.environ.get("CONTINUCARE_TEST_TIMELINE_ENDPOINT", "")
        if not endpoint:
            pytest.skip("Set CONTINUCARE_TEST_TIMELINE_ENDPOINT to test Java with PostgreSQL")
    return TimelineProgress(PilotStore(tmp_path / "progress.sqlite"), endpoint)


def test_bookmark_lifecycle(progress):
    scope, other_scope, first, second = (token_hex(32) for _ in range(4))
    assert progress.read(scope) == ""

    with pytest.raises(WorkflowError) as failure:
        progress.save(scope, first, second)
    assert failure.value.status == 409
    assert progress.read(scope) == ""

    progress.save(scope, "", first)
    progress.save(scope, "", first)
    new_client = TimelineProgress(PilotStore(progress.store.path), progress.endpoint)
    assert new_client.read(scope) == first
    assert new_client.read(other_scope) == ""

    new_client.save(scope, first, second)
    new_client.save(scope, first, second)
    with pytest.raises(WorkflowError) as failure:
        progress.save(scope, "", first)
    assert failure.value.status == 409
    assert progress.read(scope) == second


@pytest.mark.parametrize("existing", [False, True], ids=["create", "update"])
def test_concurrent_bookmark_saves_compare_the_previous_snapshot(progress, existing):
    scope, first, second, third = (token_hex(32) for _ in range(4))
    previous = first if existing else ""
    if existing:
        progress.save(scope, "", previous)
    barrier = Barrier(2, timeout=5)

    def save(snapshot):
        barrier.wait()
        try:
            progress.save(scope, previous, snapshot)
        except WorkflowError as failure:
            assert failure.status == 409
            return ""
        return snapshot

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, (second, third)))
    assert results.count("") == 1
    assert progress.read(scope) == next(snapshot for snapshot in results if snapshot)


def test_invalid_values_are_rejected(progress):
    scope, snapshot = token_hex(32), token_hex(32)
    for invalid in ("", "a" * 63, "A" * 64, "a" * 64 + "\n", "patient"):
        with pytest.raises(WorkflowError) as failure:
            progress.read(invalid)
        assert failure.value.status == 400
        with pytest.raises(WorkflowError) as failure:
            progress.save(scope, "", invalid)
        assert failure.value.status == 400
    with pytest.raises(WorkflowError) as failure:
        progress.save(scope, "patient", snapshot)
    assert failure.value.status == 400
    assert progress.read(scope) == ""


@pytest.mark.parametrize("progress", ["postgresql"], indirect=True)
def test_java_rejects_invalid_wire_requests(progress):
    scope, snapshot = token_hex(32), token_hex(32)
    endpoint = urlsplit(progress.endpoint)
    java = HTTPConnection(endpoint.hostname, endpoint.port, timeout=3)
    wire_type = {"Content-Type": "application/octet-stream"}
    try:
        for body, headers, status in (
            (f"{scope}\n\n{snapshot}", {"Content-Type": "text/plain"}, 415),
            (f"{scope}\nwrong\n{snapshot}", wire_type, 400),
            (f"{scope}\n\n{snapshot}" + "a" * 200, wire_type, 400),
        ):
            java.request("POST", endpoint.path, body, headers)
            with java.getresponse() as response:
                assert response.status == status
                assert response.read() == b""
    finally:
        java.close()
    assert progress.read(scope) == ""


@pytest.mark.parametrize("progress", ["postgresql"], indirect=True)
def test_migration_cli_verifies_and_copies_only_missing_bookmarks(progress, tmp_path):
    source = PilotStore(tmp_path / "source.sqlite")
    local = TimelineProgress(source)
    missing, matching, conflict, extra, older, newer = (token_hex(32) for _ in range(6))
    for scope in (missing, matching, conflict):
        local.save(scope, "", older)
    progress.save(matching, "", older)
    progress.save(conflict, "", newer)
    progress.save(extra, "", newer)

    command = [sys.executable, "-m", "continucare_v2.migrate_timeline_progress", str(source.path),
               "--endpoint", progress.endpoint]

    def run(*options):
        result = subprocess.run([*command, *options], check=False, capture_output=True, text=True, timeout=10)
        assert result.stderr == ""
        return result.returncode, json.loads(result.stdout)

    assert run() == (1, {"source": 3, "matching": 1, "missing": 1, "conflicts": 1, "copy_accepted": 0})
    assert progress.read(missing) == ""
    assert run("--copy-missing") == (
        1, {"source": 3, "matching": 2, "missing": 0, "conflicts": 1, "copy_accepted": 1},
    )
    assert run("--copy-missing") == (
        1, {"source": 3, "matching": 2, "missing": 0, "conflicts": 1, "copy_accepted": 0},
    )
    assert progress.read(conflict) == newer
    assert progress.read(extra) == newer
    assert local.read(conflict) == older

    local.save(conflict, older, newer)
    assert run() == (0, {"source": 3, "matching": 3, "missing": 0, "conflicts": 0, "copy_accepted": 0})

    unvalidated = token_hex(32)
    local.save(unvalidated, "", older)
    with source.tx(write=True) as db:
        db.execute("INSERT INTO timeline_progress (scope, snapshot) VALUES ('invalid-scope', 'invalid-snapshot')")
    result = subprocess.run([*command, "--copy-missing"], check=False, capture_output=True, text=True, timeout=10)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "invalid-scope" not in result.stderr
    assert progress.read(unvalidated) == ""


def test_unavailable_java_does_not_use_sqlite(tmp_path):
    store = PilotStore(tmp_path / "fallback.sqlite")
    local = TimelineProgress(store)
    scope, previous, snapshot = (token_hex(32) for _ in range(3))
    local.save(scope, "", previous)
    with socket.socket() as unused_port:
        unused_port.bind(("127.0.0.1", 0))
        port = unused_port.getsockname()[1]
        java = TimelineProgress(store, f"http://127.0.0.1:{port}/timeline-progress")
        with pytest.raises(WorkflowError) as failure:
            java.read(scope)
        assert failure.value.status == 503
        with pytest.raises(WorkflowError) as failure:
            java.save(scope, previous, snapshot)
        assert failure.value.status == 503
    assert local.read(scope) == previous


def test_unexpected_java_response_is_unavailable(tmp_path):
    class UnexpectedResponse(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"not-a-hash")

    with HTTPServer(("127.0.0.1", 0), UnexpectedResponse) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}/timeline-progress"
        java = TimelineProgress(PilotStore(tmp_path / "malformed.sqlite"), endpoint)
        thread = Thread(target=server.handle_request, daemon=True)
        thread.start()
        with pytest.raises(WorkflowError) as failure:
            java.read(token_hex(32))
        assert failure.value.status == 503
        thread.join(timeout=3)
