import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from continucare_v2.harness import CareHarness
from continucare_v2.models import (
    COMPLETIONS,
    COMPUTRIX_HOST,
    ChatRanker,
    hosted_lingsante,
)


def test_first_party_hosted_payload_uses_private_key_only_as_bearer(monkeypatch):
    calls = []

    class Response:
        status = 200

        def read(self, _limit):
            content = json.dumps({"ids": ["visit-papers", "visit"]})
            return json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    class HTTPSConnection:
        def __init__(self, host, timeout):
            assert (host, timeout) == (COMPUTRIX_HOST, 12)

        def request(self, method, path, body, headers):
            assert (method, path) == ("POST", COMPLETIONS)
            assert headers["Authorization"] == "Bearer synthetic-auth-fixture"
            calls.append(json.loads(body))

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr("continucare_v2.models.http.client.HTTPSConnection", HTTPSConnection)
    key = "synthetic-auth-fixture"
    ranker = hosted_lingsante(key)
    assert key not in repr(ranker)
    result = CareHarness(ranker=ranker).inquire("模拟名称：仅供测试。复诊需要带什么？")
    assert result["model_state"] == "used"
    assert result["answers"][0]["citations"][0]["id"] == "visit-papers"
    payload = calls[0]
    assert payload["model"] == "lingsante-3.1-flash"
    assert not payload["stream"] and not payload["enable_thinking"]
    assert "response_format" not in payload and "tools" not in payload
    assert "模拟名称" not in str(payload) and key not in str(payload)


@pytest.mark.parametrize("redirect", [False, True])
def test_real_loopback_openai_compatible_http_contract(redirect, monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, json.loads(self.rfile.read(int(self.headers["content-length"])))))
            if redirect:
                self.send_response(302)
                self.send_header("Location", "https://example.invalid/")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            content = json.dumps({"ids": ["visit-papers", "visit"]})
            self.wfile.write(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

        def log_message(self, *_):
            pass

    monkeypatch.setenv("HTTP_PROXY", "http://example.invalid/")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as endpoint:
        worker = Thread(target=endpoint.serve_forever, daemon=True)
        worker.start()
        try:
            model = ChatRanker("local-fixture", endpoint.server_port)
            run = CareHarness(ranker=model).inquire("复诊需要带什么？")
            assert run["model_state"] == ("fallback" if redirect else "used")
            assert len(requests) == 1 and requests[0][0] == COMPLETIONS
            assert requests[0][1]["model"] == "local-fixture"
            format_contract = requests[0][1]["response_format"]
            assert format_contract["type"] == "json_schema"
            options = format_contract["json_schema"]["schema"]["properties"]["ids"]["items"]["enum"]
            assert options == ["visit", "visit-papers"]
        finally:
            endpoint.shutdown()
            worker.join(timeout=2)


def test_hosted_mode_requires_key():
    with pytest.raises(ValueError, match="API_KEY"):
        hosted_lingsante("")
