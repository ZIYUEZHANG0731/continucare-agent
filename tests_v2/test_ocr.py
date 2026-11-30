import json
import subprocess
from pathlib import Path

from starlette.testclient import TestClient

from continucare_v2.ocr import LocalOCR
from continucare_v2.server import create_app

ORIGIN = "http://127.0.0.1:8787"


def test_ocr_keeps_workflow_and_private_metadata_unchanged(tmp_path, monkeypatch):
    binary = tmp_path / "recognize"
    binary.touch(mode=0o700)
    ocr = LocalOCR(binary)
    payload = {"text": "演示报告", "lines": 1, "uncertain": 0, "truncated": False}

    def run(command, **options):
        assert command == [str(binary)]
        assert options["input"] == b"synthetic image"
        assert options["timeout"] == 15
        assert "DEEPSEEK_API_KEY" not in options["env"]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload).encode())

    monkeypatch.setattr("continucare_v2.ocr.subprocess.run", run)
    with TestClient(create_app(tmp_path / "demo.sqlite", ocr=ocr), base_url=ORIGIN) as client:
        def post(path, content_type="image/png"):
            return client.post(path, content=b"synthetic image", headers={
                "Origin": ORIGIN, "Content-Type": content_type,
            })

        assert post("/api/ocr").status_code == 401
        assert client.post("/api/session", json={}, headers={"Origin": ORIGIN}).status_code == 200
        before = client.get("/api/state").json()["records"]
        assert post("/api/ocr", "text/plain").status_code == 415
        assert post("/api/ocr").json() == payload
        assert client.get("/api/state").json()["records"] == before
        assert client.post("/api/role", json={"role": "nurse"}, headers={"Origin": ORIGIN}).status_code == 200
        assert post("/api/ocr").status_code == 403


def test_ocr_returns_clear_error_when_unavailable(tmp_path):
    with TestClient(create_app(tmp_path / "demo.sqlite", ocr=LocalOCR(Path("missing-ocr"))), base_url=ORIGIN) as client:
        client.post("/api/session", json={}, headers={"Origin": ORIGIN})
        assert client.get("/api/state").json()["ocr_ready"] is False
        response = client.post("/api/ocr", content=b"synthetic", headers={"Origin": ORIGIN, "Content-Type": "image/png"})
        assert response.status_code == 503
