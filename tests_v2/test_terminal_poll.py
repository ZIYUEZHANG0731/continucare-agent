import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

import continucare_v2.pilot_store as store_module
import continucare_v2.pilot_terminal_poll as poll_module
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore, local_day

ORIGIN = "http://127.0.0.1:8799"
TERMINAL = "/api/terminal"


@pytest.fixture
def terminal_desk(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "synthetic-board.sqlite")
    terminal, key = store.issue_staff("合成终端", "terminal")
    nurse, _ = store.issue_staff("合成护士", "nurse")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    doctor = store.login(doctor_key)
    fields = {"kind": "check-appointment", "appointment": local_day().isoformat(), "label": "合成患者",
              "instruction": "合成医嘱", "provenance": "合成签署", "contact": "010-55550123"}
    visit = store.publish(doctor, fields, uuid4().hex, nurse=nurse)["id"]
    calls = []
    original = PilotStore.terminal_status

    def counted(self, *args, **kwargs):
        calls.append(self.path)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PilotStore, "terminal_status", counted)
    return store, (terminal, key), doctor, fields, visit, calls


def opened(api, terminal):
    assert api.post("/api/login", headers={"Origin": ORIGIN}, json={"code": terminal[1]}).status_code == 200
    api.headers["X-Continu-Actor"] = terminal[0]


def read_again(api, response):
    return api.get(TERMINAL, headers={"If-None-Match": response.headers["etag"]})


def test_terminal_poll_refreshes_after_commit_and_rechecks_access(terminal_desk, monkeypatch):
    store, terminal, doctor, fields, visit, calls = terminal_desk
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as api:
        opened(api, terminal)
        original = api.get(TERMINAL)
        assert original.status_code == 200
        calls_before = len(calls)
        assert read_again(api, original).status_code == 304
        assert len(calls) == calls_before
        entered, release = Event(), Event()
        original_audit = PilotStore._audit

        def pause(db, actor, key, event):
            original_audit(db, actor, key, event)
            if event == "updated_plan":
                entered.set()
                assert release.wait(10)

        monkeypatch.setattr(PilotStore, "_audit", staticmethod(pause))
        with ThreadPoolExecutor(max_workers=1) as pool:
            other_store = PilotStore(store.path)
            # Concurrent app construction may rewrite views. Warm after the other process starts.
            assert read_again(api, original).status_code == 304
            calls_before = len(calls)
            pending = pool.submit(other_store.replace, doctor, visit, 1, False, fields)
            try:
                assert entered.wait(5)
                assert read_again(api, original).status_code == 304
                assert len(calls) == calls_before
            finally:
                release.set()
                pending.result()

        after = read_again(api, original)
        assert after.status_code == 200
        assert after.json()["visits"][0]["nurse_basis"].startswith("2:")
        assert len(calls) == calls_before + 1
        assert read_again(api, after).status_code == 304
        assert len(calls) == calls_before + 1
        store.revoke(terminal[0])
        assert read_again(api, after).status_code == 401
        assert len(calls) == calls_before + 1


def test_terminal_poll_refreshes_for_clock_and_hospital_observation(terminal_desk, monkeypatch):
    store, terminal, _, fields, _visit, calls = terminal_desk
    factory = datetime.fromisoformat(fields["appointment"] + "T23:59:50+08:00").astimezone(UTC)
    now = [factory]
    monkeypatch.setattr(store_module, "utc_now", lambda: now[0].isoformat(timespec="milliseconds"))
    monkeypatch.setattr(poll_module, "utc_now", lambda: now[0].isoformat(timespec="milliseconds"))
    observation = {"state": "not_observed", "observed_at": None}
    reader = HospitalReader("http://127.0.0.1:19998/fhir")
    monkeypatch.setattr(reader, "appointment_observation", lambda: observation)
    monkeypatch.setattr(FollowupCadence, "tick", lambda cadence: None)
    with TestClient(create_pilot_app(store.path, origin=ORIGIN, hospital=reader), base_url=ORIGIN) as api:
        opened(api, terminal)
        first = api.get(TERMINAL)
        assert first.status_code == 200 and len(first.json()["visits"]) == 1
        assert read_again(api, first).status_code == 304
        assert len(calls) == 1
        observation = {"state": "responded", "observed_at": now[0].isoformat()}
        observed = read_again(api, first)
        assert observed.status_code == 200 and observed.json()["hospital_appointment_read"] == observation
        assert read_again(api, observed).status_code == 304
        now[0] += timedelta(seconds=11)
        next_day = read_again(api, observed)
        assert next_day.status_code == 200 and next_day.json()["visits"] == []
        assert len(calls) == 3
        now[0] -= timedelta(seconds=11)
        assert read_again(api, next_day).status_code == 200
        assert len(calls) == 4


