import base64
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from http.client import BadStatusLine, LineTooLong
from threading import Event, Lock
from time import perf_counter, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared pytest fixture
from test_followup_cadence import pause_patient, respond, status
from test_followup_team import reassign, staffing
from test_followup_team import team as team  # noqa: PLC0414 — shared pytest fixture
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_push import DeviceReminders, provider_origin
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError

ENDPOINT = "https://fcm.googleapis.com/fcm/send/synthetic-endpoint"


def b64(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


class FakePush:
    public_key = b64(b"\x04" + b"p" * 64)

    def __init__(self, response=201):
        self.response = response
        self.sends = []

    def send(self, endpoint, p256dh, auth, payload, ttl, topic):
        self.sends.append({"endpoint": endpoint, "payload": json.loads(payload), "ttl": ttl, "topic": topic})
        if isinstance(self.response, OSError):
            raise self.response
        return self.response


def subscription(endpoint=ENDPOINT, device=None):
    return {"endpoint": endpoint, "p256dh": FakePush.public_key, "auth": b64(b"a" * 16), "device": device or b64(b"d" * 32)}


@pytest.fixture
def device_session(team, cadence, monkeypatch):
    patient, _, doctor, _, path, *_ = team
    fields, move, scheduler = cadence
    now = move(0, 8)
    sender = FakePush()
    reminders = DeviceReminders(scheduler.store, sender, ORIGIN)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_push.datetime", Clock)
    app = create_pilot_app(scheduler.store.path, origin=ORIGIN, push_transport=sender)

    def advance(day, hour, minute=0):
        nonlocal now
        now = move(day, hour, minute)
        return now

    def enroll(channels):
        assert send(doctor, path + "/cadence", fields).is_success
        assert patient.get(path).is_success
        assert send(channels, path + "/device-reminders", subscription()).is_success

    with TestClient(app, base_url=ORIGIN, cookies=patient.cookies) as channels:
        yield channels, enroll, advance, reminders, sender


def test_device_status_returns_only_a_fingerprint_to_the_current_device(team, device_session):
    _, _, _, _, path, *_ = team
    channels, enroll, *_ = device_session
    enroll(channels)
    registered = subscription()
    payload = json.dumps([registered[field] for field in ("endpoint", "p256dh", "auth")], separators=(",", ":"))
    endpoint = path + "/device-reminders"
    current = channels.get(endpoint, headers={"X-Continu-Reminder-Device": registered["device"]})
    assert current.is_success
    assert current.json()["subscription_fingerprint"] == sha256(payload.encode()).hexdigest()
    assert not {"endpoint", "p256dh", "auth"}.intersection(current.json())
    other = channels.get(endpoint, headers={"X-Continu-Reminder-Device": b64(b"o" * 32)})
    assert other.is_success and other.json()["previous_device"] and not other.json()["this_device"]
    assert "subscription_fingerprint" not in other.json()


def test_closed_page_routing_claims_once_and_recovers_without_backfill(team, cadence, device_session):
    _, nurse, doctor, _, path, _, _, _ = team
    channels, enroll, advance, reminders, sender = device_session
    enroll(channels)
    assert channels.get(path + "/device-reminders").json()["enabled"]
    start = advance(0, 9)
    restart = DeviceReminders(reminders.store, sender, ORIGIN)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(worker.dispatch, start) for worker in (reminders, restart)]
        for result in results:
            result.result()
    assert len(sender.sends) == 1
    assert sender.sends[0]["payload"]["notification"] == {
        "title": "ContinuCare", "body": "您有一条提醒。打开应用查看。", "lang": "zh-CN",
        "tag": "continucare-reminder", "navigate": ORIGIN + "/preparation?entry=check-in",
    }
    assert 0 < sender.sends[0]["ttl"] <= 300 and len(sender.sends[0]["topic"]) == 32
    fields = cadence[0]
    current = status(doctor, path)["schedule"]
    assert send(doctor, path + "/cadence", {**fields, "schedule": str(current["id"])}).is_success
    restart.dispatch(start)
    assert len(sender.sends) == 1

    restart.dispatch(advance(0, 12))
    assert len(sender.sends) == 2
    assert sender.sends[0]["topic"] != sender.sends[1]["topic"]
    restart.dispatch(advance(0, 17))
    assert len(sender.sends) == 2 and status(nurse, path)["tasks"][0]["kind"] == "contact"
    restart.dispatch(advance(1, 13))
    assert len(sender.sends) == 3  # Restart after both alert times emits only the still-current prompt.
    restart.dispatch(advance(2, 18))
    assert len(sender.sends) == 3 and status(nurse, path)["tasks"][0]["missing"] == 3


