import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from continucare_v2.browser_ocr import OCR_ASSETS
from continucare_v2.dialogue import DialogueInput
from continucare_v2.ocr import LocalOCR
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError

ORIGIN = "http://127.0.0.1:8789"


def write(client, path, body, origin=ORIGIN):
    return client.post(path, json=body, headers={"Origin": origin})


def sign_in(client, code):
    result = write(client, "/api/login", {"code": code})
    assert result.status_code == 200
    assert "HttpOnly" in result.headers["set-cookie"]
    assert "SameSite=strict" in result.headers["set-cookie"]


def plan_data():
    return {
        "label": "核验对象一",
        "kind": "bring-documents",
        "appointment": (local_day() + timedelta(days=8)).isoformat(),
        "contact": "核验渠道 · 工作日上午",
        "instruction": "根据演练的预约单携带出院小结。",
        "provenance": "演练预约单版本 A",
    }


def publish(staff, fields=None):
    result = write(staff, "/api/visits", {**(fields or plan_data()), "request_id": uuid4().hex})
    assert result.status_code == 201, result.text
    return result.json()


def operation(client, visit, action, version, detail="", revision=1, request_id=None):
    return write(client, f"/api/visits/{visit}/action", {
        "action": action, "detail": detail, "revision": str(revision), "version": str(version),
        "request_id": request_id or uuid4().hex,
    })


class Spy:
    name = "test-public-organizer"

    def __init__(self):
        self.turns = []

    def organize(self, turns: list[DialogueInput], *, followup: bool):
        self.turns.append((turns, followup))
        return {"opening": "direct", "replies": [
            {"part": turn["part"], "format": "steps", "sources": [item["id"] for item in turn["evidence"]],
             "next_topic": ""}
            for turn in turns
        ]}


def test_patient_guide_pins_source_to_the_exact_answer_and_plan_revision(tmp_path):
    from continucare_v2.harness import CareHarness

    path = tmp_path / "guide-threads.sqlite"
    store = PilotStore(path)
    _, staff_code = store.coordinator("合成协调员")
    coordinator = store.login(staff_code)
    fields = {**plan_data(), "kind": "check-appointment"}
    first = store.publish(coordinator, fields, uuid4().hex)
    second = store.publish(coordinator, {**fields, "label": "另一个合成患者"}, uuid4().hex)
    spy = Spy()
    app = create_pilot_app(path, origin=ORIGIN, dialogue=spy)
    with TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as other:
        sign_in(patient, first["access_code"])
        sign_in(other, second["access_code"])
        route = "/api/visits/" + first["id"]
        other_route = "/api/visits/" + second["id"]

        def payload(question, **options):
            return {"question": question, "revision": "1", "mode": "local", "request_id": uuid4().hex, **options}

        def clues(reply):
            return [card["reference"] for answer in reply["answers"] for card in answer["citations"]]

        kidney = "慢性肾脏病随访记录怎么填？"
        lung = "慢阻肺随访记录怎么写？"
        ambiguous = "那张该怎么记录？"
        original = payload(kidney)
        p = write(patient, route + "/guide", original)
        assert p.is_success and clues(p.json()) == ["ckd-followup"]
        assert clues(write(patient, route + "/guide", payload(lung)).json()) == ["copd-followup"]
        opaque = {"evidence_run": original["request_id"], "evidence_card": "ckd-followup"}
        fresh = payload(ambiguous, **opaque)
        pinned = write(patient, route + "/guide", fresh)
        assert pinned.is_success and clues(pinned.json()) == ["ckd-followup"]
        assert write(patient, route + "/guide", fresh).json() == pinned.json()
        assert write(patient, route + "/guide", {**fresh, "evidence_card": "copd-followup"}).status_code == 409
        assert write(patient, route + "/guide", payload(ambiguous, **{**opaque, "evidence_card": "copd-followup"})).status_code == 404
        assert write(other, other_route + "/guide", payload(ambiguous, **opaque)).status_code == 404
        assert not clues(write(patient, route + "/guide", payload(ambiguous)).json())
        assert clues(write(patient, route + "/guide", payload(lung, **opaque)).json()) == ["copd-followup"]
        mixed = write(patient, route + "/ask-plan", {
            "revision": "1", "question": ambiguous + "我有点不舒服。", **opaque,
        })
        assert mixed.is_success
        assert [card["reference"] for part in mixed.json()["replies"] for card in part.get("citations", [])] == ["ckd-followup"]

        dated = CareHarness().inquire(kidney)
        dated["answers"][0]["citations"][0]["digest"] = "0" * 64
        stale_run = uuid4().hex
        store.save_guide(store.login(first["access_code"]), first["id"], 1, stale_run, kidney, "local", dated)
        stale = write(patient, route + "/guide", payload(ambiguous, **{**opaque, "evidence_run": stale_run}))
        assert stale.is_success and not clues(stale.json()) and "过期或有更新" in stale.json()["answers"][0]["next_step"]
        store.replace(coordinator, first["id"], 1, False, {**fields, "instruction": "合成新版安排。"})
        assert write(patient, route + "/guide", payload(ambiguous, **opaque)).status_code == 409
        assert write(patient, route + "/guide", payload(ambiguous, **opaque, revision="2")).status_code == 404
    assert spy.turns == []


