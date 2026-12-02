import asyncio
import gzip

import pytest
from starlette.responses import Response
from starlette.testclient import TestClient
from test_terminal_poll import ORIGIN, opened
from test_terminal_poll import terminal_desk as terminal_desk  # noqa: PLC0414

from continucare_v2 import pilot_terminal_gzip
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_terminal_gzip import terminal_content_encoding

BODY = b"terminal board " * 200


@pytest.mark.parametrize(("offer", "status", "coding"), [
    ("", 200, None),
    ("identity", 200, None),
    ("gzip", 200, "gzip"),
    ("br, GZIP; q=0.25", 200, "gzip"),
    ("gzip;q=0, *;q=1.0", 200, None),
    ("gzip;q=0.1, identity;q=0.9", 200, None),
    ("gzip;q=0.9, identity;q=0.1", 200, "gzip"),
    ("*;q=0, gzip", 200, "gzip"),
    ("*;q=0, identity", 200, None),
    ("x-gzip", 200, "gzip"),
    ("gzip;q=2, identity", 200, None),
    ("br, identity;q=0", 406, None),
    ("gzip, gzip;q=0", 200, None),
])
def test_terminal_response_negotiates_explicit_qualities(offer, status, coding):
    original = Response(BODY, headers={"Vary": "Origin", "ETag": 'W/"sample"'})
    result = terminal_content_encoding(original, offer, 1)
    assert result.status_code == status
    assert result.headers["vary"] == "Origin, Accept-Encoding"
    assert result.headers.get("content-encoding") == coding
    assert int(result.headers["content-length"]) == len(result.body)
    if status == 200:
        assert result.headers["etag"] == 'W/"sample"'
        assert (gzip.decompress(result.body) if coding else result.body) == BODY


def test_terminal_response_leaves_small_conditional_and_encoded_bodies_intact():
    small = terminal_content_encoding(Response(b"short"), "gzip", 5)
    assert small.body == b"short" and "content-encoding" not in small.headers
    forced = terminal_content_encoding(Response(b"short"), "gzip, identity;q=0", 5)
    assert gzip.decompress(forced.body) == b"short"
    coded = gzip.compress(BODY)
    already = terminal_content_encoding(Response(coded, headers={"Content-Encoding": "gzip"}), "gzip", 5)
    assert already.body == coded and already.headers["content-encoding"] == "gzip"
    unchanged = terminal_content_encoding(Response(status_code=304, headers={"ETag": 'W/"sample"'}), "gzip", 5)
    assert not unchanged.body and "content-encoding" not in unchanged.headers
    assert unchanged.headers["vary"] == "Accept-Encoding"


@pytest.mark.parametrize("level", [1, 5])
def test_terminal_gzip_keeps_weak_validator_and_actor_scope_on_the_actual_route(terminal_desk, level, monkeypatch):
    monkeypatch.setattr(FollowupCadence, "tick", lambda _cadence: None)
    compression_calls = []
    original_compress = pilot_terminal_gzip.compress

    def measured_compress(*args, **kwargs):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        compression_calls.append(kwargs["compresslevel"])
        return original_compress(*args, **kwargs)

    monkeypatch.setattr(pilot_terminal_gzip, "compress", measured_compress)
    store, actor, _doctor, _fields, _visit, calls = terminal_desk
    peer = store.issue_staff("合成另一终端", "terminal")
    app = create_pilot_app(store.path, origin=ORIGIN, terminal_gzip_level=level)
    with TestClient(app, base_url=ORIGIN) as client, TestClient(app, base_url=ORIGIN) as other:
        opened(client, actor)
        opened(other, peer)
        plain = client.get("/api/terminal", headers={"Accept-Encoding": "identity"})
        compressed = client.get("/api/terminal", headers={"Accept-Encoding": "gzip"})
        assert plain.status_code == compressed.status_code == 200
        assert "content-encoding" not in plain.headers
        assert compressed.headers["content-encoding"] == "gzip"
        assert plain.headers["etag"] == compressed.headers["etag"]
        assert plain.headers["etag"].startswith("W/")
        plain_body, compressed_body = plain.json(), compressed.json()
        assert plain_body.pop("as_of") and compressed_body.pop("as_of")
        assert plain_body == compressed_body
        count = len(calls)
        validator = {"If-None-Match": plain.headers["etag"], "Accept-Encoding": "gzip"}
        cached = client.get("/api/terminal", headers=validator)
        assert cached.status_code == 304 and not cached.content
        assert "content-encoding" not in cached.headers
        assert cached.headers["etag"] == plain.headers["etag"] and len(calls) == count
        forbidden = client.get("/api/terminal", headers={**validator, "Accept-Encoding": "gzip;q=0, identity;q=0"})
        assert forbidden.status_code == 406 and not forbidden.content
        assert compression_calls == [level]
        other_board = other.get("/api/terminal", headers=validator)
        assert other_board.status_code == 200 and other_board.headers["etag"] != plain.headers["etag"]
        stale = other.get("/api/terminal", headers={**validator, "X-Continu-Actor": actor[0]})
        assert stale.status_code == 401 and "content-encoding" not in stale.headers
        head = client.head("/api/terminal", headers={"Accept-Encoding": "gzip"})
        assert head.status_code == 200 and not head.content and "content-encoding" not in head.headers
        desk = client.get("/api/visits", headers={"Accept-Encoding": "gzip"})
        assert desk.status_code == 200 and "content-encoding" not in desk.headers
