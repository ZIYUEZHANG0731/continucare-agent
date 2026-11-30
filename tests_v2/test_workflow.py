import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from continucare_v2.agent import advise
from continucare_v2.server import COOKIE, create_app
from continucare_v2.store import Store, WorkflowError

ORIGIN = "http://127.0.0.1:8787"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "demo.sqlite"), base_url=ORIGIN) as browser:
        yield browser


def post(client, path, payload=None):
    return client.post(path, json=payload if payload is not None else {}, headers={"Origin": ORIGIN})


def start(client):
    response = post(client, "/api/session")
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=strict" in response.headers["set-cookie"]
    return response


def switch(client, role):
    assert post(client, "/api/role", {"role": role}).status_code == 200


def create_draft(client, text="昨晚没有头晕。复诊要带什么？", request_id=None):
    response = post(client, "/api/drafts", {"message": text, "request_id": request_id or uuid4().hex})
    assert response.status_code == 200, response.text
    return response.json()["id"]


def get_record(client, record):
    response = client.get("/api/state")
    assert response.status_code == 200
    return next((row for row in response.json()["records"] if row["id"] == record), None)


def test_three_role_reconciliation_and_private_handoff(client):
    start(client)
    record = create_draft(client)
    route = "/api/records/" + record
    assert get_record(client, record)["status"] == "draft"
    switch(client, "nurse")
    assert get_record(client, record) is None
    assert post(client, route + "/reply", {"body": "过早回复", "role": "nurse"}).status_code == 404
    switch(client, "patient")
    correction = {"observations": "更正：昨晚确有头晕。", "questions": "复诊要带什么？"}
    assert post(client, route + "/confirm", correction).status_code == 200
    assert post(client, route + "/confirm", correction).status_code == 200
    assert post(client, route + "/confirm", {**correction, "observations": "其他"}).status_code == 409
    assert post(client, route + "/reply", {"body": "不是医护回复", "role": "nurse"}).status_code == 403
    switch(client, "doctor")
    assert get_record(client, record) is None
    assert post(client, route + "/reply", {"body": "过早回复", "role": "doctor"}).status_code == 404
    switch(client, "nurse")
    pending = get_record(client, record)
    assert pending["original"].startswith("昨晚没有头晕")
    assert pending["confirmed"] == correction
    assert post(client, route + "/handoff", {"note": "内部：请核对更正"}).status_code == 200
    assert post(client, route + "/handoff", {"note": "内部：请核对更正"}).status_code == 200
    assert post(client, route + "/reply", {"body": "重复处理", "role": "nurse"}).status_code == 409
    switch(client, "patient")
    handed = get_record(client, record)
    assert handed["status"] == "escalated" and handed["handoff"] is None and handed["reply"] is None
    switch(client, "doctor")
    assert get_record(client, record)["handoff"] == "内部：请核对更正"
    assert post(client, route + "/reply", {"body": "旧护士表单", "role": "nurse"}).status_code == 403
    assert get_record(client, record)["reply"] is None
    assert post(client, route + "/reply", {"body": "已经看到你更正后的记录。", "role": "doctor"}).status_code == 200
    switch(client, "patient")
    answered = get_record(client, record)
    assert answered["reply"]["name"] == "陈越"
    assert [event["action"] for event in answered["events"]] == [
        "drafted", "confirmed", "handed_off", "replied",
    ]
    assert answered["handoff"] is None


def test_session_and_security_boundary(client):
    assert client.get("/api/state").status_code == 401
    assert client.get("/", headers={"Host": "example.test"}).status_code == 400
    assert client.post("/api/session", json={}).status_code == 403
    assert client.post(
        "/api/session", json={}, headers={"Origin": "http://other.test"}
    ).status_code == 403
    start(client)
    response = client.get("/api/state")
    assert response.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "Access-Control-Allow-Origin" not in response.headers
    assert post(client, "/api/role", {"role": "admin"}).status_code == 400
    client.cookies.set(COOKIE, "a" * 43, domain="127.0.0.1", path="/")
    assert client.get("/api/state").status_code == 401


def test_cross_workspace_access_is_denied(client):
    start(client)
    record = create_draft(client)
    route = "/api/records/" + record
    assert post(client, route + "/confirm", {"observations": "已确认", "questions": ""}).status_code == 200
    with TestClient(client.app, base_url=ORIGIN) as other:
        start(other)
        assert get_record(other, record) is None
        assert post(other, route + "/confirm", {"observations": "外部", "questions": ""}).status_code == 404
        switch(other, "nurse")
        assert post(other, route + "/reply", {"body": "外部", "role": "nurse"}).status_code == 404