def test_auth_scopes_private_progress_and_provider_egress(tmp_path):
    path = tmp_path / "pilot.sqlite"
    store = PilotStore(path)
    _, first = store.coordinator("演练协调员甲")
    _, second = store.coordinator("演练协调员乙")
    spy = Spy()
    app = create_pilot_app(path, origin=ORIGIN, dialogue=spy)
    with (
        TestClient(app, base_url=ORIGIN) as staff,
        TestClient(app, base_url=ORIGIN) as patient,
        TestClient(app, base_url=ORIGIN) as outside,
    ):
        assert patient.get("/api/visits").status_code == 401
        assert write(patient, "/api/login", {"code": first}, "https://outside.example").status_code == 403
        sign_in(staff, first)
        sign_in(outside, second)
        assert write(staff, "/api/role", {"role": "patient"}).status_code == 404

        fields = {**plan_data(), "request_id": uuid4().hex}
        started = write(staff, "/api/visits", fields)
        assert started.status_code == 201
        issue = started.json()
        identifier = issue["id"]
        path_to_visit = "/api/visits/" + identifier
        assert write(staff, "/api/visits", fields).json() == {"id": identifier, "access_code": None}
        assert write(staff, "/api/visits", {**fields, "label": "其他对象"}).status_code == 409
        assert outside.get(path_to_visit).status_code == 404
        assert outside.get("/api/visits").json()["visits"] == []
        sign_in(patient, issue["access_code"])
        assert patient.get(path_to_visit).json()["instruction"] == plan_data()["instruction"]
        assert write(patient, "/api/visits", fields).status_code == 403

        background = "PRIVATE-CONTEXT-SHOULD-STAY-HERE"
        guide = {"revision": "1", "request_id": uuid4().hex, "mode": "local",
                 "question": "复诊要带哪些材料？" + background}
        local = write(patient, path_to_visit + "/guide", guide)
        assert local.status_code == 200 and spy.turns == []
        assert write(patient, path_to_visit + "/guide", guide).json() == local.json()
        cloud = {**guide, "mode": "public", "question": "", "request_id": uuid4().hex}
        assert write(patient, path_to_visit + "/guide", {**cloud, "question": background}).status_code == 400
        organized = write(patient, path_to_visit + "/guide", cloud)
        assert organized.status_code == 200, organized.text
        public_result = organized.json()
        assert set(public_result) == {"answers"}
        public_answer = public_result["answers"][0]
        assert set(public_answer) == {"question", "citations"}
        assert {"summary", "publisher", "url", "review_by"} <= set(public_answer["citations"][0])
        assert {"id", "digest", "source_id"}.isdisjoint(public_answer["citations"][0])
        assert len(spy.turns) == 1
        assert background not in json.dumps(spy.turns) and identifier not in json.dumps(spy.turns)
        assert write(patient, path_to_visit + "/guide", cloud).json() == organized.json()
        assert len(spy.turns) == 1
        assert [entry["result"] for entry in patient.get(path_to_visit).json()["guide"]] == [public_result, local.json()]
        with store.tx() as db:
            internal = json.loads(db.execute(
                "SELECT result FROM guide_runs WHERE visit_id=? AND mode='public'", (identifier,),
            ).fetchone()["result"])
        assert internal["trace"] and internal["release_digest"] and internal["dialogue"]["provider"] == spy.name
        urgent_guide = write(patient, path_to_visit + "/guide", {
            **guide, "question": "我现在胸痛，喘不上气。", "request_id": uuid4().hex,
        }).json()
        assert set(urgent_guide) == {"notice"} and set(urgent_guide["notice"]) == {"text", "url"}
        mixed = write(patient, path_to_visit + "/ask-plan", {
            "revision": "1", "question": "药单怎么整理？我漏服了，还能补服吗？",
        }).json()["replies"]
        assert [reply["question"] for reply in mixed] == ["药单怎么整理？", "我漏服了，还能补服吗？"]
        assert mixed[0]["citations"][0]["url"].startswith("https://www.fda.gov/")
        assert mixed[1]["draft"] == "我漏服了，还能补服吗？" and mixed[1]["contact"]
        assert len(spy.turns) == 1
        mixed_remote = write(patient, path_to_visit + "/ask-plan", {
            "revision": "1", "question": "视频复诊怎么准备？我今天头晕。",
        }).json()["replies"]
        assert mixed_remote[0]["citations"][0]["title"] == "视频复诊前准备"
        assert mixed_remote[1]["report"] == "我今天头晕。"
        mixed_urgent = write(patient, path_to_visit + "/ask-plan", {
            "revision": "1", "question": "药单怎么整理？我突然喘不上气",
        }).json()
        assert set(mixed_urgent) == {"notice"}
        assert len(patient.get(path_to_visit).json()["guide"]) == 2
        assert staff.get(path_to_visit).json()["guide"] == []
        assert operation(patient, identifier, "check", 0, "summary").status_code == 200
        assert "checklist" not in staff.get(path_to_visit).json()["task"]
        urgent = operation(patient, identifier, "ask", 1, "我现在胸痛，喘不上气。")
        assert urgent.json()["notice"]
        assert operation(patient, identifier, "ask", 1, "请确认旧小结是否适用。").status_code == 200
        assert operation(outside, identifier, "answer", 2, "无权回复").status_code == 404
        assert operation(patient, identifier, "finish", 2).status_code == 409
        assert operation(staff, identifier, "answer", 2, "请带已有的小结，现场核对。").status_code == 200
        assert patient.get(path_to_visit).json()["task"]["status"] == "returned"
        assert operation(patient, identifier, "finish", 3).status_code == 200
        assert operation(patient, identifier, "resume", 4).status_code == 200
        assert staff.get(path_to_visit).json()["task"]["status"] == "done"


