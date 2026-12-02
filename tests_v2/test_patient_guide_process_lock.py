import hashlib
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_pilot import ORIGIN, Spy, plan_data, sign_in, write
from test_wiki_patient_guide import ask
from test_wiki_patient_guide import case as case  # noqa: PLC0414

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError


def test_two_apps_retry_a_public_request_without_holding_up_other_patient_work(case, monkeypatch):
    store, owner, visit = case
    other = store.publish(owner, plan_data(), uuid4().hex)
    entered, release = Event(), Event()

    class Held(Spy):
        def organize(self, turns, *, followup):
            entered.set()
            assert release.wait(5)
            return super().organize(turns, followup=followup)

    original, replica = Held(), Spy()
    app = create_pilot_app(store.path, origin=ORIGIN, dialogue=original)
    second_app = create_pilot_app(store.path, origin=ORIGIN, dialogue=replica)
    with (TestClient(app, base_url=ORIGIN) as first, TestClient(second_app, base_url=ORIGIN) as second,
          TestClient(second_app, base_url=ORIGIN) as unrelated, ThreadPoolExecutor() as pool):
        route = "/api/visits/" + visit["id"] + "/guide"
        other_route = "/api/visits/" + other["id"] + "/guide"
        sign_in(first, visit["access_code"])
        sign_in(second, visit["access_code"])
        sign_in(unrelated, other["access_code"])
        fields = ask(first, route)
        working = pool.submit(write, first, route, fields)
        try:
            assert entered.wait(5)
            monkeypatch.setattr("continucare_v2.pilot_store.PUBLIC_GUIDE_LOCK_WAIT", .05)
            busy = write(second, route, fields)
            assert busy.status_code == 503 and "稍后重试" in busy.text and not replica.turns
            own_fields = ask(unrelated, other_route)
            # Choose a different bucket deterministically, even when the two random IDs share a prefix.
            bucket = hashlib.sha256((visit["id"] + fields["request_id"]).encode()).digest()[0]
            while hashlib.sha256((other["id"] + own_fields["request_id"]).encode()).digest()[0] == bucket:
                own_fields["request_id"] = uuid4().hex
            assert write(unrelated, other_route, own_fields).is_success and len(replica.turns) == 1
        finally:
            release.set()
        first_answer = working.result()
        assert first_answer.is_success and len(original.turns) == 1
        with store.public_guide_lock(visit["id"], fields["request_id"]):
            assert write(second, route, fields).json() == first_answer.json()
        assert len(replica.turns) == 1
        assert len(second.get(route + "?revision=1").json()["entries"]) == 2


def _hold_in_child(path, visit, request_id, signal, release):
    with PilotStore(path).public_guide_lock(visit, request_id):
        signal.set()
        release.wait(15)


def test_worker_exit_releases_the_same_reservation_and_files_are_bounded(case, monkeypatch):
    store, _, visit = case
    request_id = uuid4().hex
    ctx = multiprocessing.get_context("spawn")
    entered, release = ctx.Event(), ctx.Event()
    child = ctx.Process(target=_hold_in_child, args=(store.path, visit["id"], request_id, entered, release))
    child.start()
    try:
        assert entered.wait(8)
        monkeypatch.setattr("continucare_v2.pilot_store.PUBLIC_GUIDE_LOCK_WAIT", .05)
        with pytest.raises(WorkflowError, match="稍后重试"), store.public_guide_lock(visit["id"], request_id):
            pytest.fail("Another process owns this reservation")
    finally:
        child.terminate()
        child.join(5)
    assert not child.is_alive()
    with store.public_guide_lock(visit["id"], request_id):
        pass
    for i in range(300):
        with store.public_guide_lock(visit["id"], f"{i:032x}"):
            pass
    files = list(store.path.with_name(store.path.name + ".guide-locks").iterdir())
    assert 1 < len(files) <= 256 and all(f.stat().st_size == 0 for f in files)