def test_validation_errors_do_not_echo_input(client):
    start(client)
    assert client.post(
        "/api/drafts", content=b"message", headers={"Origin": ORIGIN}
    ).status_code == 415
    assert client.post(
        "/api/drafts", content=b"{", headers={"Origin": ORIGIN, "Content-Type": "application/json"}
    ).status_code == 400
    invalid = post(client, "/api/drafts", {"message": {"name": "合成敏感值"}, "request_id": uuid4().hex})
    assert invalid.status_code == 400 and "合成敏感值" not in invalid.text
    assert post(client, "/api/drafts", {"message": "字" * 9000, "request_id": uuid4().hex}).status_code == 413
    surrogates = client.post("/api/drafts", content=b'{"message":"\\ud800","request_id":"ignored"}',
                            headers={"Origin": ORIGIN, "Content-Type": "application/json"})
    assert surrogates.status_code == 400
    assert post(client, "/api/records/nonuuid/reply", {"body": "无效标识"}).status_code == 400


def test_draft_retry_uses_first_original_and_response(client):
    start(client)
    request_id = uuid4().hex
    first = create_draft(client, "睡得不错。", request_id)
    assert create_draft(client, "睡得不错。", request_id) == first
    assert post(client, "/api/drafts", {"message": "睡得不好。", "request_id": request_id}).status_code == 409


def test_optional_model_unavailable_still_persists_draft(tmp_path, monkeypatch):
    def unavailable(_parts):
        raise TimeoutError

    monkeypatch.setattr("continucare_v2.server.local_qwen", unavailable)
    with TestClient(create_app(tmp_path / "enabled.sqlite", enable_qwen=True), base_url=ORIGIN) as browser:
        start(browser)
        record = create_draft(browser, "在门口坐了一会儿。")
        proposal = get_record(browser, record)["proposal"]
        assert proposal["fallback"] and proposal["engine"] == "rules-v1"


def test_concurrent_confirmation_and_competing_nurse_transitions(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    session = store.start()
    original = "今天走了几步。"
    request_id = uuid4().hex
    with ThreadPoolExecutor(max_workers=4) as worker:
        drafts = list(worker.map(lambda _: store.draft(session, request_id, original, advise(original)), range(4)))
        assert len(set(drafts)) == 1
        record = drafts[0]
        confirmed = list(worker.map(lambda _: store.transition(session, record, "confirmed", original), range(4)))
        assert confirmed == [None] * 4
        store.switch(session, "nurse")

        def attempt(action):
            try:
                store.transition(session, record, action, "处理内容", reply_as="nurse")
            except WorkflowError as exc:
                return exc.status
            return 200

        assert sorted(worker.map(attempt, ("replied", "handed_off"))) == [200, 409]
    with closing(store.connect()) as db:
        actions = [row[0] for row in db.execute("SELECT action FROM events WHERE record_id = ? ORDER BY sequence", (record,))]
        assert actions[:2] == ["drafted", "confirmed"] and len(actions) == 3
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("UPDATE drafts SET original = '改变' WHERE id = ?", (record,))
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("DELETE FROM events WHERE record_id = ?", (record,))


def test_event_failure_rolls_back_confirmation(tmp_path, monkeypatch):
    store = Store(tmp_path / "rollback.sqlite")
    session = store.start()
    record = store.draft(session, uuid4().hex, "草稿", advise("草稿"))

    def broken(*_):
        raise sqlite3.OperationalError("injected failure")

    monkeypatch.setattr(store, "_event", broken)
    with pytest.raises(sqlite3.OperationalError):
        store.transition(session, record, "confirmed", "草稿")
    assert next(item for item in store.state(session)["records"] if item["id"] == record)["status"] == "draft"


def test_verbatim_source_and_emergency_reminder_after_patient_edit(client):
    start(client)
    message = "  今天在花园坐了一会儿。 \n"
    record = create_draft(client, text=message)
    assert get_record(client, record)["original"] == message
    assert get_record(client, record)["notice"] is None
    payload = {"observations": "更正：我现在喘不上气。", "questions": ""}
    assert post(client, "/api/records/" + record + "/confirm", payload).status_code == 200
    assert "120" in get_record(client, record)["notice"]["text"]
    switch(client, "nurse")
    assert "120" in get_record(client, record)["notice"]["text"]


def test_nurse_direct_reply_and_replay(client):
    start(client)
    record = create_draft(client)
    endpoint = "/api/records/" + record
    payload = {"observations": "记录", "questions": ""}
    assert post(client, endpoint + "/confirm", payload).status_code == 200
    switch(client, "nurse")
    reply = {"body": "护士已看到记录。", "role": "nurse"}
    assert post(client, endpoint + "/reply", reply).status_code == 200
    assert post(client, endpoint + "/reply", reply).status_code == 200
    assert post(client, endpoint + "/handoff", {"note": "已回复，不能交接"}).status_code == 409
    switch(client, "patient")
    answered = get_record(client, record)
    assert answered["reply"]["role"] == "nurse"
    assert [item["action"] for item in answered["events"]] == ["drafted", "confirmed", "replied"]


def test_cli_keeps_loopback_boundary(monkeypatch, tmp_path):
    from continucare_v2 import __main__ as cli

    path = tmp_path / "demo.sqlite"
    calls = []
    monkeypatch.setattr(sys, "argv", ["continucare_v2", "--db", str(path), "--local-qwen"])
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **options: calls.append((app, options)))
    cli.main()
    assert path.is_file()
    assert calls[0][1] == {
        "host": "127.0.0.1", "port": 8787, "access_log": False, "proxy_headers": False,
        "ws": "none", "limit_concurrency": 32, "server_header": False,
    }