def test_obsolete_plan_is_withdrawn_and_access_rotation_is_enforced(tmp_path):
    path = tmp_path / "pilot.sqlite"
    store = PilotStore(path)
    owner, owner_code = store.coordinator("演练协调员")
    other, other_code = store.coordinator("接手协调员")
    app = create_pilot_app(path, origin=ORIGIN)
    with (
        TestClient(app, base_url=ORIGIN) as staff,
        TestClient(app, base_url=ORIGIN) as patient,
        TestClient(app, base_url=ORIGIN) as successor,
    ):
        sign_in(staff, owner_code)
        sign_in(successor, other_code)
        created = publish(staff)
        visit, code = created["id"], created["access_code"]
        route = "/api/visits/" + visit
        sign_in(patient, code)
        assert write(staff, route + "/cancel", {"revision": "1"}).status_code == 200
        stopped = patient.get(route).json()
        assert stopped["stopped"] and "appointment" not in stopped and "instruction" not in stopped
        assert "appointment" not in patient.get("/api/visits").json()["visits"][0]
        assert operation(patient, visit, "finish", 0).status_code == 409
        update = {key: val for key, val in plan_data().items() if key != "label"}
        update.update({"instruction": "请按新预约单核对材料。", "revision": "1", "was_withdrawn": "0"})
        assert write(staff, route + "/revise", update).status_code == 409
        assert write(staff, route + "/revise", {**update, "was_withdrawn": "1"}).status_code == 200
        assert patient.get(route).json()["instruction"] == update["instruction"]
        assert operation(patient, visit, "finish", 0).status_code == 409
        assert operation(patient, visit, "finish", 0, revision=2).status_code == 200
        rotated = write(staff, route + "/reissue", {})
        assert rotated.status_code == 200
        assert patient.get(route).status_code == 401
        assert write(patient, "/api/login", {"code": code}).status_code == 401
        sign_in(patient, rotated.json()["access_code"])
        store.revoke(owner)
        assert staff.get(route).status_code == 401
        assert not patient.get(route).json()["coordinator_active"]
        assert operation(patient, visit, "resume", 1, revision=2).status_code == 200
        assert operation(patient, visit, "ask", 2, "可以联系吗？", revision=2).status_code == 409
        store.transfer(visit, other)
        assert successor.get(route).status_code == 200
        assert operation(patient, visit, "ask", 2, "可以联系吗？", revision=2).status_code == 200
        with store.tx() as db:
            patient_id = db.execute("SELECT patient_id FROM visits WHERE id = ?", (visit,)).fetchone()[0]
        store.revoke(patient_id)
        assert write(successor, route + "/reissue", {}).status_code == 409

        backup = tmp_path / "restored.sqlite"
        store.backup(backup)
        recovered = PilotStore(backup)
        with pytest.raises(WorkflowError, match="访问码无效"):
            recovered.login(other_code)
        session = recovered.login(recovered.rotate_coordinator(other))
        assert recovered.detail(session, visit)["stopped"]
        with recovered.tx() as db:
            assert db.execute("SELECT count(*) FROM actions WHERE visit_id = ?", (visit,)).fetchone()[0] > 0
        assert not successor.get(route).json()["stopped"]


