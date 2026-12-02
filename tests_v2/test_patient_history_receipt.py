from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from starlette.testclient import TestClient
from test_browser import live_url
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, hospital_bundle, send
from test_patient_plan_history import plan
from test_patient_question_history import EMPTY, answer, ask, publish

from continucare_v2 import patient_plan_history, pilot_store
from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

PATIENT_PAGE = {"X-Continu-View": "patient-current-plan"}
SOURCE_QUESTION = "合成原留言，复诊要准备哪些材料？"
SOURCE_REPLY = "合成原答复：请带纸面记录，到场核对。"


def receipts(client, path, opening):
    page = client.get(path, headers=PATIENT_PAGE).json()
    return {
        "/plan-history": {"revision": opening["revision"], "proof": page["plan_display_proof"]},
        "/question-answer-open": {**opening, "proof": page["inbox"]["answer_open_proof"]},
    }


def assert_receipts(client, path, packet, statuses):
    assert tuple(send(client, path + route, fields).status_code for route, fields in packet.items()) == statuses


@pytest.mark.parametrize("offset_ms, expected", [(300_000, (204, 200)), (300_001, (409, 409))])
def test_first_replacement_sets_exact_receipt_deadline(tmp_path, monkeypatch, offset_ms, expected):
    store = PilotStore(tmp_path / "deadline.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    patient = store.login(invite, role="patient")
    ask(store, patient, visit, SOURCE_QUESTION)
    opening = answer(store, doctor, nurse, visit, SOURCE_REPLY)
    path = f"/api/visits/{visit}"
    first_replacement_at = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1)
    initial_day = plan(4)["appointment"]
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as client:
        assert send(client, "/api/invite", {"code": invite}).is_success
        initial = client.get(path).json()
        assert "answer_open_proof" not in initial["inbox"]
        original_question, original_answer = initial["task"]["events"]
        packet = receipts(client, path, opening)
        assert client.get(path + "/question-history", params={"revision": 1}).json() == EMPTY

        now = first_replacement_at
        def frozen_time():
            return now.isoformat(timespec="milliseconds")

        monkeypatch.setattr(pilot_store, "utc_now", frozen_time)
        monkeypatch.setattr(patient_plan_history, "utc_now", frozen_time)
        store.replace(doctor, visit, 1, False, plan(6))
        now += timedelta(minutes=4, seconds=59)
        store.replace(doctor, visit, 2, False, plan(8))
        assert client.get(path + "/plan-history", params={"revision": 3}).json() == {"entries": []}
        assert client.get(path + "/question-history", params={"revision": 3}).json() == EMPTY

        now = first_replacement_at + timedelta(milliseconds=offset_ms)
        assert_receipts(client, path, packet, expected)
        dates = client.get(path + "/plan-history", params={"revision": 3}).json()["entries"]
        replies = client.get(path + "/question-history", params={"revision": 3}).json()["entries"]
        if expected == (409, 409):
            assert not dates and not replies
        else:
            assert dates == [{
                "revision": 1, "appointment": initial_day, "published_at": initial["published_at"], "source": "manual",
            }]
            assert replies == [{
                "revision": 1, "question": SOURCE_QUESTION, "asked_at": original_question["occurred_at"],
                "reply": SOURCE_REPLY, "signed_at": original_answer["occurred_at"],
                "role": "doctor", "author": "合成签发医生",
            }]
            now += timedelta(minutes=5)
            assert_receipts(client, path, packet, (204, 200))
            with store.tx() as db:
                for table, timestamp in (("followup_plan_displays", "displayed_at"),
                                         ("followup_question_history_opens", "opened_at")):
                    rows = db.execute(f"SELECT {timestamp} FROM {table}").fetchall()
                    initial_acceptance = first_replacement_at + timedelta(milliseconds=offset_ms)
                    assert [row[0] for row in rows] == [initial_acceptance.isoformat(timespec="milliseconds")]


