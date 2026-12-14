import json
import sys
from datetime import timedelta
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, send

from continucare_v2.__main__ import main
from continucare_v2.dialogue import (
    DEEPSEEK_HOST,
    CompatibleDialogue,
    DeepSeekDialogue,
    deepseek_key,
)
from continucare_v2.harness import CareHarness, EvidenceContext
from continucare_v2.knowledge import RELEASE
from continucare_v2.pilot_store import PilotStore, local_day


class Composer:
    name = "deepseek-fixture"

    def __init__(self):
        self.calls = []

    def organize(self, turns, *, followup):
        self.calls.append((turns, followup))
        return {
            "opening": "continue" if followup else "plan",
            "replies": [
                {"part": turn["part"], "format": "steps",
                 "sources": [item["id"] for item in turn["evidence"]], "next_topic": ""}
                for turn in turns
            ],
        }


def test_only_supported_public_input_reaches_dialogue():
    provider = Composer()
    harness = CareHarness(dialogue=provider)
    result = harness.inquire("合成专用标记 ZYAA。药单怎么整理？药漏服了还能补服吗？")
    assert result["dialogue"]["status"] == "used"
    assert len(provider.calls) == 1
    assert len(provider.calls[0][0]) == 1
    assert "ZYAA" not in str(provider.calls)
    assert "漏服" not in str(provider.calls)
    assert [row["decision"] for row in result["answers"]] == ["grounded", "care"]

    card = RELEASE.get("medication-list")
    assert card
    followup = harness.inquire("那张要怎么准备？", EvidenceContext(card.id, card.digest))
    assert followup["dialogue"]["status"] == "used"
    assert provider.calls[-1][1] is True
    assert harness.inquire("我呼吸困难。复诊要带什么？").get("dialogue") is None
    assert harness.draft("复诊要带什么？")["evidence"].get("dialogue") is None
    assert len(provider.calls) == 2


@pytest.mark.parametrize("invalid", [
    {"opening": "arbitrary", "replies": []},
    {"opening": "plan", "replies": [{"part": 0, "format": "steps", "sources": ["unsafe"], "next_topic": ""}]},
    {"opening": "plan", "replies": [{"part": 0, "format": "steps", "sources": ["medication-list"], "next_topic": "unsafe"}]},
])
def test_invalid_dialogue_falls_back_without_mutating_local_evidence(invalid):
    provider = Composer()
    provider.organize = lambda *_args, **_kwargs: invalid
    result = CareHarness(dialogue=provider).inquire("药单怎么整理？")
    assert result["dialogue"]["status"] == "fallback"
    assert result["answers"][0]["citations"][0]["id"] == "medication-list"


