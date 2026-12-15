"""Confirm a signed follow-up task through the pilot, local Java service and an isolated PostgreSQL."""

import os
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPResponse
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — configured browser engine
from test_browser import live_url
from test_patient_plan_history import plan

from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_reply_tasks import ReplyTaskCompletions
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.pilot_summary import HandoffSummaries
from continucare_v2.store import WorkflowError


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    root = os.getenv("CONTINUCARE_TEST_RECEIPT_RUNTIME")
    if not root:
        pytest.skip("Set CONTINUCARE_TEST_RECEIPT_RUNTIME for a temporary Java/PostgreSQL service")
    tools = Path(root) / "pg" / "bin"
    directory = tmp_path_factory.mktemp("reply_task")
    driver = Path(root) / "postgresql-42.7.15.jar"
    subprocess.run(["javac", "--release", "11", "-d", directory, "hospital-java/ReplyTaskServer.java"], check=True)
    data = f"--pgdata={directory / 'pg'}"
    subprocess.run([tools / "initdb", data, "--username=tasks", "--auth=trust", "--encoding=UTF8", "--no-locale"],
                   check=True, stdout=subprocess.DEVNULL)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = str(listener.getsockname()[1])
    ctl = [tools / "pg_ctl", data, "--wait"]

    def start():
        subprocess.run([*ctl, f"--log={directory / 'postgres.log'}", f'--options=-h 127.0.0.1 -p {port} -k ""', "start"],
                       check=True)

    @contextmanager
    def outage():
        subprocess.run([*ctl, "stop"], check=True)
        try:
            yield
        finally:
            start()

    start()
    try:
        command = ["java", "-cp", os.pathsep.join(map(str, (directory, driver))), "ReplyTaskServer", "0", port,
                   "postgres", "tasks"]
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as server:
            try:
                assert server.stdout is not None
                url = server.stdout.readline().strip()
                assert url.startswith("http://127.0.0.1:")
                yield url, outage
            finally:
                server.terminate()
                server.wait(timeout=5)
    finally:
        subprocess.run([*ctl, "stop"], check=True)


def assignment(store: PilotStore, token: str, visit: str) -> str:
    result = store.detail(token, visit)["reply_draft_scope"]
    assert isinstance(result, str)
    return result