def test_terminal_detects_stalled_device_dispatch_while_site_checkins_keep_working(team, cadence, monkeypatch, tmp_path):
    patient, _, doctor, terminal, path, visit, *_ = team
    fields, move, scheduler = cadence
    now = move(0, 8, 59)
    sender = FakePush()
    reminders = DeviceReminders(scheduler.store, sender, ORIGIN)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_push.datetime", Clock)
    app = create_pilot_app(scheduler.store.path, origin=ORIGIN, push_transport=sender)
    with (
        closing(TestClient(app, base_url=ORIGIN, cookies=terminal.cookies)) as operator,
        closing(TestClient(app, base_url=ORIGIN, cookies=patient.cookies)) as channels,
    ):
        assert send(doctor, path + "/cadence", fields).is_success
        assert patient.get(path).is_success
        assert send(channels, path + "/device-reminders", subscription()).is_success
        cold = operator.get("/api/terminal")
        assert cold.json()["device_reminder_health"] == {"last_scan": None, "stalled": True,
                                                     "unconfirmed_attempts": 0, "gone_attempts": 0, "observation_minutes": 15}
        reminders.dispatch(now)
        fresh = operator.get("/api/terminal", headers={"If-None-Match": cold.headers["etag"]})
        assert fresh.status_code == 200 and not fresh.json()["device_reminder_health"]["stalled"]
        assert not fresh.json()["cadence_health"]["stalled"]
        checkpoint = fresh.json()["device_reminder_health"]["last_scan"]
        assert not sender.sends
        now = move(0, 9)
        assert status(channels, path)["today"]["stage"] == "due"
        assert operator.get("/api/terminal", headers={"If-None-Match": fresh.headers["etag"]}).status_code == 304

        now = move(0, 9, 6)
        late = operator.get("/api/terminal", headers={"If-None-Match": fresh.headers["etag"]})
        assert late.status_code == 200
        assert late.json()["device_reminder_health"] == {"last_scan": checkpoint, "stalled": True,
                                                     "unconfirmed_attempts": 0, "gone_attempts": 0, "observation_minutes": 15}
        assert not late.json()["cadence_health"]["stalled"]
        assert status(channels, path)["today"]["stage"] == "due"
        assert channels.get(path + "/device-reminders").json()["enabled"]
        assert channels.get("/api/terminal", headers={"If-None-Match": "*"}).status_code == 403
        with scheduler.store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_push_attempts").fetchone()[0] == 0
        assert ENDPOINT not in late.text and sender.public_key not in late.text

        reminders.dispatch(now)
        resumed = operator.get("/api/terminal", headers={"If-None-Match": late.headers["etag"]})
        assert resumed.status_code == 200 and not resumed.json()["device_reminder_health"]["stalled"]
        assert not sender.sends
        # An earlier completed scan cannot replace a more recent persisted heartbeat.
        reminders.dispatch(now - timedelta(minutes=1))
        assert operator.get("/api/terminal").json()["device_reminder_health"] == resumed.json()["device_reminder_health"]
        now = move(0, 12)
        reminders.dispatch(now)
        assert len(sender.sends) == 1
        with scheduler.store.tx() as db:
            assert [row["phase"] for row in db.execute("SELECT phase FROM followup_push_attempts WHERE visit_id=?", (visit,))] == ["reminder"]

        snapshot = tmp_path / "device-status-backup.sqlite"
        scheduler.store.backup(snapshot)
        restored = DeviceReminders(PilotStore(snapshot), sender, ORIGIN)
        assert restored.health() == {"last_scan": None, "stalled": True,
                                                     "unconfirmed_attempts": 0, "gone_attempts": 0, "observation_minutes": 15}