def test_late_receipt_after_restart_requires_the_projected_reply(tmp_path):
    store = PilotStore(tmp_path / "server-restart.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    patient = store.login(invite, role="patient")
    ask(store, patient, visit, "合成第一条原留言。")
    first = answer(store, doctor, nurse, visit, "合成第一条未打开的回复。")
    ask(store, patient, visit, SOURCE_QUESTION)
    opening = answer(store, doctor, nurse, visit, SOURCE_REPLY)
    path = f"/api/visits/{visit}"
    with live_url(store.path, "--pilot") as address, httpx.Client(base_url=address) as client:
        assert client.post("/api/invite", json={"code": invite}, headers={"Origin": address}).is_success
        packet = receipts(client, path, opening)
        cookies = dict(client.cookies)
    store.replace(doctor, visit, 1, False, plan(6))
    patient_new_question = "合成当前留言。"
    ask(store, patient, visit, patient_new_question)
    answer(store, doctor, nurse, visit, "合成本次仍未打开的回复。")
    with live_url(store.path, "--pilot") as address, httpx.Client(base_url=address, cookies=cookies) as client:
        # The first reply was visible in the log, but this projection authorized opening the second.
        request = {**packet["/question-answer-open"], "version": first["version"]}
        assert client.post(path + "/question-answer-open", json=request, headers={"Origin": address}).status_code == 409
        assert client.post(path + "/question-answer-open", json=opening, headers={"Origin": address}).status_code == 404
        for route, fields in packet.items():
            assert client.post(path + route, json=fields, headers={"Origin": address}).is_success
        rows = client.get(path + "/question-history", params={"revision": 2}).json()["entries"]
        assert [row["reply"] for row in rows] == [SOURCE_REPLY]
        assert client.get(path).json()["inbox"]["opened_answer"] is None


def test_stopped_and_reissued_invitation_boundaries_for_late_receipts(tmp_path):
    store = PilotStore(tmp_path / "invitation.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    patient = store.login(invite, role="patient")
    ask(store, patient, visit, SOURCE_QUESTION)
    opening = answer(store, doctor, nurse, visit, SOURCE_REPLY)
    path = f"/api/visits/{visit}"
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as client:
        assert send(client, "/api/invite", {"code": invite}).is_success
        packet = receipts(client, path, opening)
        store.withdraw(doctor, visit, 1)
        assert_receipts(client, path, packet, (409, 409))
        store.replace(doctor, visit, 1, True, plan(6))
        assert_receipts(client, path, packet, (204, 200))

        ask(store, patient, visit, "合成换发前原留言。")
        next_opening = answer(store, doctor, nurse, visit, "合成换发前原答复。")
        pending = receipts(client, path, next_opening)
        store.replace(doctor, visit, 2, False, plan(8))
        new_invite = store.release_invitation(nurse, visit, 3, uuid4().hex)
        assert_receipts(client, path, pending, (401, 401))
        assert send(client, "/api/invite", {"code": new_invite}).is_success
        assert_receipts(client, path, pending, (409, 409))
        assert client.get(path + "/plan-history", params={"revision": 3}).json() == {"entries": []}
        assert client.get(path + "/question-history", params={"revision": 3}).json() == EMPTY


def test_late_receipts_recheck_both_hospital_bindings(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "hospital.sqlite")
    day = plan(4)["appointment"]

    def upstream(*_args):
        return 200, hospital_bundle(day)

    with stub_api(upstream) as origin:
        hospital = HospitalReader(origin)
        authority = read_visit(hospital, "TEST-A")
        visit, invite, doctor, nurse, _, nurse_id = publish(store, authority)
        patient = store.login(invite, role="patient")
        ask(store, patient, visit, SOURCE_QUESTION)
        opening = answer(store, doctor, nurse, visit, SOURCE_REPLY)
        path = f"/api/visits/{visit}"
        with TestClient(create_pilot_app(store.path, origin=ORIGIN, hospital=hospital), base_url=ORIGIN) as client:
            assert send(client, "/api/invite", {"code": invite}).is_success
            packet = receipts(client, path, opening)
            day = plan(6)["appointment"]
            store.replace(doctor, visit, 1, False, plan(6), read_visit(hospital, "TEST-A"))
            store.set_hospital_scope(nurse_id, authority["namespace"], "TEST-A", "")
            assert_receipts(client, path, packet, (409, 409))
            store.set_hospital_scope(nurse_id, authority["namespace"], "TEST-A", "合成医院患者")
            # A normal update forbids switching subjects. Exercise the read predicate with an inconsistent fixture.
            bound_source = PilotStore._bound_source

            def mismatched_bound(db, visit_id, revision):
                source = bound_source(db, visit_id, revision)
                return {**source, "subject": "TEST-B"} if revision == 1 and source else source

            with monkeypatch.context() as historical_record:
                historical_record.setattr(PilotStore, "_bound_source", staticmethod(mismatched_bound))
                assert_receipts(client, path, packet, (409, 409))
            assert_receipts(client, path, packet, (204, 200))
            assert client.get(path + "/plan-history", params={"revision": 2}).json()["entries"][0]["source"] == "hospital"
            assert client.get(path + "/question-history", params={"revision": 2}).json()["entries"][0]["reply"] == SOURCE_REPLY