def signed_case(store):
    _, doctor_code = store.issue_staff("合成签发医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    visit = store.publish(doctor, plan(4, label="合成回执随访"), uuid4().hex, nurse=nurse_id)["id"]
    assert visit
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    assert invite
    patient = store.login(invite, role="patient")
    checkin = store.record_checkin(patient, visit, 1, "unsure", "合成患者近况", uuid4().hex)
    store.refer_checkin(nurse, visit, checkin, assignment=assignment(store, nurse, visit))
    store.reply_checkin(doctor, visit, checkin, "请核对合成复诊安排。", request_id=uuid4().hex,
                        expected_plan=(1, False, assignment(store, doctor, visit)),
                        task_due=local_day().isoformat())
    return visit, checkin, patient, doctor, nurse, invite, doctor_code


def assert_not_written_locally(store):
    with store.tx() as db:
        assert not db.execute("SELECT 1 FROM followup_checkin_reply_tasks WHERE completed_at IS NOT NULL").fetchone()
        assert not db.execute("SELECT 1 FROM access_events WHERE action='patient_completed_reply_task'").fetchone()


def test_only_pinned_local_service_can_be_used(tmp_path, monkeypatch):
    for url in ("http://localhost:1234/reply-task-completions", "http://127.0.0.1:1234/other"):
        with pytest.raises(ValueError):
            PilotStore(tmp_path / "invalid.sqlite", reply_task_url=url)
    monkeypatch.setattr(ReplyTaskCompletions, "_post", lambda *_: "not-a-ledger")
    with pytest.raises(ValueError):
        PilotStore(tmp_path / "invalid.sqlite", reply_task_url="http://127.0.0.1:1234/reply-task-completions")
    local = PilotStore(tmp_path / "invalid.sqlite")
    assert local.reply_tasks is None
    visit, checkin, patient, *_ = signed_case(local)
    assert local.checkin_reply_task(patient, visit, checkin, None, complete=True)["state"] == "completed"


def test_unavailable_is_distinct_from_pending_for_existing_pairs(tmp_path, monkeypatch):
    url = "http://127.0.0.1:1234/reply-task-completions"
    monkeypatch.setattr(ReplyTaskCompletions, "_post", lambda *_: "f" * 32)
    store = PilotStore(tmp_path / "tasks.sqlite", reply_task_url=url)
    visit, checkin, patient, doctor, nurse, *_ = signed_case(store)
    for app in (store, PilotStore(store.path)):
        with pytest.raises(WorkflowError) as problem:
            app.checkin_reply_task(patient, visit, checkin, None, complete=True)
        assert problem.value.status == 503
        for role in (nurse, doctor, patient):
            record = app.checkins(role, visit)["entries"][0]
            assert record["reply"] == "请核对合成复诊安排。"
            assert record["reply_task"]["state"] == "unavailable"
        with pytest.raises(WorkflowError) as problem:
            HandoffSummaries(app).preview(doctor, visit, "", "")
        assert problem.value.status == 503
        assert_not_written_locally(app)


def test_postgres_concurrent_http_completion_and_signed_snapshots(tmp_path, service):
    url, _ = service
    store = PilotStore(tmp_path / "tasks.sqlite", reply_task_url=url)
    visit, checkin, patient, doctor, nurse, invite, doctor_code = signed_case(store)
    route = f"/api/visits/{visit}/checkins/reply-task"
    fields = {"checkin": checkin}
    day = local_day().isoformat()
    summaries = HandoffSummaries(store)
    before = summaries.preview(doctor, visit, day, day)
    original = summaries.sign(doctor, visit, day, day, uuid4().hex, before["basis"], 1, "")
    cursor = FollowupCadence(store).status(doctor, visit)["checkin_version"]
    with live_url(store.path, "--pilot", "--pilot-reply-task-url", url) as origin, httpx.Client(
        base_url=origin, headers={"Origin": origin}, trust_env=False,
    ) as client:
        client.post("/api/login", json={"code": doctor_code}).raise_for_status()
        assert client.post(route, json=fields).status_code == 403
        client.post("/api/invite", json={"code": invite}).raise_for_status()
        assert client.get(route, params=fields).raise_for_status().json()["state"] == "pending"
        assert client.post(route, json={"checkin": uuid4().hex}).status_code == 404
        gate = Barrier(6, timeout=5)

        def complete(_):
            gate.wait()
            return client.post(route, json=fields).raise_for_status().json()

        with ThreadPoolExecutor(max_workers=6) as workers:
            receipts = list(workers.map(complete, range(6)))
        expected = receipts[0]
        assert expected["state"] == "completed" and expected["completed_at"]
        assert all(receipt == expected for receipt in receipts)
        assert client.get(route, params=fields).json() == expected
    assert FollowupCadence(store).status(doctor, visit)["checkin_version"] == cursor + 1
    assert store.checkins(nurse, visit)["entries"][0]["reply_task"] == expected
    assert store.archived_checkin_reply(doctor, visit, checkin, None)["reply_task"] == expected
    assert store.patient_signed_checkin_reply(patient, visit, checkin, None)["reply_task"] == expected
    assert "待患者核对" in (summaries.signed_page(doctor, visit, original["id"]) or "")
    with pytest.raises(WorkflowError) as conflict:
        summaries.sign(doctor, visit, day, day, uuid4().hex, before["basis"], 1, "")
    assert conflict.value.status == 409
    after = summaries.preview(doctor, visit, day, day)
    assert after["snapshot"]["preparation"] == [{"checkin": checkin, "amendment": "", **expected}]
    _, terminal_code = store.issue_staff("合成终端", "terminal")
    terminal = store.login(terminal_code)
    incoming, next_code = store.issue_staff("合成接班医生", "doctor")
    basis = store.terminal_status(terminal)["visits"][0]["doctor_basis"]
    store.terminal_reassign(terminal, visit, "doctor", incoming, basis, uuid4().hex)
    with pytest.raises(WorkflowError) as former:
        store.archived_checkin_reply(doctor, visit, checkin, None)
    assert former.value.status == 404
    original_reply = store.archived_checkin_reply(store.login(next_code), visit, checkin, None)
    assert original_reply["author"] == "合成签发医生" and original_reply["reply_task"] == expected
    assert_not_written_locally(store)


def test_postgres_lost_response_retry_and_no_silent_fallback(tmp_path, service, monkeypatch):
    url, outage = service
    local = PilotStore(tmp_path / "tasks.sqlite")
    visit, checkin, patient, doctor, *_ = signed_case(local)
    args = (patient, visit, checkin, None)
    store = PilotStore(local.path, reply_task_url=url)
    read = HTTPResponse.read
    committed = []

    def lose_ack(response, *args):
        payload = read(response, *args)
        if payload.startswith(b"1\n"):
            committed.append(payload.decode("ascii"))
            raise TimeoutError("合成回执超时")
        return payload

    with monkeypatch.context() as patch, pytest.raises(WorkflowError) as lost:
        patch.setattr(HTTPResponse, "read", lose_ack)
        store.checkin_reply_task(*args, complete=True)
    assert lost.value.status == 503 and committed
    with outage():
        assert store.archived_checkin_reply(doctor, visit, checkin, None)["reply_task"]["state"] == "unavailable"
        with pytest.raises(WorkflowError) as error:
            store.checkin_reply_task(*args, complete=True)
        assert error.value.status == 503
    receipt = store.checkin_reply_task(*args, complete=True)
    assert receipt["completed_at"].replace("+00:00", "Z") == committed[0].split(" ")[1]
    assert len(store.reply_task_receipts(patient, visit, "patient") or {}) == 1
    for unconfigured in (local, PilotStore(local.path)):
        with pytest.raises(WorkflowError) as error:
            unconfigured.checkin_reply_task(*args, complete=True)
        assert error.value.status == 503
    assert_not_written_locally(store)


def test_postgres_version_and_access_rechecked_across_service_calls(tmp_path, service, monkeypatch):
    url, _ = service
    store = PilotStore(tmp_path / "tasks.sqlite", reply_task_url=url)
    visit, checkin, patient, doctor, nurse, *_ = signed_case(store)
    other_patient = signed_case(store)[2]
    with pytest.raises(WorkflowError) as other:
        store.checkin_reply_task(other_patient, visit, checkin, None, complete=True)
    assert other.value.status == 404
    assert store.reply_tasks is not None
    send = store.reply_tasks._post
    amendment = uuid4().hex

    def amend_before_write(*fields):
        payload = send(*fields)
        store.amend_checkin(patient, visit, checkin, "", "same", "合成近况更正", amendment)
        return payload

    monkeypatch.setattr(store.reply_tasks, "_post", amend_before_write)
    with pytest.raises(WorkflowError) as conflict:
        store.checkin_reply_task(patient, visit, checkin, None, complete=True)
    assert conflict.value.status == 409
    assert store.checkin_reply_task(patient, visit, checkin, None)["state"] == "superseded"
    monkeypatch.setattr(store.reply_tasks, "_post", send)
    assert store.reply_task_receipts(patient, visit, "patient") == {}
    store.act_on_amendment(nurse, visit, checkin, amendment, "refer", "",
                           assignment=assignment(store, nurse, visit))
    store.act_on_amendment(doctor, visit, checkin, amendment, "reply", "合成更正回复。", request_id=uuid4().hex,
                           expected_plan=(1, False, assignment(store, doctor, visit)),
                           task_due=local_day().isoformat())

    def revoke_after_commit(*fields):
        payload = send(*fields)
        if len(fields) == 4:
            store.revoke(store.session_account(patient))
        return payload

    monkeypatch.setattr(store.reply_tasks, "_post", revoke_after_commit)
    with pytest.raises(WorkflowError) as denied:
        store.checkin_reply_task(patient, visit, checkin, amendment, complete=True)
    assert denied.value.status == 401
    entry = store.checkins(nurse, visit)["entries"][0]
    assert entry["reply_task"]["state"] == "superseded"
    assert entry["amendments"][0]["reply_task"]["state"] == "completed"
    assert_not_written_locally(store)


def test_postgres_outage_keeps_signed_text_and_allows_explicit_retry(tmp_path, service, browser):
    url, outage = service
    store = PilotStore(tmp_path / "tasks.sqlite", reply_task_url=url)
    _, checkin, _, _, _, invite, doctor_code = signed_case(store)
    with live_url(store.path, "--pilot", "--pilot-reply-task-url", url) as origin, browser.new_context(
        viewport={"width": 390, "height": 820}, has_touch=True,
    ) as phone, browser.new_context() as clinic:
        patient, doctor = phone.new_page(), clinic.new_page()
        with outage():
            patient.goto(origin + "/preparation#invite=" + invite)
            patient.get_by_role("button", name="查看近况回复", exact=True).click()
            task = patient.get_by_role("region", name="医生签发的复诊准备", exact=True)
            expect(task).to_contain_text("暂时无法核对准备结果")
            expect(patient.get_by_text("请核对合成复诊安排。", exact=True).first).to_be_visible()
            expect(task.get_by_role("button", name="我已核对本次安排")).to_have_count(0)
            task.get_by_role("button", name="核对准备结果").click()
            expect(task).to_contain_text("暂时无法核对，请稍后重试")
            doctor.goto(origin + "/preparation")
            doctor.get_by_label("访问码", exact=True).fill(doctor_code)
            doctor.get_by_role("button", name="进入工作区", exact=True).click()
            doctor.get_by_role("button", name="合成回执随访").click()
            record = doctor.locator("#checkin-" + checkin)
            expect(record).to_contain_text("暂时无法核对准备结果")
        task.get_by_role("button", name="核对准备结果").click()
        task.get_by_role("button", name="我已核对本次安排").click()
        expect(task).to_contain_text("你已确认核对")
        doctor.bring_to_front()
        doctor.get_by_role("button", name="更新计划", exact=True).click()
        expect(record).to_contain_text("患者已确认核对")
    assert_not_written_locally(store)


def test_postgres_paired_sources_and_legacy_receipt_stay_separate(tmp_path, service):
    import sqlite3
    from contextlib import closing

    url, _ = service
    local = PilotStore(tmp_path / "local.sqlite")
    visit, checkin, patient, *_ = signed_case(local)
    args = (patient, visit, checkin, None)
    legacy = local.checkin_reply_task(*args, complete=True)
    other_visit, other_checkin, other, *_ = signed_case(local)
    pending = (other, other_visit, other_checkin, None)
    copy = tmp_path / "copy.sqlite"
    with local.tx() as db, closing(sqlite3.connect(copy)) as clone:
        db.backup(clone)
    first = PilotStore(local.path, reply_task_url=url)
    second = PilotStore(copy, reply_task_url=url)
    assert first.checkin_reply_task(*args, complete=True) == legacy
    assert first.checkin_reply_task(*pending, complete=True)["state"] == "completed"
    assert second.checkin_reply_task(*pending)["state"] == "pending"
    with second.tx(write=True) as db, pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE followup_checkin_reply_tasks SET completed_at='invalid' WHERE visit_id=?", (other_visit,))
    assert second.reply_tasks is not None
    with httpx.Client(trust_env=False) as client:
        wire = {"Content-Type": "application/octet-stream"}
        assert client.post(url, content="identity").status_code == 415
        assert client.post(url, headers=wire, content="invalid\n" + "a" * 64).status_code == 400
        assert client.post(url, headers=wire, content="a" * 257).status_code == 400
    second.reply_tasks.ledger = uuid4().hex
    with pytest.raises(WorkflowError) as problem:
        second.checkin_reply_task(*pending, complete=True)
    assert problem.value.status == 503
    assert second.checkin_reply_task(*args) == legacy


@pytest.mark.parametrize("action", ["replace", "withdraw", "expire"])
def test_postgres_new_plan_and_deadline_close_old_task(tmp_path, service, monkeypatch, action):
    from datetime import timedelta

    url, _ = service
    store = PilotStore(tmp_path / "tasks.sqlite", reply_task_url=url)
    visit, checkin, patient, doctor, *_ = signed_case(store)
    if action == "replace":
        store.replace(doctor, visit, 1, False, plan(5))
    elif action == "withdraw":
        store.withdraw(doctor, visit, 1)
    else:
        tomorrow = local_day() + timedelta(days=1)
        monkeypatch.setattr("continucare_v2.pilot_store.local_day", lambda: tomorrow)
    with pytest.raises(WorkflowError) as error:
        store.checkin_reply_task(patient, visit, checkin, None, complete=True)
    assert error.value.status == 409
    assert store.reply_task_receipts(patient, visit, "patient") == {}
    assert_not_written_locally(store)