@pytest.mark.parametrize(("reason", "after"), (("overdue", 60), ("callback", 10), ("cadence", 5)))
def test_poll_deadline_for_board_time_fields(reason, after):
    captured = datetime(2026, 12, 3, 12, tzinfo=UTC)
    row = {"last_action": None, "last_question_at": None, "overdue": False,
           "contact_due": 0, "callback_planned": False, "callback_at": None}
    health = {"stalled": True, "last_tick": None}
    if reason == "overdue":
        row.update(last_action="ask", last_question_at=(captured - timedelta(hours=24, seconds=-after)).isoformat())
    elif reason == "callback":
        row.update(contact_due=1, callback_planned=True, callback_at=(captured + timedelta(seconds=after)).isoformat())
    else:
        health.update(stalled=False, last_tick=(captured - timedelta(seconds=90 - after)).isoformat())
    assert poll_module._terminal_deadline({"cadence_health": health, "visits": [row]}, captured) == captured + timedelta(seconds=after)


def test_terminal_poll_rebuilds_after_restart_and_file_replacement(terminal_desk, monkeypatch):
    store, terminal, doctor, fields, visit, calls = terminal_desk
    monkeypatch.setattr(FollowupCadence, "tick", lambda cadence: None)
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as first:
        opened(first, terminal)
        existing = first.get(TERMINAL)
        cookies = list(first.cookies.items())
        assert read_again(first, existing).status_code == 304
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as second:
        for key, value in cookies:
            second.cookies.set(key, value)
        before_restart = len(calls)
        assert read_again(second, existing).status_code == 304
        assert len(calls) == before_restart + 1
        assert read_again(second, existing).status_code == 304
        assert len(calls) == before_restart + 1

        replacement = store.path.with_name("replacement.sqlite")
        with closing(store.connect()) as original, closing(sqlite3.connect(replacement)) as copy:
            original.backup(copy)
        replacement_store = PilotStore(replacement)
        replacement_store.replace(doctor, visit, 1, False, fields)
        with closing(replacement_store.connect()) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert not store.path.with_name(store.path.name + "-wal").stat().st_size
        replacement.replace(store.path)
        response = read_again(second, existing)
        assert response.status_code == 200 and response.json()["visits"][0]["nurse_basis"].startswith("2:")


def test_terminal_poll_does_not_store_precommit_board_when_version_changes_during_build(terminal_desk, monkeypatch):
    store, terminal, doctor, fields, visit, calls = terminal_desk
    monkeypatch.setattr(FollowupCadence, "tick", lambda cadence: None)
    original = PilotStore.terminal_status
    projected, release = Event(), Event()

    def pause(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if not projected.is_set():
            projected.set()
            assert release.wait(5)
        return result

    monkeypatch.setattr(PilotStore, "terminal_status", pause)
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as api:
        opened(api, terminal)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(api.get, TERMINAL)
            try:
                assert projected.wait(5)
                store.replace(doctor, visit, 1, False, fields)
            finally:
                release.set()
            concurrent = pending.result()
        assert concurrent.status_code == 200 and concurrent.json()["visits"][0]["nurse_basis"].startswith("1:")
        fresh = read_again(api, concurrent)
        assert fresh.status_code == 200 and fresh.json()["visits"][0]["nurse_basis"].startswith("2:")
        assert len(calls) == 2
        assert read_again(api, fresh).status_code == 304
        assert len(calls) == 2


def test_terminal_shared_roster_and_legacy_validators_do_not_cross(terminal_desk, monkeypatch):
    store, terminal, *_, calls = terminal_desk
    monkeypatch.setattr(FollowupCadence, "tick", lambda cadence: None)
    shared = {"X-Continu-Roster": "shared"}
    with TestClient(create_pilot_app(store.path, origin=ORIGIN, terminal_gzip_level=1), base_url=ORIGIN) as api:
        opened(api, terminal)
        legacy = api.get(TERMINAL)
        expected = legacy.json()["visits"][0]["eligible_owner_ids"]
        compact = api.get(TERMINAL, headers={**shared, "If-None-Match": legacy.headers["etag"]})
        assert compact.status_code == 200
        assert compact.headers["etag"] != legacy.headers["etag"]
        assert "X-Continu-Roster" in compact.headers["vary"]
        assert compact.json()["shared_owner_ids"] == expected
        assert compact.json()["visits"] == [{**legacy.json()["visits"][0], "eligible_owner_ids": None}]
        conditional = {**shared, "If-None-Match": compact.headers["etag"]}
        count = len(calls)
        assert api.get(TERMINAL, headers=conditional).status_code == 304
        assert len(calls) == count
        restored = read_again(api, compact)
        assert restored.status_code == 200
        assert "shared_owner_ids" not in restored.json()
        assert restored.json()["visits"] == legacy.json()["visits"]
        extra, _ = store.issue_staff("新增合成护士", "nurse")
        refreshed = api.get(TERMINAL, headers=conditional)
        assert refreshed.status_code == 200
        assert refreshed.json()["shared_owner_ids"] == sorted([*expected, extra])