def test_preparation_stays_private_until_help_and_only_patient_closes(client):
    start(client)
    path = "/api/care/bring-documents"

    def action(name, version, detail="", request_id=None):
        return post(client, path, {
            "version": str(version), "action": name, "detail": detail,
            "request_id": request_id or uuid4().hex,
        })

    def care():
        return client.get("/api/state").json()["care"]

    first_id = uuid4().hex
    assert action("check", 0, "summary", first_id).status_code == 200
    assert action("check", 0, "summary", first_id).status_code == 200
    assert action("uncheck", 0, "summary", first_id).status_code == 409
    assert action("check", 0, "medicines").status_code == 409
    due = care()["review_options"][0]
    assert action("later", 1, "2000-01-01").status_code == 400
    assert action("later", 1, due).status_code == 200
    assert care()["steps"][0]["review_on"] == due
    switch(client, "nurse")
    assert care()["steps"] == []
    assert action("answer", 2, "超前回复").status_code == 404
    switch(client, "patient")
    assert action("resume", 2).status_code == 200

    assert action("ask", 3, "我现在胸痛，喘不过气。").json().get("notice")
    assert care()["steps"][0]["version"] == 3
    assert action("ask", 3, "出院小结在哪里补领？").status_code == 200
    switch(client, "doctor")
    assert care()["steps"] == []
    assert action("answer", 4, "越权回复").status_code == 403
    switch(client, "nurse")
    item = care()["steps"][0]
    assert item["status"] == "waiting" and len(item["events"]) == 1
    assert item["events"][0]["detail"] == "出院小结在哪里补领？"
    assert "checklist" not in item and "review_on" not in item
    assert action("finish", 4).status_code == 403
    assert action("answer", 4, "请从演示资料夹取出出院小结。").status_code == 200
    assert care()["steps"][0]["status"] == "returned"
    switch(client, "patient")
    item = care()["steps"][0]
    assert item["status"] == "returned"
    assert item["checklist"][0]["checked"] is True
    assert action("finish", 5).status_code == 200
    assert care()["steps"][0]["status"] == "done"


def test_competing_care_updates_and_session_isolation(tmp_path):
    store = Store(tmp_path / "care.sqlite")
    patient = store.start()
    isolated = store.start()
    step_id = "prepare-questions"
    store.advance_care(patient, step_id, 0, uuid4().hex, "ask", "请问可以带上原先想问的事吗？")
    store.switch(isolated, "doctor")
    assert store.state(isolated)["care"]["steps"] == []
    with pytest.raises(WorkflowError, match="找不到"):
        store.advance_care(isolated, step_id, 1, uuid4().hex, "answer", "其他工作区")
    store.switch(patient, "doctor")

    def answer(message):
        try:
            store.advance_care(patient, step_id, 1, uuid4().hex, "answer", message)
        except WorkflowError as error:
            return error.status
        return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(answer, ["回复一", "回复二"])) == [200, 409]
    with closing(store.connect()) as db, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("UPDATE care_step_events SET detail = 'changed'")