@pytest.mark.parametrize("dispatched_first", [False, True])
def test_resigning_today_cannot_send_first_question_after_the_reminder(team, cadence, device_session, dispatched_first):
    _, _, doctor, _, path, visit, *_ = team
    channels, enroll, advance, reminders, sender = device_session
    fields = cadence[0]
    fields["reminder"] = "09:01"
    enroll(channels)

    # The worker resumes after both time points and only offers the currently relevant reminder.
    resumed = advance(0, 9, 1)
    assert status(channels, path)["today"]["stage"] == "reminded"
    if dispatched_first:
        reminders.dispatch(resumed)
        assert len(sender.sends) == 1
    edited = advance(0, 9, 2)
    before = status(doctor, path)["schedule"]
    assert send(doctor, path + "/cadence", {**fields, "schedule": str(before["id"]), "reminder": "12:00"}).is_success
    assert status(channels, path)["today"]["stage"] == "reminded"
    reminders.dispatch(edited)
    reminders.dispatch(advance(0, 12))
    assert len(sender.sends) == 1
    with reminders.store.tx() as db:
        phases = db.execute("SELECT phase FROM followup_push_attempts WHERE visit_id=?", (visit,)).fetchall()
    assert [row["phase"] for row in phases] == ["reminder"]


@pytest.mark.parametrize("action", ["report", "skip", "pause"])
def test_checked_patient_state_wins_before_push_claim(team, device_session, action):
    patient, _, _, _, path, *_ = team
    channels, enroll, advance, reminders, sender = device_session
    enroll(channels)
    at = advance(0, 9)
    state = status(patient, path)
    schedule = state["schedule"]
    if action == "report":
        assert respond(patient, path, state, "same").is_success
    elif action == "skip":
        assert send(patient, path + "/cadence/skip", {"schedule": str(schedule["id"]), "day": state["date"]}).is_success
    else:
        assert pause_patient(patient, path, schedule, state["date"]).is_success
    reminders.dispatch(at)
    reminders.dispatch(advance(0, 12))
    assert sender.sends == []


@pytest.mark.parametrize("action", ["report", "skip", "pause", "disable", "withdraw", "replace_device", "revoke_scope"])
@pytest.mark.parametrize("parallel", [False, True])
def test_state_committed_while_preparing_push_wins_before_transport(team, device_session, monkeypatch, action, parallel):
    patient, _, doctor, terminal, path, visit, *_ = team
    channels, enroll, advance, reminders, sender = device_session
    sender.concurrent_sends = parallel
    enroll(channels)
    at = advance(0, 9)
    state = status(channels, path)
    preparing = Event()
    updated = Event()
    topic_prefix = (subscription()["device"] + "|").encode()

    def wait_for_state_change(data):
        if data.startswith(topic_prefix):
            preparing.set()
            assert updated.wait(timeout=5)
        return sha256(data)

    monkeypatch.setattr("continucare_v2.pilot_push.hashlib", SimpleNamespace(sha256=wait_for_state_change))
    with ThreadPoolExecutor(max_workers=1) as worker:
        waiting = worker.submit(reminders.dispatch, at)
        try:
            assert preparing.wait(timeout=5)
            if action == "report":
                response = respond(patient, path, state, "same")
            elif action == "skip":
                response = send(patient, path + "/cadence/skip", {"schedule": str(state["schedule"]["id"]), "day": state["date"]})
            elif action == "pause":
                response = pause_patient(patient, path, state["schedule"], state["date"])
            elif action == "disable":
                response = send(channels, path + "/device-reminders/disable", {})
            elif action == "withdraw":
                response = send(doctor, path + "/cancel", {"revision": "1"})
            elif action == "replace_device":
                advance(0, 9, 1)
                response = send(channels, path + "/device-reminders", subscription(ENDPOINT + "-next", b64(b"n" * 32)))
            else:
                response = send(terminal, "/api/terminal/scope", {
                    "account": staffing(terminal, visit)["nurse_id"], "subject": "TEST-A", "label": "",
                })
            assert response.is_success
        finally:
            updated.set()
        waiting.result(timeout=5)
    assert sender.sends == []
    with reminders.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_push_attempts WHERE visit_id=?", (visit,)).fetchone()[0] == 0
    if action == "replace_device":
        reminders.dispatch(advance(0, 12))
        assert [item["endpoint"] for item in sender.sends] == [ENDPOINT + "-next"]