def test_private_file_loader_does_not_execute_shell(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    config = tmp_path / ".env.deepseek.local"
    config.write_text("UNRELATED=ignored\nDEEPSEEK_API_KEY='synthetic-only-api-key'\n")
    assert deepseek_key(config) == "synthetic-only-api-key"
    config.write_text("DEEPSEEK_API_KEY=$(external command)\n")
    with pytest.raises(ValueError, match="DeepSeek"):
        deepseek_key(config)


def test_deepseek_http_contract(monkeypatch):
    class Response:
        status = 200

        def read(self, _limit):
            result = {"opening": "plan", "replies": []}
            choice = {"message": {"content": json.dumps(result)}, "finish_reason": "stop"}
            return json.dumps({"choices": [choice]}).encode()

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == (DEEPSEEK_HOST, None, 12)

        def request(self, method, path, payload, headers):
            assert method == "POST" and path == "/chat/completions"
            assert headers["Authorization"] == "Bearer synthetic-only-key"
            body = json.loads(payload)
            assert body["model"] == "deepseek-flash"
            assert body["thinking"] == {"type": "disabled"}
            assert body["response_format"] == {"type": "json_object"}
            assert body["max_tokens"] == 600 and body["stream"] is False
            assert "synthetic-only-key" not in payload

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr("continucare_v2.chat.http.client.HTTPSConnection", Connection)
    assert DeepSeekDialogue("synthetic-only-key").organize([], followup=False)["opening"] == "plan"


@pytest.mark.parametrize("choice_fields", [{}, {"finish_reason": "length"}])
def test_public_dialogue_requires_a_finished_completion(choice_fields):
    def endpoint(method, path, payload, headers):
        selected = json.loads(payload["messages"][1]["content"])
        reply = Composer().organize(selected["turns"], followup=selected["followup"])
        return 200, {"choices": [{**choice_fields, "message": {"content": json.dumps(reply)}}]}

    with stub_api(endpoint) as address:
        harness = CareHarness(dialogue=CompatibleDialogue(address, "synthetic-model"))
        result = harness.inquire("药单怎么整理？")
        assert result["dialogue"]["status"] == "fallback"
        assert result["answers"][0]["citations"][0]["id"] == "medication-list"


def test_compatible_provider_at_normal_pilot_entrypoint_uses_only_approved_public_material(tmp_path, monkeypatch):
    requests = []
    reachable = True
    supplied = "synthetic-model-key"

    def endpoint(method, path, payload, headers):
        requests.append((method, path, payload, headers["Authorization"]))
        if not reachable:
            return 503, {}
        selected = json.loads(payload["messages"][1]["content"])
        result = Composer().organize(selected["turns"], followup=selected["followup"])
        return 200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}

    db = tmp_path / "dialogue-pilot.sqlite"
    store = PilotStore(db)
    _, provider = store.coordinator("合成签发人员")
    plan = store.publish(
        store.login(provider),
        {"kind": "check-appointment", "instruction": "合成病例保密标记 XK-NOT-SENT。",
         "label": "合成患者姓名 PRIVATE-NAME", "provenance": "合成授权",
         "appointment": (local_day() + timedelta(days=3)).isoformat(), "contact": "010-55550123"},
        uuid4().hex,
    )
    monkeypatch.setenv("CONTINUCARE_MODEL_API_KEY", supplied)
    apps = []
    monkeypatch.setattr("continucare_v2.__main__.uvicorn.run", lambda app, **_args: apps.append(app))
    with stub_api(endpoint) as address:
        monkeypatch.setattr(sys, "argv", [
            "continucare_v2", "--pilot", "--port", "8799", "--db", str(db), "--dialogue-model", "compatible",
            "--model-base-url", address + "/v1", "--model", "user-choice/medical-model",
        ])
        main()
        with TestClient(apps[0], base_url=ORIGIN) as patient:
            assert send(patient, "/api/invite", {"code": plan["access_code"]}).is_success
            assert patient.get("/api/visits").json()["public_model"]
            route = "/api/visits/" + plan["id"] + "/guide"
            fields = {"mode": "public", "revision": "1", "question": "", "request_id": uuid4().hex}
            first = send(patient, route, fields)
            assert first.is_success and first.json()["answers"][0]["citations"]
            assert "medical-model" not in first.text and supplied not in first.text
            method, path, payload, header = requests[-1]
            assert (method, path, header) == ("POST", "/v1/chat/completions", "Bearer " + supplied)
            assert payload["model"] == "user-choice/medical-model" and "thinking" not in payload
            allowed = json.loads(payload["messages"][1]["content"])
            assert set(allowed) == {"followup", "turns"}
            assert "XK-NOT-SENT" not in str(payload) and "PRIVATE-NAME" not in str(payload)
            assert plan["id"] not in str(payload) and supplied not in str(payload)
            reachable = False
            local = send(patient, route, {**fields, "request_id": uuid4().hex})
            assert local.is_success and local.json()["answers"][0]["citations"] == first.json()["answers"][0]["citations"]
            assert len(requests) == 2


@pytest.mark.parametrize("address", [
    "http://model.invalid/v1", "https://shared@model.invalid/v1", "https://model.invalid/v1?key=synthetic",
    "https://model.invalid:0/v1", "https://model.invalid/v1#data", " https://model.invalid/v1",
])
def test_compatible_provider_rejects_insecure_or_ambiguous_configuration(address):
    with pytest.raises(ValueError):
        CompatibleDialogue(address, "synthetic-model")