def test_https_mode_uses_secure_cookie_and_disables_remote_ocr(tmp_path):
    path = tmp_path / "pilot.sqlite"
    _, code = PilotStore(path).coordinator("Test operator")
    origin = "https://test.example"
    app = create_pilot_app(path, origin=origin, ocr=LocalOCR(Path("/bin/cat")))
    with TestClient(app, base_url=origin) as client:
        result = write(client, "/api/login", {"code": code}, origin)
        assert result.status_code == 200
        assert "__Host-continucare=" in result.headers["set-cookie"]
        assert "Secure" in result.headers["set-cookie"]
        assert result.headers["strict-transport-security"]
        assert client.get("/api/visits").json()["ocr_ready"] is False
        assert client.get("/browser-ocr/worker.min.js").status_code == 404


def test_https_browser_ocr_assets_are_isolated_and_never_enable_image_upload(tmp_path):
    path = tmp_path / "pilot.sqlite"
    assets = tmp_path / "assets"
    assets.mkdir()
    for name in OCR_ASSETS:
        (assets / name).write_text("synthetic", encoding="utf-8")
    (assets / "private-fixture.txt").write_text("never serve", encoding="utf-8")
    _, code = PilotStore(path).coordinator("合成授权协调员")
    origin = "https://test.example"
    app = create_pilot_app(path, origin=origin, browser_ocr_assets=assets, ocr=LocalOCR(Path("/bin/cat")))
    with TestClient(app, base_url=origin) as staff, TestClient(app, base_url=origin) as patient:
        assert write(staff, "/api/login", {"code": code}, origin).is_success
        created = write(staff, "/api/visits", {**plan_data(), "request_id": uuid4().hex}, origin).json()
        assert write(patient, "/api/login", {"code": created["access_code"]}, origin).is_success
        assert not staff.get("/api/visits").json()["browser_ocr_ready"]
        features = patient.get("/api/visits").json()
        assert features["browser_ocr_ready"] and not features["ocr_ready"]
        page_policy = patient.get("/preparation").headers["content-security-policy"]
        assert "wasm-unsafe-eval" not in page_policy and "worker-src 'self'" in page_policy
        worker = patient.get("/browser-ocr/worker.min.js")
        assert worker.is_success
        policy = worker.headers["content-security-policy"]
        assert "script-src https://test.example/browser-ocr/ 'wasm-unsafe-eval'" in policy
        assert "connect-src https://test.example/browser-ocr/" in policy
        assert patient.get("/browser-ocr/private-fixture.txt").status_code == 404
        route = "/api/visits/" + created["id"] + "/photo/1"
        assert patient.post(route, content=b"synthetic", headers={"Origin": origin, "Content-Type": "image/png"}).status_code == 503


def test_revising_while_inference_runs_never_saves_old_output(tmp_path):
    path = tmp_path / "pilot.sqlite"
    _, code = PilotStore(path).coordinator("并发测试")
    entered, release = Event(), Event()

    class Slow(Spy):
        def organize(self, turns, *, followup):
            entered.set()
            assert release.wait(3)
            return super().organize(turns, followup=followup)

    app = create_pilot_app(path, origin=ORIGIN, dialogue=Slow())
    with (
        TestClient(app, base_url=ORIGIN) as staff,
        TestClient(app, base_url=ORIGIN) as patient,
        ThreadPoolExecutor() as pool,
    ):
        sign_in(staff, code)
        created = publish(staff)
        route = "/api/visits/" + created["id"]
        sign_in(patient, created["access_code"])
        result = pool.submit(write, patient, route + "/guide", {
            "revision": "1", "mode": "public", "question": "", "request_id": uuid4().hex,
        })
        try:
            assert entered.wait(3)
            update = {key: val for key, val in plan_data().items() if key != "label"}
            assert write(staff, route + "/revise", {**update, "revision": "1", "was_withdrawn": "0"}).status_code == 200
        finally:
            release.set()
        assert result.result().status_code == 409
        assert patient.get(route).json()["guide"] == []