@pytest.mark.parametrize("removed", ["scope", "account"])
@pytest.mark.parametrize("restored_minute", [3, 6])
def test_unavailable_nurse_suspends_push_until_authorized_handoff(team, device_session, restored_minute, removed):
    patient, _, _, terminal, path, visit, provision, source = team
    channels, enroll, advance, reminders, sender = device_session
    enroll(channels)
    nurse_id = staffing(terminal, visit)["nurse_id"]
    if removed == "scope":
        response = send(terminal, "/api/terminal/scope", {"account": nurse_id, "subject": "TEST-A", "label": ""})
    else:
        response = send(terminal, "/api/terminal/revoke", {"account": nurse_id})
    assert response.is_success
    reminders.dispatch(advance(0, 9))
    state = status(patient, path)
    assert state["today"]["stage"] == "due" and not state["reception"]["available"]
    assert respond(patient, path, state, "same").status_code == 409
    assert sender.sends == []

    backup_id, backup = provision("nurse", "合成接班护士")
    with backup:
        restored = advance(0, 9, restored_minute)
        assert reassign(terminal, visit, "nurse", backup_id).is_success
        source["available"] = False
        assert status(patient, path)["reception"]["available"]
        reminders.dispatch(restored)
        reminders.dispatch(restored)
        assert len(sender.sends) == int(restored_minute == 3)
        reminders.dispatch(advance(0, 12))
        assert len(sender.sends) == 1 + int(restored_minute == 3)


def test_prompt_selected_near_reminder_time_yields_to_the_later_phase(team, device_session, monkeypatch):
    _, _, _, _, path, visit, *_ = team
    channels, enroll, advance, reminders, sender = device_session
    enroll(channels)
    advance(0, 9)
    moved = False

    def pass_reminder_time(data):
        nonlocal moved
        if not moved:
            moved = True
            advance(0, 12)
        return sha256(data)

    monkeypatch.setattr("continucare_v2.pilot_push.hashlib", SimpleNamespace(sha256=pass_reminder_time))
    reminders.dispatch()
    assert status(channels, path)["today"]["stage"] == "reminded"
    assert len(sender.sends) == 1
    with reminders.store.tx() as db:
        assert [row["phase"] for row in db.execute("SELECT phase FROM followup_push_attempts WHERE visit_id=?", (visit,))] == ["reminder"]


@pytest.mark.parametrize("parallel", [False, True])
def test_patient_can_submit_while_transport_is_busy_and_unknown_send_is_not_retried(team, device_session, monkeypatch, parallel):
    patient, _, _, _, path, visit, *_ = team
    channels, enroll, advance, reminders, sender = device_session
    sender.concurrent_sends = parallel
    enroll(channels)
    at = advance(0, 9)
    started = Event()
    finish = Event()
    send_once = sender.send
    sender.response = TimeoutError("合成传输已开始但结果未知。")

    def hold_transport(*args):
        started.set()
        assert finish.wait(timeout=5)
        return send_once(*args)

    monkeypatch.setattr(sender, "send", hold_transport)
    with ThreadPoolExecutor(max_workers=1) as worker:
        delivery = worker.submit(reminders.dispatch, at)
        try:
            assert started.wait(timeout=5)
            assert respond(patient, path, status(channels, path), "same").status_code == 201
        finally:
            finish.set()
        delivery.result(timeout=5)
    reminders.dispatch(at)
    assert len(sender.sends) == 1
    with reminders.store.tx() as db:
        assert db.execute("SELECT outcome FROM followup_push_attempts WHERE visit_id=?", (visit,)).fetchone()[0] == "unconfirmed"


@pytest.mark.parametrize("error", [BadStatusLine("synthetic invalid status"), LineTooLong("synthetic header")])
def test_malformed_provider_reply_does_not_stop_other_due_pushes_or_repeat_the_claim(cadence, error, monkeypatch):
    fields, move, scheduler = cadence
    store = scheduler.store
    enrolled_at = move(0, 8)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return enrolled_at.astimezone(tz) if tz else enrolled_at.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_push.datetime", Clock)
    _, doctor_key = store.issue_staff("合成提醒医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成提醒护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)

    class FirstResponseMalformed(FakePush):
        def send(self, *args):
            response = super().send(*args)
            if len(self.sends) == 1:
                raise error
            return response

    sender = FirstResponseMalformed()
    reminders = DeviceReminders(store, sender, ORIGIN)
    plan = {"kind": "check-appointment", "instruction": "合成安排。", "provenance": "合成签署",
            "contact": "010-55550123", "appointment": fields["ends"]}
    for index in range(2):
        visit = store.publish(doctor, {**plan, "label": f"合成提醒 {index}"}, uuid4().hex, nurse=nurse_id)["id"]
        scheduler.sign(doctor, visit, fields, now=enrolled_at)
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        store.detail(patient, visit)
        reminders.enable(patient, visit, subscription(f"{ENDPOINT}-{index}", b64(bytes([index + 1]) * 32)))

    now = move(0, 9)
    reminders.dispatch(now)
    reminders.dispatch(now)
    assert len(sender.sends) == 2
    with store.tx() as db:
        assert [row[0] for row in db.execute("SELECT outcome FROM followup_push_attempts ORDER BY outcome")] == [
            "accepted", "unconfirmed",
        ]
        assert db.execute("SELECT count(*) FROM followup_push_runtime").fetchone()[0] == 1
    reminders.dispatch(move(0, 12))
    assert len(sender.sends) == 4


def test_reminder_worker_resumes_scanning_after_a_dispatch_exception(tmp_path, monkeypatch):
    failed = Event()
    recovered = Event()

    def simulated_dispatch(_reminders):
        if not failed.is_set():
            failed.set()
            raise RuntimeError("合成发件线程启动失败")
        recovered.set()

    monkeypatch.setattr(DeviceReminders, "dispatch", simulated_dispatch)
    app = create_pilot_app(tmp_path / "worker.sqlite", origin=ORIGIN, push_transport=FakePush())
    with TestClient(app, base_url=ORIGIN):
        assert failed.wait(timeout=3)
        assert recovered.wait(timeout=8)


@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "bounded_parallel"])
def test_ward_push_wave_stays_in_the_delivery_window(cadence, monkeypatch, parallel):
    fields, move, scheduler = cadence
    store = scheduler.store
    reference = move(0, 8)
    started = None
    speed = 30
    total = 120

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            moment = reference if started is None else reference + timedelta(seconds=(perf_counter() - started) * speed)
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

    class SlowTransport(FakePush):
        concurrent_sends = parallel

        def __init__(self):
            super().__init__()
            self.lock = Lock()
            self.active = self.peak = 0
            self.returned_after = []

        def send(self, *args):
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
                super().send(*args)
            sleep(3 / speed)
            with self.lock:
                self.active -= 1
                self.returned_after.append((Clock.now(reference.tzinfo) - reference).total_seconds())
            return 201

    monkeypatch.setattr("continucare_v2.pilot_push.datetime", Clock)
    sender = SlowTransport()
    reminders = DeviceReminders(store, sender, ORIGIN)
    _, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    doctor, nurse = store.login(doctor_code), store.login(nurse_code)
    plan = {"kind": "check-appointment", "instruction": "合成安排。", "provenance": "合成署名",
            "appointment": fields["ends"], "contact": "010-55550123"}
    for index in range(total):
        visit = store.publish(doctor, {**plan, "label": f"合成提醒 {index}"}, uuid4().hex, nurse=nurse_id)["id"]
        scheduler.sign(doctor, visit, fields, now=reference)
        code = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(code, role="patient")
        store.detail(patient, visit)
        reminders.enable(patient, visit, subscription(f"{ENDPOINT}-{index}", b64(index.to_bytes(32, "big"))))

    reference = move(0, 9)
    started = perf_counter()
    deadline = reference + timedelta(minutes=5)
    while Clock.now(reference.tzinfo) < deadline and len(sender.sends) < total:
        reminders.dispatch()
        if len(sender.sends) < total:
            sleep(5 / speed)
    reminders.dispatch()
    accepted_in_window = sum(elapsed <= 300 for elapsed in sender.returned_after)
    with store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_push_attempts WHERE outcome='accepted'").fetchone()[0] == len(sender.sends)
    assert len({sent["topic"] for sent in sender.sends}) == len(sender.sends)
    print(json.dumps({"parallel": parallel, "devices": total, "attempted": len(sender.sends),
                      "accepted_in_window": accepted_in_window, "peak_in_flight": sender.peak,
                      "last_provider_response_virtual_seconds": round(max(sender.returned_after), 1)}))
    if parallel:
        assert accepted_in_window == total
        assert 1 < sender.peak <= 4
    else:
        assert 0 < accepted_in_window < total
        assert sender.peak == 1


def test_push_permissions_outcomes_backup_and_reissue(team, device_session, tmp_path):
    _, nurse, doctor, _, path, _, _, _ = team
    channels, enroll, advance, reminders, sender = device_session
    assert nurse.get(path + "/device-reminders").status_code == 403
    assert send(doctor, path + "/device-reminders", subscription()).status_code == 403
    enroll(channels)
    assert "synthetic-endpoint" not in channels.get(path + "/device-reminders").text
    assert "synthetic-endpoint" not in nurse.get("/api/visits").text
    with closing(reminders.store.connect()) as db, db:
        db.execute("PRAGMA secure_delete = OFF")
        db.execute("UPDATE followup_push_devices SET endpoint=?", (ENDPOINT + "-formerly-removed",))
        db.execute("UPDATE followup_push_devices SET endpoint=?", (ENDPOINT,))
    backup = tmp_path / "sanitized.sqlite"
    reminders.store.backup(backup)
    assert b"synthetic-endpoint" not in backup.read_bytes()

    sender.response = TimeoutError("synthetic transport outcome unknown")
    at = advance(0, 9)
    reminders.dispatch(at)
    reminders.dispatch(at)
    assert len(sender.sends) == 1
    assert status(nurse, path)["tasks"] == []
    sender.response = 410
    reminders.dispatch(advance(0, 12))
    assert not channels.get(path + "/device-reminders").json()["previous_device"]
    assert len(sender.sends) == 2
    assert send(channels, path + "/device-reminders", subscription()).is_success
    assert send(nurse, path + "/deliver", {"revision": "1", "request_id": uuid4().hex}).is_success
    reminders.dispatch(advance(1, 9))
    assert len(sender.sends) == 2
    assert channels.get(path + "/device-reminders").status_code == 401


def test_switching_shared_browser_clears_enrollment_after_session_expired(team, device_session):
    _, _, _, _, path, *_ = team
    channels, enroll, advance, reminders, sender = device_session
    enroll(channels)
    # A second patient permits testing the switch without a long-lived prior browser session.
    with reminders.store.tx(write=True) as db:
        _, second_code = reminders.store._add_account(db, "合成第二患者", "patient")
        old_id = db.execute("SELECT patient_id FROM visits").fetchone()[0]
        db.execute("DELETE FROM account_sessions WHERE account_id=?", (old_id,))
    assert channels.get(path + "/device-reminders").status_code == 401
    assert send(channels, "/api/invite", {"code": second_code, "reminder_device": subscription()["device"]}).is_success
    reminders.dispatch(advance(0, 9))
    assert sender.sends == []


@pytest.mark.parametrize("enrolled_before_switch", [False, True])
def test_replaced_browser_session_cannot_enable_old_patient_reminders(tmp_path, enrolled_before_switch):
    store = PilotStore(tmp_path / "shared-reminders.sqlite")
    _, doctor_key = store.issue_staff("合成提醒医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成提醒护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    plan = {"kind": "check-appointment", "instruction": "合成复诊安排。", "provenance": "合成签署",
            "contact": "010-55550123", "appointment": (local_day() + timedelta(days=2)).isoformat()}

    def publish(label):
        visit = store.publish(doctor, {**plan, "label": label}, uuid4().hex, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        return f"/api/visits/{visit}/device-reminders", invite

    path_a, code_a = publish("合成共享设备患者甲")
    path_b, code_b = publish("合成共享设备患者乙")
    raw = subscription()
    another = subscription(ENDPOINT + "-on-second-device", b64(b"e" * 32))
    app = create_pilot_app(store.path, origin=ORIGIN, push_transport=FakePush())
    with TestClient(app, base_url=ORIGIN) as shared, TestClient(app, base_url=ORIGIN) as separate:
        assert send(shared, "/api/invite", {"code": code_a, "reminder_device": raw["device"]}).is_success
        assert send(separate, "/api/invite", {"code": code_a, "reminder_device": another["device"]}).is_success
        if enrolled_before_switch:
            assert send(shared, path_a, raw).is_success
        with TestClient(app, base_url=ORIGIN, cookies=shared.cookies) as oldest:
            assert send(shared, "/api/invite", {"code": code_a, "reminder_device": raw["device"]}).is_success
            assert shared.get(path_a).json()["enabled"] == enrolled_before_switch
            assert send(oldest, path_a, raw).status_code == 409
            with TestClient(app, base_url=ORIGIN, cookies=shared.cookies) as previous:
                assert send(shared, "/api/invite", {"code": code_b, "reminder_device": raw["device"]}).is_success
                assert not shared.get(path_b).json()["enabled"]
                for old in (oldest, previous):
                    assert send(old, path_a, raw).status_code == 409
                assert not separate.get(path_a).json()["enabled"]
                assert send(shared, path_b, raw).is_success
                assert send(separate, path_a, another).is_success
                assert send(previous, path_a + "/disable", {"device": raw["device"]}).status_code == 409
                assert shared.get(path_b).json()["enabled"]
                assert separate.get(path_a).json()["enabled"]
    backup = tmp_path / "shared-reminders-backup.sqlite"
    store.backup(backup)
    with PilotStore(backup).tx() as db:
        assert not db.execute("SELECT 1 FROM followup_push_device_sessions").fetchone()


@pytest.mark.parametrize("endpoint", [
    "http://fcm.googleapis.com/x", "https://fcm.googleapis.com.attacker.invalid/x",
    "https://fcm.googleapis.com@other.invalid/x", "https://127.0.0.1/x",
    "https://fcm.googleapis.com:444/x", "https://fcm.googleapis.com/x#fragment",
])
def test_device_endpoint_is_limited_to_browser_push_providers(endpoint):
    with pytest.raises(WorkflowError, match="不受支持"):
        provider_origin(endpoint)


def test_vapid_envelopes_are_encrypted_and_recipient_url_never_redirects(tmp_path, monkeypatch):
    crypto = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    vapid_module = pytest.importorskip("py_vapid")
    http_ece = pytest.importorskip("http_ece")
    from urllib.error import HTTPError

    from continucare_v2.pilot_push import web_push_transport

    send_key = vapid_module.Vapid()
    send_key.generate_keys()
    send_key.save_key(str(tmp_path / "synthetic-vapid.pem"))
    receiver_key = crypto.generate_private_key(crypto.SECP256R1())
    auth = b"a" * 16
    receiver = receiver_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    attempts = []

    class LocalCapture:
        def open(self, request, *, timeout):
            attempts.append(request)
            assert timeout == 3
            assert request.get_header("Authorization").startswith("vapid ")
            assert request.get_header("Ttl") == "90"
            assert request.get_header("Topic") == "opaque-topic"
            assert b"synthetic test" not in request.data
            assert http_ece.decrypt(request.data, private_key=receiver_key, auth_secret=auth) == b"synthetic test"
            raise HTTPError(request.full_url, 307, "synthetic redirect", {}, None)

    def no_network(proxy, redirects):
        assert proxy.proxies == {}
        assert redirects.redirect_request(None, None, 307, "", {}, "https://other.invalid") is None
        return LocalCapture()

    monkeypatch.setattr("continucare_v2.pilot_push.build_opener", no_network)
    missing = tmp_path / "missing-vapid.pem"
    with pytest.raises(ValueError, match="无法读取"):
        web_push_transport(str(missing), "mailto:admin@example.org")
    assert not missing.exists()
    with pytest.raises(ValueError, match="地址无效"):
        web_push_transport(str(tmp_path / "synthetic-vapid.pem"), "mailto:invalid")
    sender = web_push_transport(str(tmp_path / "synthetic-vapid.pem"), "mailto:admin@example.org")
    assert len(sender.public_key) == 87
    assert sender.send(ENDPOINT, b64(receiver), b64(auth), "synthetic test", 90, "opaque-topic") == 307
    with pytest.raises(WorkflowError):
        sender.send("https://other.invalid/x", b64(receiver), b64(auth), "synthetic test", 90, "opaque-topic")
    assert len(attempts) == 1


@pytest.mark.parametrize("outcome", ["unconfirmed", "gone"])
def test_terminal_observes_recent_failed_attempts_even_when_worker_is_healthy(team, device_session, outcome):
    _, nurse, _, terminal, path, visit, *_ = team
    channels, enroll, advance, reminders, sender = device_session
    with closing(TestClient(channels.app, base_url=ORIGIN, cookies=terminal.cookies)) as desk:
        enroll(channels)
        reminders.dispatch(advance(0, 8, 59))
        initial = desk.get("/api/terminal")
        assert not initial.json()["device_reminder_health"]["stalled"]
        sender.response = TimeoutError("Synthetic attempt with no provider receipt") if outcome == "unconfirmed" else 410
        counter = "unconfirmed_attempts" if outcome == "unconfirmed" else "gone_attempts"
        now = advance(0, 9)
        reminders.dispatch(now)
        reminders.dispatch(now)
        with reminders.store.tx() as db:
            assert db.execute("SELECT outcome FROM followup_push_attempts WHERE visit_id=?", (visit,)).fetchone()[0] == outcome
        assert len(sender.sends) == 1 and not status(nurse, path)["tasks"]
        uncertain = desk.get("/api/terminal", headers={"If-None-Match": initial.headers["etag"]})
        assert uncertain.status_code == 200
        delivery = uncertain.json()["device_reminder_health"]
        assert not delivery["stalled"] and delivery[counter] == 1 and delivery["observation_minutes"] == 15
        if outcome == "gone":
            assert delivery["unconfirmed_attempts"] == 0

        reminders.dispatch(advance(0, 9, 14))
        assert desk.get("/api/terminal", headers={"If-None-Match": uncertain.headers["etag"]}).status_code == 304
        reminders.dispatch(advance(0, 9, 15))
        expired = desk.get("/api/terminal", headers={"If-None-Match": uncertain.headers["etag"]})
        assert expired.status_code == 200 and not expired.json()["device_reminder_health"]["stalled"]
        assert expired.json()["device_reminder_health"][counter] == 0

        if outcome == "gone":
            assert send(channels, path + "/device-reminders", subscription()).is_success
        sender.response = 201
        reminders.dispatch(advance(0, 12))
        assert len(sender.sends) == 2
        assert desk.get("/api/terminal").json()["device_reminder_health"]["unconfirmed_attempts"] == 0
        advance(0, 17)
        assert status(nurse, path)["tasks"][0]["kind"] == "contact"
