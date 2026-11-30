import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_team import (
    change,
    nurse_checkin_action,
    reassign,
    staff_assignment,
    staffing,
)
from test_followup_team import team as team  # noqa: PLC0414 — shared pytest fixture
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence, stamp
from continucare_v2.pilot_store import PilotStore, local_day


@pytest.fixture
def cadence(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "team.sqlite")
    scheduler = FollowupCadence(store)
    first = local_day()
    current = datetime.combine(first, datetime.min.time(), SHANGHAI)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_cadence.datetime", Clock)
    monkeypatch.setattr("continucare_v2.pilot_store.datetime", Clock)
    monkeypatch.setattr("continucare_v2.pilot_store.utc_now", lambda: stamp(current))

    def move(day, hour, minute=0, *, tick=True):
        nonlocal current
        current = current.replace(hour=hour, minute=minute) + timedelta(days=day - (current.date() - first).days)
        if tick:
            scheduler.tick()
        return current

    fields = {
        "revision": "1", "schedule": "0", "enabled": "1",
        "starts": first.isoformat(), "ends": (first + timedelta(days=3)).isoformat(),
        "prompt": "09:00", "reminder": "12:00", "cutoff": "17:00", "threshold": "2", "repeat": "daily",
    }
    return fields, move, scheduler


@pytest.fixture
def team_on_controlled_clock(cadence, request):
    # Start the app's background worker only after installing the scenario clock.
    return request.getfixturevalue("team")


def test_report_reply_draft_tracks_current_report_and_doctor_assignment(team_on_controlled_clock, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team_on_controlled_clock
    _, move, _ = cadence
    move(0, 10)
    source_body = "合成原始近况，仅供核对授权。"
    checkin = report(patient, path, "same", source_body).json()["id"]
    clinic = doctor.get("/api/visits").json()["actor"]["id"]
    draft_path = path + "/checkins/reply-draft"
    fields = {"revision": "1", "checkin": checkin, "amendment": ""}
    assert send(doctor, draft_path, fields).status_code == 409
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    assert send(nurse, draft_path, fields).status_code == 403
    original = send(doctor, draft_path, fields).json()
    assert original["source"]["label"] == "患者提交的近况"
    assert source_body not in original["text"]
    assert "稍后会" not in original["text"]
    assert send(doctor, draft_path, {**fields, "draft_basis": original["basis"]}).json()["current"]
    assert patient.get(path + "/checkins").json()["entries"][0]["reply"] is None

    move(0, 11)
    correction = amend(patient, path, checkin, "same", "合成更正后的内容。").json()["id"]
    assert send(doctor, draft_path, {**fields, "draft_basis": original["basis"]}).status_code == 409
    fields["amendment"] = correction
    updated = send(doctor, draft_path, fields).json()
    assert updated["source"]["label"] == "患者最新更正"
    assert updated["source"]["at"] != original["source"]["at"]
    assert updated["basis"] != original["basis"]

    other_id, other = provision("doctor", "合成交接医生")
    with other:
        assert reassign(terminal, visit, "doctor", other_id).is_success
        assert send(doctor, draft_path, fields).status_code == 404
        assert reassign(terminal, visit, "doctor", clinic).is_success
    body = {"checkin": checkin, "amendment": correction, "kind": "reply",
            "body": updated["text"], "draft_basis": updated["basis"]}
    assert send(doctor, path + "/checkins/amend/action", body).json()["code"] == "reply_draft_changed"
    fresh = send(doctor, draft_path, fields).json()
    body["draft_basis"] = fresh["basis"]
    assert send(doctor, path + "/checkins/amend/action", body).is_success
    assert send(doctor, path + "/checkins/amend/action", body).is_success
    assert patient.get(path + "/checkins").json()["entries"][0]["amendments"][0]["reply"] == body["body"]


def test_patient_can_add_symptom_details_without_writing_a_message_until_confirmation(team_on_controlled_clock):
    patient, nurse, doctor, terminal, path, *_ = team_on_controlled_clock
    route = path + "/ask-plan"
    symptom = "合成患者的伤口比昨天更红。"
    detail = "昨晚开始，今天更明显。"
    initial = send(patient, route, {"revision": "1", "question": symptom}).json()
    assert initial["draft"] == initial["report"] == symptom
    followup = {"revision": "1", "question": detail, "symptom_context": initial["report"]}
    added = send(patient, route, followup).json()
    assert added["draft"] == added["report"] == symptom + "\n\n" + detail
    assert added["source_url"] == initial["source_url"]
    assert send(patient, route, {**followup, "symptom_context": added["report"]}).json()["draft"] == added["draft"]
    for actor in (nurse, doctor, terminal):
        assert send(actor, route, followup).status_code == 403
    assert send(patient, route, {**followup, "revision": "2"}).status_code == 409
    assert send(patient, route, {**followup, "symptom_context": "合成：复诊在哪里？"}).status_code == 400
    assert send(patient, route, {**followup, "question": "补" * 799}).status_code == 400
    urgent = send(patient, route, {**followup, "question": "突然喘不上气了。"}).json()
    assert "notice" in urgent and "draft" not in urgent and "report" not in urgent
    split_urgent = send(patient, route, {
        **followup, "symptom_context": "合成问答：我头晕，胸口", "question": "有点紧。",
    }).json()
    assert "notice" in split_urgent and "draft" not in split_urgent and "report" not in split_urgent
    assert patient.get(path).json()["task"]["events"] == []


def test_patient_report_memory_reads_current_version_without_his(team_on_controlled_clock, cadence, monkeypatch):
    patient, nurse, doctor, terminal, path, _, _, _ = team_on_controlled_clock
    _, move, store = cadence
    move(0, 10)

    def no_hospital_access(*_args):
        raise AssertionError("A personal report read must not call HIS or the evidence harness")

    monkeypatch.setattr("continucare_v2.pilot.HospitalReader.read", no_hospital_access)
    monkeypatch.setattr("continucare_v2.pilot.CareHarness.inquire", no_hospital_access)
    route = path + "/ask-plan"

    def ask(question="我上次报了什么？随访团队收到了吗？医生回了吗？", context="", *, focus=""):
        return send(patient, route, {"revision": "1", "question": question,
                                    **({"report_context": context} if context else {}),
                                    **({"report_focus": focus} if focus else {})})

    first = ask()
    assert first.is_success and first.json()["checkin_memory"] is None
    assert "还没有" in first.json()["answer"]
    assert ask("医生回了吗？").json()["checkin_choice"]
    assert ask("我昨天填的近况提交了吗？").json()["checkin_archive"]

    saved = "我昨天报过膝盖有些痛。"
    entry = report(patient, path, "same", saved).json()["id"]
    received = ask().json()
    assert received["checkin_memory"]["id"] == entry
    assert received["checkin_memory"]["body"] == saved
    assert received["checkin_memory"]["status"] == "recorded"
    assert "随访" in received["source"]
    assert "reply" not in received["checkin_memory"]
    focused = ask("医生回了吗？这条近况医生回复了吗？", focus=entry).json()["replies"]
    assert focused[0]["checkin_choice"] and focused[1]["checkin_memory"]["id"] == entry
    pivot = ask("我刚才填了什么但没提交？这条近况医生回复了吗？", context=entry, focus=entry).json()["replies"]
    assert pivot[0]["checkin_draft"] and pivot[1]["checkin_choice"]

    move(0, 11)
    assert nurse_checkin_action(nurse, path, "review", {"checkin": entry}).is_success
    assert ask("那护士看了吗？", entry).json()["checkin_memory"]["status"] == "reviewed"
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": entry}).is_success
    assert ask("那医生回了吗？", entry).json()["checkin_memory"]["status"] == "referred"
    reply = "收到你的合成近况，方便时再说说变化。"
    assert send(doctor, path + "/checkins/reply", {"checkin": entry, "body": reply}).is_success
    replied = ask("那医生回了吗？", entry).json()
    assert replied["checkin_memory"]["status"] == "replied"
    assert replied["checkin_memory"] == ask("医生几点回复的？", entry).json()["checkin_memory"]
    assert reply not in str(replied)

    move(0, 12)
    corrected = "更正。昨晚开始到今天仍然不舒服。"
    correction = amend(patient, path, entry, "same", corrected).json()["id"]
    after = ask("这条近况医生回复了吗？", entry).json()["checkin_memory"]
    assert (after["amendment"], after["status"], after["body"]) == (correction, "recorded", corrected)
    with store.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_checkin_reply_opens").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM guide_runs").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM followup_checkins").fetchone()[0] == 1

    newer = report(patient, path, "same", "另一条刚保存的合成近况。").json()["id"]
    assert ask("医生回了吗？", entry).json()["checkin_memory"]["id"] == entry
    assert ask("我最近提交的近况是什么？", entry).json()["checkin_memory"]["id"] == newer
    paired = ask("这条近况医生回了吗？我最近提交的近况是什么？", entry).json()["replies"]
    assert [answer["checkin_memory"]["id"] for answer in paired] == [entry, newer]
    assert "未提交" in ask("我刚才填了什么但还没提交？").json()["answer"]
    assert "未提交" in ask("我刚才填了什么但没提交？").json()["answer"]
    dated = ask("我昨天的近况是几点提交的？我最近提交的近况是什么？").json()["replies"]
    assert dated[0]["checkin_day"] == (local_day() - timedelta(days=1)).isoformat()
    assert dated[0]["checkin_memory"] is None and "这天没有查到" in dated[0]["answer"]
    assert dated[1]["checkin_memory"]["id"] == newer
    assert ask("这条近况医生回了吗？", uuid4().hex).status_code == 404

    # This real but out-of-scope row must not be readable through either route.
    nursing = nurse.get("/api/visits").json()["actor"]["id"]
    other = store.store.publish(doctor.cookies["continucare_pilot"], {
        "kind": "check-appointment", "label": "另一位合成病人", "instruction": "核对合成复诊。",
        "contact": "合成联系方式", "provenance": "医护已核对", "appointment": (local_day() + timedelta(days=4)).isoformat(),
    }, uuid4().hex, nurse=nursing)["id"]
    key = store.store.release_invitation(nurse.cookies["continucare_pilot"], other, 1, uuid4().hex)
    with TestClient(create_pilot_app(store.store.path, origin=ORIGIN), base_url=ORIGIN) as outsider:
        assert send(outsider, "/api/invite", {"code": key}).is_success
        outsider_path = "/api/visits/" + other
        outsider_body = "第二位合成患者的独立原话。"
        outsider_report = report(outsider, outsider_path, "same", outsider_body).json()["id"]
        response = ask("那医生回了吗？", outsider_report)
        assert response.status_code == 404 and outsider_body not in response.text
        assert outsider_body not in patient.get(path + "/checkins?include=" + outsider_report).text
        assert send(outsider, route, {"revision": "1", "question": "我上次报了什么？"}).status_code == 404
    for actor in (nurse, doctor, terminal):
        assert send(actor, route, {"revision": "1", "question": "上次报了什么？"}).status_code == 403
    move(0, 13)
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": newer}).is_success
    newest_amendment = amend(patient, path, newer, "same", "这次更正尚未转给医生。").json()["id"]
    info = ask("这条近况医生回复了吗？", newer).json()["checkin_memory"]
    assert (info["amendment"], info["status"]) == (newest_amendment, "recorded")
    assert amendment_action(nurse, path, newer, newest_amendment, "refer").is_success
    assert ask("这条近况医生回复了吗？", newer).json()["checkin_memory"]["status"] == "referred"
    next_amendment = amend(patient, path, newer, "same", "再次更新的合成近况。", previous=newest_amendment).json()["id"]
    assert ask("这条近况医生回复了吗？", newer).json()["checkin_memory"]["amendment"] == next_amendment
    assert ask("这条近况医生回复了吗？", newer).json()["checkin_memory"]["status"] == "recorded"
    assert send(patient, route, {"revision": "2", "question": "我上次报了什么？"}).status_code == 409
    urgent = ask("我上次报了什么？现在突然喘不上气了。").json()
    assert "notice" in urgent and "checkin_memory" not in urgent


def test_patient_current_symptoms_are_not_treated_as_past_report_lookup(team_on_controlled_clock):
    patient, _, _, _, path, *_ = team_on_controlled_clock
    source = "我之前报的合成情况。"
    report(patient, path, "same", source)
    route = path + "/ask-plan"
    for question in ("我近况不太好，一直恶心，应该吃什么药？", "我上次报的近况说一直恶心，该吃什么药？"):
        current = send(patient, route, {"revision": "1", "question": question}).json()
        assert current["report"] == question and "checkin_memory" not in current
    dual = send(patient, route, {
        "revision": "1", "question": "我上次报了什么？今天晚饭后有点恶心。",
    }).json()["replies"]
    assert dual[0]["checkin_memory"]["body"] == source
    assert dual[1]["report"] == "今天晚饭后有点恶心。"


def test_original_and_corrected_report_replies_have_distinct_private_receipts(team_on_controlled_clock, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team_on_controlled_clock
    _, move, _ = cadence
    move(0, 10)
    checkin = report(patient, path, "same", "合成近况。").json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    original_path = path + "/checkins/reply"
    amendment_path = path + "/checkins/amend/action"
    lookup = path + "/checkins/reply-receipt"
    first = {"request_id": uuid4().hex, "checkin": checkin, "body": "已收到合成近况。"}
    assert send(doctor, lookup, {"request_id": first["request_id"]}).json() == {"saved": False}
    original = send(doctor, original_path, first).json()
    assert original["saved"] and original["checkin"] == checkin and original["amendment"] is None
    assert original["at"] and original["request_id"] == first["request_id"] and "body" not in original
    assert send(doctor, original_path, first).json() == original
    wrong = {**first, "body": "另一份合成回复。"}
    assert send(doctor, original_path, wrong).status_code == 409
    lookalike = {**first, "request_id": uuid4().hex}
    assert send(doctor, original_path, lookalike).status_code == 409
    assert send(doctor, lookup, {"request_id": lookalike["request_id"]}).json() == {"saved": False}
    assert send(doctor, original_path, {key: value for key, value in first.items() if key != "request_id"}).is_success

    move(0, 11)
    amendment = amend(patient, path, checkin, "better", "第一次合成更正。").json()["id"]
    assert amendment_action(nurse, path, checkin, amendment, "refer").is_success
    amended = {**first, "request_id": uuid4().hex, "kind": "reply", "amendment": amendment}
    assert send(doctor, amendment_path, {**amended, "request_id": first["request_id"]}).status_code == 409
    assert send(nurse, amendment_path, {**amended, "kind": "review", "body": ""}).status_code == 400
    updated = send(doctor, amendment_path, amended).json()
    assert updated["at"] != original["at"] and updated["amendment"] == amendment

    newer = amend(patient, path, checkin, "same", "第二次合成更正。", previous=amendment).json()["id"]
    assert send(doctor, amendment_path, {**amended, "amendment": newer}).status_code == 409
    assert send(doctor, amendment_path, amended).json() == updated
    assert send(doctor, lookup, {"request_id": first["request_id"]}).json() == original
    assert send(doctor, lookup, {"request_id": amended["request_id"]}).json() == updated
    assert send(patient, lookup, {"request_id": first["request_id"]}).status_code == 403
    assert send(nurse, lookup, {"request_id": first["request_id"]}).status_code == 403

    replacement, other = provision("doctor", "合成交班医生")
    with other:
        assert reassign(terminal, visit, "doctor", replacement).is_success
        assert send(doctor, lookup, {"request_id": first["request_id"]}).status_code == 404
        assert send(other, lookup, {"request_id": first["request_id"]}).json() == {"saved": False}
        assert send(other, original_path, first).status_code == 409
    checkins = patient.get(path + "/checkins").json()["entries"]
    assert checkins[0]["reply"] == first["body"]
    assert checkins[0]["amendments"][1]["reply"] == amended["body"]


def test_unopened_report_replies_outlast_weekly_summary_and_are_version_specific(team_on_controlled_clock, cadence):
    patient, nurse, doctor, terminal, path, visit, _, _ = team_on_controlled_clock
    _, move, scheduler = cadence
    move(0, 10)
    checkin = report(patient, path, "same", "合成旧近况。").json()["id"]
    body = "合成署名回复。"
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    assert send(doctor, path + "/checkins/reply", {"checkin": checkin, "body": body}).is_success
    move(0, 11)
    correction = amend(patient, path, checkin, "better", "合成旧更正。").json()["id"]
    assert amendment_action(nurse, path, checkin, correction, "refer").is_success
    assert amendment_action(doctor, path, checkin, correction, "reply", body).is_success
    unsigned = amend(patient, path, checkin, "same", "没有回复的旧更正。", previous=correction).json()["id"]
    move(8, 10)
    assert [(p["checkin"], p["amendment"]) for p in status(patient, path)["direct_replies"]] == [
        (checkin, correction), (checkin, None),
    ]
    history = patient.get(path + "/checkins").json()
    assert history["counts"] == {} and history["entries"][0]["id"] == checkin
    assert history["entries"][0]["amendments"][1]["reply"] == body
    route = path + "/checkins/reply-open"
    view = {"checkin": checkin, "amendment": correction}
    for client in (nurse, doctor, terminal):
        assert send(client, route, view).status_code == 403
    assert send(patient, route.replace(visit, uuid4().hex), view).status_code == 404
    assert send(patient, route, {**view, "checkin": uuid4().hex}).status_code == 404
    assert send(patient, route, {**view, "amendment": unsigned}).status_code == 404
    assert send(patient, route, view).json() == {"opened": True}
    assert send(patient, route, view).json() == {"opened": True}
    assert status(patient, path)["direct_replies"] == [{"checkin": checkin, "amendment": None, "opened": False}]
    assert "direct_replies" not in status(nurse, path)
    assert send(patient, route, {"checkin": checkin}).json() == {"opened": True}
    assert status(patient, path)["direct_replies"] == []
    history = patient.get(path + "/checkins").json()
    assert history["entries"][0]["reply"] == body
    assert history["entries"][0]["amendments"][1]["reply"] == body
    with scheduler.store.tx() as db:
        assert db.execute(
            "SELECT count(*) FROM followup_checkin_reply_opens WHERE checkin_id=?", (checkin,),
        ).fetchone()[0] == 2


def test_more_than_one_page_of_unopened_report_replies_can_be_read(team_on_controlled_clock, cadence):
    patient, nurse, doctor, _, path, *_ = team_on_controlled_clock
    _, move, _ = cadence
    move(0, 10)
    published = set()
    for number in range(13):
        checkin = report(patient, path, "same", f"第 {number} 条合成近况。").json()["id"]
        published.add(checkin)
        assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
        assert send(doctor, path + "/checkins/reply", {"checkin": checkin, "body": "合成回复。"}).is_success
    pointers = status(patient, path)["direct_replies"]
    assert len(pointers) == 12
    read = set()
    for _ in range(len(published)):
        pointers = status(patient, path)["direct_replies"]
        next_reply = next(pointer for pointer in pointers if not pointer["opened"])
        assert next_reply["checkin"] not in read
        read.add(next_reply["checkin"])
        assert send(patient, path + "/checkins/reply-open", {"checkin": next_reply["checkin"]}).is_success
    assert read == published
    assert all(pointer["opened"] for pointer in status(patient, path)["direct_replies"])


def test_unopened_reply_remains_reachable_in_a_full_checkin_history(team_on_controlled_clock, cadence):
    patient, nurse, doctor, _, path, *_ = team_on_controlled_clock
    _, move, _ = cadence
    move(0, 10)
    old = report(patient, path, "same", "第一天的合成近况。").json()["id"]
    reply = "第一天的合成署名回复。"
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": old}).is_success
    assert send(doctor, path + "/checkins/reply", {"checkin": old, "body": reply}).is_success
    move(2, 10)
    for number in range(119):
        assert report(patient, path, "same", f"第三天的第 {number + 1} 条合成近况。").is_success
    move(8, 10)
    history = patient.get(path + "/checkins").json()
    assert history["counts"] == {"same": 119}
    assert history["cadence"]["direct_replies"] == [{"checkin": old, "amendment": None, "opened": False}]
    assert len(history["entries"]) == 120
    assert history["entries"][-1]["id"] == old
    assert history["entries"][-1]["reply"] == reply


@pytest.mark.parametrize("amended", [False, True], ids=["original", "amended"])
@pytest.mark.parametrize("close_first", [False, True], ids=["signed-before-close", "closed-before-sign"])
def test_doctor_can_close_an_unknown_reply_without_erasing_an_existing_signature(team, amended, close_first):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    checkin = report(patient, path, "same", "合成近况。").json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    amendment = ""
    original = {"checkin": checkin, "body": "合成待核对医生回复。", "request_id": uuid4().hex}
    reply_path = path + "/checkins/reply"
    if amended:
        amendment = amend(patient, path, checkin, "better", "合成患者更新。").json()["id"]
        assert amendment_action(nurse, path, checkin, amendment, "refer").is_success
        original.update(kind="reply", amendment=amendment)
        reply_path = path + "/checkins/amend/action"
    receipt_path = path + "/checkins/reply-receipt"
    lookup = {"request_id": original["request_id"]}
    finish = {**lookup, "action": "close", "checkin": checkin, "amendment": amendment}
    if close_first:
        assert send(doctor, receipt_path, lookup).json() == {"saved": False}
        assert send(doctor, receipt_path, finish).json() == {"saved": False, "closed": True}
        assert send(doctor, receipt_path, finish).json() == {"saved": False, "closed": True}
        assert send(doctor, receipt_path, lookup).json() == {"saved": False, "closed": True}
        assert send(doctor, reply_path, original).status_code == 409
        fresh = send(doctor, reply_path, {**original, "request_id": uuid4().hex})
        assert fresh.is_success and fresh.json()["saved"]
    else:
        saved = send(doctor, reply_path, original).json()
        assert saved["saved"]
        assert send(doctor, receipt_path, finish).json() == saved
        assert send(doctor, receipt_path, lookup).json() == saved

    backup, successor = provision("doctor", "合成回复接班医生")
    with successor:
        assert reassign(terminal, visit, "doctor", backup).is_success
        assert send(doctor, receipt_path, finish).status_code == 404
        assert send(successor, receipt_path, lookup).json() == {"saved": False}
        if not close_first:
            assert send(successor, receipt_path, finish).status_code == 409
    entry = patient.get(path + "/checkins").json()["entries"][0]
    assert (entry["amendments"][0]["reply"] if amended else entry["reply"]) == original["body"]


def test_same_identifier_signed_by_another_doctor_does_not_hide_own_closed_reply(team):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    checkin = report(patient, path, "same", "合成交接近况。").json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    own = doctor.get("/api/visits").json()["actor"]["id"]
    lookup = {"request_id": uuid4().hex}
    receipt_path = path + "/checkins/reply-receipt"
    finish = {**lookup, "action": "close", "checkin": checkin, "amendment": ""}
    closed = {"saved": False, "closed": True}
    assert send(doctor, receipt_path, finish).json() == closed
    replacement, successor = provision("doctor", "合成接班医生")
    with successor:
        assert reassign(terminal, visit, "doctor", replacement).is_success
        body = "合成接班医生签发的不同回复。"
        assert send(successor, path + "/checkins/reply", {**lookup, "checkin": checkin, "body": body}).is_success
        assert reassign(terminal, visit, "doctor", own).is_success
    assert send(doctor, receipt_path, lookup).json() == closed
    assert send(doctor, receipt_path, finish).json() == closed
    assert patient.get(path + "/checkins").json()["entries"][0]["reply"] == body


def test_trend_reply_draft_changes_when_a_later_report_joins_the_review(team_on_controlled_clock, cadence):
    patient, _, doctor, _, path, *_ = team_on_controlled_clock
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    days = []
    for day in range(2):
        days.append(move(day, 10).date().isoformat())
        assert report(patient, path, "worse", "用于拟稿核对的合成近况。").is_success
    task = next(row for row in status(doctor, path)["tasks"] if row["kind"] == "trend")
    draft_path = path + "/cadence/reply-draft"
    request = {"revision": "1", "task": task["id"], "basis": task["basis"]}
    original = send(doctor, draft_path, request).json()
    assert original["source"]["days"] == days
    assert status(patient, path)["replies"] == []
    days.append(move(2, 10).date().isoformat())
    assert report(patient, path, "worse", "合成第三天近况。").is_success
    assert send(doctor, draft_path, request).status_code == 409
    task = next(row for row in status(doctor, path)["tasks"] if row["kind"] == "trend")
    request["basis"] = task["basis"]
    updated = send(doctor, draft_path, request).json()
    assert updated["source"]["days"] == days
    payload = {"task": task["id"], "outcome": "reviewed", "request_id": uuid4().hex,
               "basis": task["basis"], "message": updated["text"], "draft_basis": original["basis"]}
    action_path = path + "/cadence/action"
    assert send(doctor, action_path, payload).json()["code"] == "reply_draft_changed"
    assert status(patient, path)["replies"] == []
    payload["draft_basis"] = updated["basis"]
    assert send(doctor, action_path, payload).is_success
    assert send(doctor, action_path, payload).is_success
    assert [reply["message"] for reply in status(patient, path)["replies"]] == [payload["message"]]


def test_nurse_detail_orders_unreviewed_reports_before_review_history(team_on_controlled_clock, cadence):
    patient, nurse, _, _, path, *_ = team_on_controlled_clock
    _, move, _ = cadence
    move(0, 10)
    routine = report(patient, path, "same", "上午待核对的合成近况。").json()["id"]
    move(0, 11)
    worse = report(patient, path, "worse", "合成患者自报变差。").json()["id"]
    move(0, 12)
    reviewed = report(patient, path, "same", "中午已核对的合成近况。").json()["id"]
    assert nurse_checkin_action(nurse, path, "review", {"checkin": reviewed}).is_success
    staff_entries = nurse.get(path + "/checkins").json()["entries"]
    assert [entry["id"] for entry in staff_entries] == [worse, routine, reviewed]
    patient_entries = patient.get(path + "/checkins").json()["entries"]
    assert [entry["id"] for entry in patient_entries] == [reviewed, worse, routine]


def test_terminal_conditional_reads_follow_clock_and_worker_state(team_on_controlled_clock, cadence):
    patient, nurse, doctor, terminal, path, visit, *_ = team_on_controlled_clock
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", {**fields, "ends": fields["starts"]}).is_success
    day = move(0, 17).date().isoformat()
    task = status(nurse, path)["tasks"][0]
    assert act(nurse, path, task, "no_answer").is_success
    assert book(nurse, path, status(nurse, path)["tasks"][0], day + "T18:00").is_success
    move(0, 17, 58)

    def read(tag=None):
        return terminal.get("/api/terminal", headers={"If-None-Match": tag} if tag else {})

    planned = read()
    before = planned.headers["etag"]
    assert planned.json()["visits"][0]["id"] == visit
    assert planned.json()["visits"][0]["callback_planned"] == 1
    assert planned.json()["cadence_health"]["stalled"] is False

    heartbeat = move(0, 17, 59)
    same = read('"other", ' + before.removeprefix("W/"))
    assert same.status_code == 304 and same.content == b""
    assert same.headers["etag"] == before and same.headers["cache-control"] == "no-store"
    assert read().json()["cadence_health"]["last_tick"] == stamp(heartbeat)

    move(0, 18, 0, tick=False)
    due = read(before)
    assert due.status_code == 200 and due.headers["etag"] != before
    assert due.json()["visits"][0]["callback_planned"] == 0
    assert due.json()["cadence_health"]["stalled"] is False

    move(0, 18, 2, tick=False)
    stalled = read(due.headers["etag"])
    assert stalled.status_code == 200
    assert stalled.json()["cadence_health"] == {"last_tick": stamp(heartbeat), "stalled": True}
    assert read(stalled.headers["etag"]).status_code == 304

    scheduler_last_tick = stamp(move(0, 18, 3, tick=False))
    scheduler.tick()
    recovered = read(stalled.headers["etag"])
    assert recovered.status_code == 200
    assert recovered.json()["cadence_health"] == {"last_tick": scheduler_last_tick, "stalled": False}

    assert patient.get(path).is_success
    assert send(patient, path + "/action", change("ask", "合成复诊问题。")).is_success
    move(1, 18, 3)
    on_time = read()
    assert on_time.json()["visits"][0]["overdue"] is False
    move(1, 18, 4, tick=False)
    overdue = read(on_time.headers["etag"])
    assert overdue.status_code == 200 and overdue.json()["visits"][0]["overdue"] is True
    assert overdue.json()["cadence_health"]["stalled"] is False

    move(4, 23, 59)
    last_day = read()
    assert not last_day.json()["visits"][0]["stopped"]
    move(5, 0, 0, tick=False)
    expired = read(last_day.headers["etag"])
    assert expired.status_code == 200 and expired.json()["visits"][0]["stopped"]
    assert expired.json()["cadence_health"]["stalled"] is False


def status(client, path):
    response = client.get(path + "/cadence")
    assert response.is_success
    return response.json()


def test_report_retry_matches_original_day_schedule_and_route_before_new_write_checks(team, cadence):
    patient, _, doctor, terminal, path, visit, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    state = status(patient, path)
    body = {"revision": "1", "schedule": str(state["schedule"]["id"]), "day": state["today"]["day"],
            "trend": "worse", "body": "合成签到的原话。", "request_id": uuid4().hex}
    result = send(patient, path + "/cadence/report", body)
    assert result.status_code == 201

    move(1, 10)
    next_day = status(patient, path)["today"]["day"]
    for different in ({**body, "day": next_day}, {**body, "schedule": str(int(body["schedule"]) + 1)}):
        assert send(patient, path + "/cadence/report", different).status_code == 409
    ordinary = {key: body[key] for key in ("revision", "trend", "body", "request_id")}
    assert send(patient, path + "/checkins", ordinary).status_code == 409
    assert send(patient, path + "/cadence/report", body).json() == result.json()
    assert status(patient, path)["today"]["stage"] == "due"
    assert not [task for task in status(doctor, path)["tasks"] if task["kind"] == "trend"]

    owner = staffing(terminal, visit)["nurse_id"]
    assert send(terminal, "/api/terminal/revoke", {"account": owner}).is_success
    assert send(patient, path + "/cadence/report", body).json() == result.json()
    assert send(doctor, path + "/cancel", {"revision": "1"}).is_success
    assert send(patient, path + "/cadence/report", body).json() == result.json()
    assert send(patient, path + "/cadence/report", {**body, "request_id": uuid4().hex}).status_code == 409
    assert [entry["id"] for entry in patient.get(path + "/checkins").json()["entries"]] == [result.json()["id"]]


def test_patient_cadence_reads_current_reception_without_changing_the_signed_slot(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, _ = cadence
    assert patient.get(path).is_success
    assert send(doctor, path + "/cadence", fields).is_success
    move(0, 10)
    original = status(patient, path)
    assert original["reception"]["available"] and original["today"]["stage"] == "due"
    owner = staffing(terminal, visit)["nurse_id"]
    assert send(terminal, "/api/terminal/scope", {"account": owner, "subject": "TEST-A", "label": ""}).is_success
    paused = status(patient, path)
    assert paused["today"] == original["today"]
    assert not paused["reception"]["active"] and not paused["reception"]["available"]
    assert patient.get(path + "/checkins").json()["cadence"]["reception"] == paused["reception"]
    response = respond(patient, path, paused, "same")
    assert response.status_code == 409 and response.json()["code"] == "followup_unavailable"
    assert "reception" not in status(doctor, path)
    successor_id, successor = provision("nurse", "合成恢复护士")
    with successor:
        assert reassign(terminal, visit, "nurse", successor_id).is_success
        restored = status(patient, path)
        assert restored["today"] == original["today"]
        assert restored["reception"]["available"] and restored["reception"]["coordinator"] == "合成恢复护士"
        assert nurse.get(path + "/cadence").status_code == 404
        assert respond(patient, path, restored, "same").is_success
        assert len(successor.get(path + "/checkins").json()["entries"]) == 1


def report(patient, path, trend, body="合成近况"):
    return send(patient, path + "/checkins", {
        "revision": "1", "trend": trend, "body": body, "request_id": uuid4().hex,
    })


def respond(patient, path, state, trend, body="", request_id=None):
    return send(patient, path + "/cadence/report", {
        "revision": "1", "trend": trend, "body": body, "request_id": request_id or uuid4().hex,
        "schedule": str(state["schedule"]["id"]), "day": state["today"]["day"],
    })


def act(client, path, task, outcome, request_id=None, message="", *, disposition=""):
    return send(client, path + "/cadence/action", {
        "task": task["id"], "outcome": outcome, "request_id": request_id or uuid4().hex, "message": message,
        "basis": task.get("basis", ""), **({"disposition": disposition} if disposition else {}),
    })


def book(client, path, task, when, request_id=None):
    return send(client, path + "/cadence/callback", {
        "task": task["id"], "time": when, "request_id": request_id or uuid4().hex, "basis": task["basis"],
    })


def amend(client, path, checkin, trend, body, *, previous="", request_id=None):
    return send(client, path + "/checkins/amend", {
        "checkin": checkin, "previous": previous, "trend": trend, "body": body, "request_id": request_id or uuid4().hex,
    })


def test_separate_reports_stay_readable_without_resolving_a_missed_checkin_or_entering_a_resigned_plan(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    move(0, 10)
    assert respond(patient, path, status(patient, path), "worse").is_success
    move(1, 17)
    initial = status(patient, path)
    assert initial["today"]["stage"] == "overdue"
    form = {"revision": "1", "trend": "worse", "body": "从过期草稿保留的合成近况。",
            "request_id": uuid4().hex, "prepared_day": fields["starts"]}
    assert send(patient, path + "/checkins", form).status_code == 409
    assert status(patient, path)["today"]["stage"] == "overdue"
    form["separate"] = "1"
    stored = send(patient, path + "/checkins", form)
    assert stored.status_code == 201 and send(patient, path + "/checkins", form).json() == stored.json()
    assert send(patient, path + "/checkins", {key: value for key, value in form.items() if key != "separate"}).status_code == 409
    assert status(patient, path)["today"]["stage"] == "overdue"
    assert status(nurse, path)["tasks"][0]["closed_at"] is None
    assert not [task for task in status(doctor, path)["tasks"] if task["kind"] == "trend"]
    entry = nurse.get(path + "/checkins").json()["entries"][0]
    assert entry["separate"] == 1 and entry["draft_day"] == fields["starts"]
    assert send(doctor, path + "/cadence", {
        **fields, "schedule": str(initial["schedule"]["id"]), "starts": initial["today"]["day"], "cutoff": "18:00",
    }).is_success
    assert status(patient, path)["today"]["stage"] == "overdue"
    assert status(nurse, path)["tasks"][0]["closed_at"] is None


def amendment_action(client, path, checkin, amendment, kind, body=""):
    fields = {"checkin": checkin, "amendment": amendment, "kind": kind, "body": body}
    if kind != "reply":
        return nurse_checkin_action(client, path, "amend/action", fields)
    return send(client, path + "/checkins/amend/action", fields)


def pause_patient(client, path, schedule, through, request_id=None):
    return send(client, path + "/cadence/patient-pause", {
        "schedule": str(schedule["id"]), "through": through, "request_id": request_id or uuid4().hex,
    })


def resume_patient(client, path, pause, request_id=None):
    return send(client, path + "/cadence/patient-resume", {
        "pause": pause["id"], "request_id": request_id or uuid4().hex,
    })


def test_scheduled_prompt_once_and_same_day_late_report_closes_callback(team, cadence):
    patient, nurse, doctor, terminal, path, *_ = team
    fields, move, scheduler = cadence
    assert status(patient, path)["schedule"] is None
    assert send(nurse, path + "/cadence", fields).status_code == 403
    assert send(doctor, path + "/cadence", {**fields, "reminder": "08:59"}).status_code == 400
    assert send(doctor, path + "/cadence", fields).is_success
    assert send(doctor, path + "/cadence", fields).status_code == 409
    assert patient.get(path).is_success
    move(0, 8, 59)
    assert status(patient, path)["today"]["stage"] == "upcoming"
    move(0, 9)
    assert status(patient, path)["today"]["stage"] == "due"
    move(0, 12)
    scheduler.tick()
    assert status(patient, path)["today"]["stage"] == "reminded"
    move(0, 17)
    scheduler.tick()
    patient_state = status(patient, path)
    assert patient_state["today"]["stage"] == "overdue" and "tasks" not in patient_state
    tasks = status(nurse, path)["tasks"]
    assert len(tasks) == 1 and tasks[0]["reason"] == "missed"
    assert terminal.get("/api/terminal").json()["visits"][0]["contact_due"] == 1
    assert terminal.get(path + "/cadence").status_code == 403
    assert act(doctor, path, tasks[0], "contacted").status_code == 403
    key = uuid4().hex
    assert act(nurse, path, tasks[0], "no_answer", key).is_success
    assert act(nurse, path, tasks[0], "no_answer", key).is_success
    assert status(nurse, path)["tasks"][0]["last_attempt"]
    assert not status(nurse, path)["tasks"][0]["closed_at"]
    before_close = status(nurse, path)["tasks"][0]
    assert book(nurse, path, before_close, fields["starts"] + "T19:00").is_success
    move(0, 18)
    assert report(patient, path, "same", "这是当天补填的合成近况。").is_success
    assert status(patient, path)["today"]["stage"] == "answered"
    closed = status(nurse, path)["tasks"][0]
    assert closed["outcome"] == "reported" and closed["closed_at"] != closed["last_attempt"]
    assert closed["last_attempt_outcome"] == "no_answer" and closed["attempt_count"] == 1
    assert not closed["callback_planned"] and closed["next_callback"] is None and len(closed["bookings"]) == 1
    assert terminal.get("/api/terminal").json()["visits"][0]["contact_due"] == 0


def test_no_login_and_outage_catchup_create_one_attributed_contact_task(team, cadence):
    patient, nurse, doctor, terminal, path, *_ = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    now = move(1, 19, tick=False)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(scheduler.tick, [now] * 4))
    tasks = status(nurse, path)["tasks"]
    assert len(tasks) == 1
    assert (tasks[0]["missing"], tasks[0]["reason"]) == (2, "unopened")
    assert terminal.get("/api/terminal").json()["visits"][0]["contact_due"] == 1
    assert patient.get(path).is_success
    assert report(patient, path, "better").is_success
    tasks = status(nurse, path)["tasks"]
    assert tasks[0]["missing"] == 1 and not tasks[0]["closed_at"]
    assert tasks[0]["last_day"] == fields["starts"]
    assert act(nurse, path, tasks[0], "contacted").is_success
    assert status(nurse, path)["tasks"][0]["closed_at"]


def test_server_lifespan_resumes_durable_work_without_a_patient_page_request(team, cadence, tmp_path):
    _, _, doctor, terminal, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    move(1, 19, tick=False)
    before = terminal.get("/api/terminal").json()
    assert before["cadence_health"]["stalled"] and before["visits"][0]["contact_due"] == 0
    with TestClient(create_pilot_app(tmp_path / "team.sqlite", origin=ORIGIN), base_url=ORIGIN):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            current = terminal.get("/api/terminal").json()
            if current["visits"][0]["contact_due"]:
                break
            time.sleep(0.01)
        assert current["visits"][0]["contact_due"] == 1
        assert not current["cadence_health"]["stalled"]


def test_nurse_can_plan_a_callback_and_transfer_it_without_losing_original_work(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    started = stamp(move(0, 17))
    task = status(nurse, path)["tasks"][0]
    assert status(patient, path)["callback"] == {"state": "pending"}
    scheduled = {
        "task": task["id"], "time": fields["starts"] + "T18:00", "request_id": uuid4().hex, "basis": task["basis"],
    }
    assert send(nurse, path + "/cadence/callback", scheduled).status_code == 409
    assert act(nurse, path, task, "no_answer").is_success
    assert status(patient, path)["callback"] == {"state": "attempted", "at": started}
    scheduled["basis"] = status(nurse, path)["tasks"][0]["basis"]
    assert send(doctor, path + "/cadence/callback", scheduled).status_code == 403
    assert send(nurse, path + "/cadence/callback", {**scheduled, "time": fields["starts"] + "T16:59"}).status_code == 400
    assert send(nurse, path + "/cadence/callback", {**scheduled, "time": "0001-01-01T00:00"}).status_code == 400
    assert send(nurse, path + "/cadence/callback", scheduled).is_success
    assert send(nurse, path + "/cadence/callback", scheduled).is_success
    planned = terminal.get("/api/terminal").json()["visits"][0]
    assert planned["callback_planned"] == 1 and planned["callback_at"]
    assert status(patient, path)["callback"] == {"state": "planned", "at": planned["callback_at"]}
    other_id, other = provision("nurse", "合成接班护士")
    with other:
        assert reassign(terminal, visit, "nurse", other_id).is_success
        assert nurse.get(path + "/cadence").status_code == 404
        assigned = status(other, path)["tasks"][0]
        assert assigned["id"] == task["id"] and assigned["outcome"] == "no_answer" and assigned["callback_planned"]
        patient_state = status(patient, path)
        assert patient_state["callback"] == {"state": "planned", "at": assigned["next_callback"]}
        assert "callback" not in status(other, path)
        move(0, 17, 50)
        assert act(other, path, assigned, "no_answer", disposition="keep").is_success
        early = status(other, path)["tasks"][0]
        assert early["callback_planned"] and early["next_callback"] == assigned["next_callback"]
        callback_time = stamp(move(0, 18))
        due = terminal.get("/api/terminal").json()["visits"][0]
        nurse_row = other.get("/api/visits").json()["visits"][0]
        assert due["callback_planned"] == nurse_row["callback_planned"] == 0
        assert due["callback_at"] == nurse_row["callback_at"] == assigned["next_callback"]
        assert status(patient, path)["callback"] == {"state": "due", "at": assigned["next_callback"]}
        assert act(other, path, early, "no_answer", disposition="due").is_success
        attempted = status(other, path)["tasks"][0]
        assert not attempted["callback_planned"] and attempted["next_callback"] is None
        assert attempted["last_attempt_by"] == "合成接班护士"
        assert attempted["attempt_count"] == 3 and len(attempted["bookings"]) == 1
        consumed = terminal.get("/api/terminal").json()["visits"][0]
        assert consumed["callback_planned"] == 0 and consumed["callback_at"] is None
        assert "tasks" not in status(patient, path)
        assert status(patient, path)["callback"] == {"state": "attempted", "at": callback_time}
        patient_row = patient.get("/api/visits").json()["visits"][0]
        assert not {"callback_at", "callback_planned", "contact_due"} & patient_row.keys()
        assert act(other, path, attempted, "contacted").is_success
        assert status(patient, path)["callback"] is None


def test_callback_staff_note_remains_with_exact_attempt_and_authorized_team(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    recorded_at = stamp(move(0, 17))
    task = status(nurse, path)["tasks"][0]
    action = path + "/cadence/action"
    note = "合成交班记录。患者白天上班，晚班方便联系。"
    attempt = {"task": task["id"], "basis": task["basis"], "message": "", "outcome": "reached",
               "staff_note": note, "request_id": uuid4().hex}
    for other in (patient, doctor, terminal):
        assert send(other, action, attempt).status_code == 403
    assert send(nurse, action, {**attempt, "message": note}).status_code == 400
    assert send(nurse, action, attempt).json() == {"saved": True}
    assert send(nurse, action, attempt).json() == {"saved": True}
    assert send(nurse, action, {**attempt, "staff_note": "另一行合成文字。"}).status_code == 409

    read = {"task": task["id"], "operation": "attempt", "request_id": attempt["request_id"]}
    assert send(nurse, path + "/cadence/contact-receipt", read).json() == {"saved": True, "at": recorded_at}
    assert "staff_note" not in send(nurse, path + "/cadence/contact-receipt", read).text
    current = status(nurse, path)["tasks"][0]
    assert current["attempt_count"] == 1 and current["attempts"][0]["staff_note"] == note
    assert current["latest_staff_note"]["text"] == note
    assert status(doctor, path)["tasks"][0]["latest_staff_note"] == current["latest_staff_note"]

    prior_closed = {**read, "request_id": uuid4().hex}
    assert send(nurse, path + "/cadence/contact-receipt", {**prior_closed, "action": "finish"}).json()["finished"]
    delayed = send(nurse, action, {**attempt, "basis": current["basis"], "request_id": prior_closed["request_id"]})
    assert delayed.status_code == 409 and delayed.json()["code"] == "contact_request_closed"
    assert status(nurse, path)["tasks"][0] == current

    move(0, 17, 20)
    assert act(nurse, path, current, "no_answer").is_success
    successor_id, successor = provision("nurse", "合成接班护士")
    with successor:
        assert reassign(terminal, visit, "nurse", successor_id).is_success
        assert nurse.get(path + "/cadence").status_code == 404
        later = status(successor, path)["tasks"][0]
        assert later["id"] == task["id"] and later["attempt_count"] == 2
        assert later["latest_staff_note"]["text"] == note and "staff_note" not in later["attempts"][0]
    for response in (patient.get(path), patient.get(path + "/cadence"), patient.get(path + "/checkins"),
                     terminal.get("/api/terminal")):
        assert note not in response.text and "staff_note" not in response.text
    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_cadence_contact_notes").fetchone()[0] == 1


def test_reached_patient_can_keep_followup_pending_through_late_report_and_handoff(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    opened = status(nurse, path)["tasks"][0]
    assert act(nurse, path, opened, "no_answer").is_success
    assert book(nurse, path, status(nurse, path)["tasks"][0], fields["starts"] + "T18:00").is_success

    move(0, 17, 30)
    old = status(nurse, path)["tasks"][0]
    request_id = uuid4().hex
    assert act(nurse, path, old, "reached", request_id=request_id).is_success
    assert act(nurse, path, old, "reached", request_id=request_id).is_success
    reached = status(nurse, path)["tasks"][0]
    assert reached["id"] == opened["id"] and reached["closed_at"] is None
    assert reached["outcome"] == "reached" and reached["next_callback"] is None
    assert reached["attempt_count"] == 2 and len(reached["bookings"]) == 1
    assert status(patient, path)["callback"]["state"] == "reached"
    assert staffing(terminal, visit)["contact_due"] == 1
    assert act(nurse, path, old, "contacted").status_code == 409
    move(0, 17, 35)
    assert act(nurse, path, reached, "no_answer").is_success
    after_early_attempt = status(nurse, path)["tasks"][0]
    assert after_early_attempt["next_callback"] is None

    replacement, successor = provision("nurse", "合成续谈接班护士")
    with successor:
        assert reassign(terminal, visit, "nurse", replacement).is_success
        assert nurse.get(path + "/cadence").status_code == 404
        current = status(successor, path)["tasks"][0]
        assert current["id"] == reached["id"] and current["outcome"] == "no_answer"
        assert any(attempt["outcome"] == "reached" for attempt in current["attempts"])
        assert book(successor, path, current, fields["starts"] + "T19:00").is_success
        booked = status(successor, path)["tasks"][0]
        assert status(patient, path)["callback"] == {"state": "planned", "at": booked["next_callback"]}
        move(0, 18)
        assert act(successor, path, booked, "no_answer", disposition="keep").is_success
        assert report(patient, path, "same", "患者在后续电话前补填。").is_success
        current = status(successor, path)["tasks"][0]
        assert current["missing"] == 0 and current["matched_reports"] == 1 and current["closed_at"] is None
        assert current["next_callback"] == booked["next_callback"]
        assert status(patient, path)["today"]["stage"] == "answered"
        assert status(patient, path)["callback"]["state"] == "planned"
        assert staffing(terminal, visit)["contact_due"] == 1
        assert act(successor, path, current, "contacted").is_success
        assert status(patient, path)["callback"] is None
        assert status(successor, path)["tasks"][0]["closed_at"]
        assert staffing(terminal, visit)["contact_due"] == 0


def test_reached_without_booking_updates_terminal_and_receiving_nurse_queue(team_on_controlled_clock, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team_on_controlled_clock
    fields, move, _ = cadence
    move(0, 8)
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    first = status(nurse, path)["tasks"][0]

    def row(client):
        return next(item for item in client.get("/api/visits").json()["visits"] if item["id"] == visit)

    before = terminal.get("/api/terminal")
    assert row(nurse).get("callback_needs_booking", False) == 0
    assert act(nurse, path, first, "reached").is_success
    changed = terminal.get("/api/terminal", headers={"If-None-Match": before.headers["etag"]})
    assert changed.status_code == 200
    queue_item = next(item for item in changed.json()["visits"] if item["id"] == visit)
    assert queue_item["contact_due"] == 1 and queue_item["callback_needs_booking"] == 1
    assert queue_item["callback_at"] is None and queue_item["callback_planned"] == 0
    assert row(nurse)["callback_needs_booking"] == 1
    assert all("callback_needs_booking" not in row(client) for client in (patient, doctor))
    assert terminal.get("/api/terminal", headers={"If-None-Match": changed.headers["etag"]}).status_code == 304

    replacement, successor = provision("nurse", "合成接班护士")
    with successor:
        assert reassign(terminal, visit, "nurse", replacement).is_success
        assert not any(item["id"] == visit for item in nurse.get("/api/visits").json()["visits"])
        assert row(successor)["callback_needs_booking"] == 1
        reached = status(successor, path)["tasks"][0]
        assert reached["id"] == first["id"] and reached["last_attempt_outcome"] == "reached"
        assert book(successor, path, reached, fields["starts"] + "T19:00").is_success
        scheduled = row(successor)
        assert scheduled["callback_needs_booking"] == 0 and scheduled["callback_planned"] == 1
        assert staffing(terminal, visit)["callback_needs_booking"] == 0
        move(0, 19)
        due = row(successor)
        assert due["callback_needs_booking"] == 0 and due["callback_planned"] == 0 and due["callback_at"]
        assert staffing(terminal, visit)["callback_planned"] == 0


def test_patient_callback_waits_for_scoped_nurse_handoff_without_losing_booking(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, source = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    task = status(nurse, path)["tasks"][0]
    assert act(nurse, path, task, "no_answer").is_success
    task = status(nurse, path)["tasks"][0]
    assert book(nurse, path, task, fields["starts"] + "T18:00").is_success
    booked = status(nurse, path)["tasks"][0]
    when = booked["next_callback"]
    assert status(patient, path)["callback"] == {"state": "planned", "at": when}

    next_id, successor = provision("nurse", "合成接班护士")
    with successor:
        owner = staffing(terminal, visit)["nurse_id"]
        for account in (owner, next_id):
            assert send(terminal, "/api/terminal/scope", {"account": account, "subject": "TEST-A", "label": ""}).is_success
        assert send(terminal, "/api/terminal/scope", {"account": next_id, "subject": "TEST-B", "label": "另一位合成患者"}).is_success
        assert nurse.get(path + "/cadence").status_code == 404
        assert status(patient, path)["callback"] == {"state": "handoff", "at": when}
        assert patient.get(path + "/checkins").json()["cadence"]["callback"] == {"state": "handoff", "at": when}
        operations = staffing(terminal, visit)
        assert operations["doctor_available"] and not operations["nurse_available"]
        assert operations["callback_at"] == when and operations["owner_unavailable"]
        assert operations["eligible_owner_ids"] == [operations["doctor_id"]]
        assert reassign(terminal, visit, "nurse", next_id).status_code == 404

        move(0, 18)
        assert status(patient, path)["callback"] == {"state": "handoff", "at": when}
        assert send(terminal, "/api/terminal/scope", {"account": next_id, "subject": "TEST-A", "label": "合成患者"}).is_success
        assert next_id in staffing(terminal, visit)["eligible_owner_ids"]
        assert reassign(terminal, visit, "nurse", next_id).is_success
        source["available"] = False
        assert send(doctor, path + "/cancel", {"revision": "1"}).is_success
        recovered = status(patient, path)
        assert recovered["reception"]["active"] and recovered["reception"]["stopped"]
        assert recovered["callback"] == {"state": "due", "at": when}
        current = status(successor, path)["tasks"][0]
        assert current["id"] == booked["id"] and current["bookings"] == booked["bookings"]
        assert act(successor, path, current, "contacted").is_success
        assert status(patient, path)["callback"] is None


def test_late_receipt_of_an_early_attempt_preserves_the_booked_callback_across_handoff(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    task = status(nurse, path)["tasks"][0]
    initial_request = uuid4().hex
    assert act(nurse, path, task, "no_answer", request_id=initial_request).is_success
    current = status(nurse, path)["tasks"][0]
    assert book(nurse, path, current, fields["starts"] + "T18:00").is_success
    move(0, 17, 55)
    current = status(nurse, path)["tasks"][0]
    when = current["next_callback"]
    payload = {"task": task["id"], "outcome": "no_answer", "message": "", "request_id": uuid4().hex,
               "basis": current["basis"], "disposition": "keep"}
    assert send(nurse, path + "/cadence/action", {**payload, "disposition": "due"}).status_code == 409

    received = stamp(move(0, 18, 3, tick=False))
    endpoint = path + "/cadence/action"
    assert act(nurse, path, task, "no_answer", request_id=initial_request).is_success
    assert send(nurse, endpoint, {key: value for key, value in payload.items() if key != "disposition"}).status_code == 409
    assert status(nurse, path)["tasks"][0]["attempt_count"] == 1
    assert send(nurse, endpoint, payload).is_success
    assert send(nurse, endpoint, payload).is_success
    assert send(nurse, endpoint, {**payload, "disposition": "due"}).status_code == 409
    assert status(patient, path)["callback"] == {"state": "due", "at": when}
    assert staffing(terminal, visit)["callback_at"] == when
    other_id, other = provision("nurse", "合成接班护士")
    with other:
        assert reassign(terminal, visit, "nurse", other_id).is_success
        pending = status(other, path)["tasks"][0]
        assert pending["id"] == task["id"] and pending["next_callback"] == when
        assert pending["attempts"][0]["disposition"] == "keep" and pending["last_attempt"] == received
        assert send(other, endpoint, {**payload, "request_id": uuid4().hex, "basis": pending["basis"],
                                      "disposition": "due"}).is_success
        assert status(other, path)["tasks"][0]["next_callback"] is None
        assert staffing(terminal, visit)["callback_at"] is None
        assert status(patient, path)["callback"] == {"state": "attempted", "at": received}


def test_contact_receipt_confirms_only_own_request_after_patient_completes(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    at = stamp(move(0, 17))
    task = status(nurse, path)["tasks"][0]
    attempt = uuid4().hex
    assert act(nurse, path, task, "no_answer", request_id=attempt).is_success
    task = status(nurse, path)["tasks"][0]
    booking = uuid4().hex
    slot = fields["starts"] + "T18:00"
    assert book(nurse, path, task, slot, request_id=booking).is_success

    route = path + "/cadence/contact-receipt"
    original = {"task": task["id"], "request_id": attempt, "operation": "attempt"}
    planned = {**original, "request_id": booking, "operation": "booking"}
    for client in (patient, doctor, terminal):
        assert send(client, route, original).status_code == 403
    assert send(nurse, route, {**original, "task": uuid4().hex}).status_code == 404
    assert send(nurse, route, {**original, "operation": "booking"}).json() == {"saved": False}
    assert send(nurse, route, {**original, "request_id": uuid4().hex}).json() == {"saved": False}
    assert send(nurse, route, {**planned, "request_id": uuid4().hex}).json() == {"saved": False}
    response = send(nurse, route, original)
    assert response.json() == {"saved": True, "at": at} and response.headers["cache-control"] == "no-store"

    move(0, 17, 20)
    report_id = report(patient, path, "same", "患者补填的合成近况。").json()["id"]
    assert status(patient, path)["today"]["stage"] == "answered"
    task = status(nurse, path)["tasks"][0]
    assert task["outcome"] == "reported" and task["closed_at"] != at and task["last_attempt"] == at
    assert task["attempt_count"] == 1 and len(task["bookings"]) == 1
    assert task["next_callback"] is None
    assert send(nurse, route, planned).json() == {"saved": True, "at": at}
    assert send(nurse, route, original).json() == {"saved": True, "at": at}
    entry = next(item for item in patient.get(path + "/checkins").json()["entries"] if item["id"] == report_id)
    assert not entry["reviewed_at"]
    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_cadence_actions WHERE task_id=?", (task["id"],)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM followup_cadence_callbacks WHERE task_id=?", (task["id"],)).fetchone()[0] == 1

    new_id, successor = provision("nurse", "合成回执接班护士")
    with successor:
        assert reassign(terminal, visit, "nurse", new_id).is_success
        assert send(nurse, route, original).status_code == 404
        for receipt in (planned, original):
            assert send(successor, route, receipt).json() == {"saved": False}


@pytest.mark.parametrize("operation", ["attempt", "booking"])
@pytest.mark.parametrize("finished_first", [True, False], ids=["finish-first", "write-first"])
def test_callback_receipt_finishes_only_the_exact_request(team, cadence, operation, finished_first):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    at = stamp(move(0, 17))
    task = status(nurse, path)["tasks"][0]
    if operation == "booking":
        assert act(nurse, path, task, "no_answer").is_success
        task = status(nurse, path)["tasks"][0]
    receipt = path + "/cadence/contact-receipt"
    request = uuid4().hex
    lookup = {"task": task["id"], "request_id": request, "operation": operation}
    finish = {**lookup, "action": "finish"}
    before = status(nurse, path)["tasks"][0]

    def submit(client, current, request_id):
        if operation == "attempt":
            return act(client, path, current, "reached", request_id=request_id)
        return book(client, path, current, fields["starts"] + "T18:00", request_id=request_id)

    for other in (patient, doctor, terminal):
        assert send(other, receipt, finish).status_code == 403
    assert send(nurse, receipt, {**finish, "task": uuid4().hex}).status_code == 404
    assert send(nurse, receipt, {**finish, "action": "invalid"}).status_code == 400
    assert send(nurse, receipt, lookup).json() == {"saved": False}
    if finished_first:
        expected = {"saved": False, "finished": True}
        response = send(nurse, receipt, finish)
        assert response.json() == expected and response.headers["cache-control"] == "no-store"
        late = submit(nurse, task, request)
        assert late.status_code == 409 and late.json()["code"] == "contact_request_closed"
        assert status(nurse, path)["tasks"][0] == before
        alternate = "attempt" if operation == "booking" else "booking"
        assert send(nurse, receipt, {**lookup, "operation": alternate}).json() == {"saved": False}
        assert submit(nurse, task, uuid4().hex).is_success
    else:
        assert submit(nurse, task, request).is_success
        expected = {"saved": True, "at": at}
        assert send(nurse, receipt, finish).json() == expected
        assert submit(nurse, task, request).is_success
    assert send(nurse, receipt, finish).json() == expected
    assert send(nurse, receipt, lookup).json() == expected
    after = status(nurse, path)["tasks"][0]
    assert after["closed_at"] is None
    assert after["attempt_count"] == before["attempt_count"] + (operation == "attempt")
    assert len(after["bookings"]) == len(before["bookings"]) + (operation == "booking")
    successor_id, successor = provision("nurse", "合成回访接班")
    with successor:
        assert reassign(terminal, visit, "nurse", successor_id).is_success
        assert send(nurse, receipt, finish).status_code == 404
        assert send(successor, receipt, lookup).json() == {"saved": False}
        current = status(successor, path)["tasks"][0]
        assert current["id"] == task["id"]
        assert act(successor, path, current, "contacted").is_success


def test_late_contact_write_stays_stale_after_a_new_missed_day_is_answered(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    initial = status(nurse, path)["tasks"][0]
    recorded = uuid4().hex
    assert act(nurse, path, initial, "no_answer", request_id=recorded).is_success
    before = status(nurse, path)["tasks"][0]
    blocked = uuid4().hex
    move(1, 17)
    both_missed = status(nurse, path)["tasks"][0]
    assert both_missed["id"] == before["id"] and both_missed["missing"] == 2
    assert act(nurse, path, before, "no_answer", request_id=blocked).status_code == 409
    assert report(patient, path, "same").is_success
    one_missing = status(nurse, path)["tasks"][0]
    assert one_missing["missing"] == before["missing"] == 1 and not one_missing["closed_at"]
    assert one_missing["basis"] != before["basis"]
    assert act(nurse, path, before, "no_answer", request_id=blocked).status_code == 409
    assert act(nurse, path, initial, "no_answer", request_id=recorded).is_success
    assert status(nurse, path)["tasks"][0]["attempt_count"] == 1


def test_concurrent_callback_changes_reject_stale_versions_and_preserve_exact_retry(team, cadence):
    patient, nurse, doctor, terminal, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    stale = status(nurse, path)["tasks"][0]
    key = uuid4().hex
    assert act(nurse, path, stale, "no_answer", request_id=key).is_success
    assert act(nurse, path, stale, "no_answer").status_code == 409
    assert act(nurse, path, stale, "no_answer", request_id=key).is_success
    current = status(nurse, path)["tasks"][0]
    updates = [(fields["starts"] + hour, uuid4().hex) for hour in ("T18:00", "T19:00")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda item: book(nurse, path, current, *item), updates))
    assert sorted(result.status_code for result in results) == [200, 409]
    accepted = next(item for item, result in zip(updates, results, strict=True) if result.is_success)
    assert book(nurse, path, current, *accepted).is_success
    after = status(nurse, path)["tasks"][0]
    assert len(after["bookings"]) == 1 and after["attempt_count"] == 1
    assert after["next_callback"] == nurse.get("/api/visits").json()["visits"][0]["callback_at"]
    assert "callback_at" not in patient.get("/api/visits").json()["visits"][0]
    assert "bookings" not in terminal.get("/api/terminal").text
    move(1, 17)
    assert status(nurse, path)["tasks"][0]["missing"] == 2
    assert act(nurse, path, after, "contacted").status_code == 409


@pytest.mark.parametrize("operation", ["close", "book"])
def test_nurse_write_catches_up_elapsed_days_before_the_worker(team_on_controlled_clock, cadence, operation):
    patient, nurse, doctor, _, path, visit, *_ = team_on_controlled_clock
    fields, move, scheduler = cadence
    move(0, 8)
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 9)
    move(0, 17)
    first = status(nurse, path)["tasks"][0]
    original_request = uuid4().hex
    assert act(nurse, path, first, "no_answer", request_id=original_request).is_success
    before = status(nurse, path)["tasks"][0]
    now = move(1, 18, tick=False)
    day = now.date().isoformat()
    when = day + "T19:00"
    assert status(nurse, path)["tasks"][0]["basis"] == before["basis"]

    def submit(task, request_id):
        return (act(nurse, path, task, "contacted", request_id=request_id) if operation == "close"
                else book(nurse, path, task, when, request_id=request_id))

    intent = uuid4().hex
    assert submit(before, intent).status_code == 409
    current = status(nurse, path)["tasks"][0]
    assert current["id"] == before["id"] and not current["closed_at"]
    assert current["missing_days"] == [fields["starts"], day]
    assert current["attempts"] == before["attempts"] and current["bookings"] == before["bookings"]
    assert act(nurse, path, first, "no_answer", request_id=original_request).is_success
    assert submit(current, intent).is_success
    assert submit(current, intent).is_success
    if operation == "book":
        booked = status(nurse, path)["tasks"][0]
        assert len(booked["bookings"]) == 1 and booked["next_callback"]
        assert act(nurse, path, booked, "contacted").is_success
    scheduler.tick(now)
    scheduler.tick(now)
    tasks = status(nurse, path)["tasks"]
    assert [(task["id"], task["outcome"], task["missing"]) for task in tasks] == [(first["id"], "contacted", 2)]
    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_cadence_actions WHERE task_id=?", (first["id"],)).fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM followup_cadence_tasks WHERE visit_id=?", (visit,)).fetchone()[0] == 1


def test_clock_rollback_keeps_callback_versions_and_consumption_in_order(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17, 5)
    assert act(nurse, path, status(nurse, path)["tasks"][0], "no_answer").is_success
    first, second = (fields["starts"] + hour for hour in ("T18:00", "T19:00"))
    assert book(nurse, path, status(nurse, path)["tasks"][0], first).is_success
    stale = status(nurse, path)["tasks"][0]
    move(0, 17, 4, tick=False)
    assert book(nurse, path, stale, second).is_success
    current = status(nurse, path)["tasks"][0]
    assert [row["next_at"] for row in current["bookings"]] == [
        stamp(datetime.fromisoformat(value).replace(tzinfo=SHANGHAI)) for value in (second, first)
    ]
    second_at = current["bookings"][0]["next_at"]
    assert current["next_callback"] == second_at
    assert current["basis"] != stale["basis"]
    assert act(nurse, path, stale, "no_answer").status_code == 409
    move(0, 19)
    assert act(nurse, path, current, "no_answer", disposition="due").is_success
    consumed = status(nurse, path)["tasks"][0]
    assert consumed["next_callback"] is None
    move(0, 18, 59, tick=False)
    assert act(nurse, path, consumed, "no_answer").is_success
    current = status(nurse, path)["tasks"][0]
    assert current["last_attempt"] == current["attempts"][0]["at"]
    assert current["last_attempt"] < current["attempts"][1]["at"]
    assert current["basis"] != consumed["basis"] and current["next_callback"] is None
    assert book(nurse, path, current, second).is_success
    assert status(nurse, path)["tasks"][0]["next_callback"] == second_at


def test_legacy_callback_no_basis_only_replays_an_existing_request(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    now = move(0, 17)
    task = status(nurse, path)["tasks"][0]
    assert act(nurse, path, task, "no_answer").is_success
    original = {"task": task["id"], "time": fields["starts"] + "T18:00", "request_id": uuid4().hex}
    assert send(nurse, path + "/cadence/callback", original).status_code == 409
    with scheduler.store.tx(write=True) as db:
        nurse_id = db.execute("SELECT actor_id FROM followup_cadence_actions WHERE task_id=?", (task["id"],)).fetchone()[0]
        db.execute("INSERT INTO followup_cadence_callbacks VALUES (?,?,?,?,?)",
                   (original["request_id"], task["id"], nurse_id, stamp(now), stamp(now + timedelta(hours=1))))
    assert send(nurse, path + "/cadence/callback", original).is_success
    assert send(nurse, path + "/cadence/contact-receipt", {
        "operation": "booking", "request_id": original["request_id"], "task": original["task"],
    }).json() == {"saved": True, "at": stamp(now)}
    assert send(nurse, path + "/cadence/callback", {**original, "time": fields["starts"] + "T19:00"}).status_code == 409
    assert len(status(nurse, path)["tasks"][0]["bookings"]) == 1


def test_skip_and_timely_submission_supersede_future_reminders(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 9)
    today = status(patient, path)
    payload = {"schedule": str(today["schedule"]["id"]), "day": today["today"]["day"]}
    assert send(patient, path + "/cadence/skip", payload).is_success
    assert send(patient, path + "/cadence/skip", payload).is_success
    move(0, 18)
    assert status(patient, path)["today"]["stage"] == "skipped"
    assert not status(nurse, path)["tasks"]
    move(1, 8)
    assert report(patient, path, "better").is_success
    move(1, 18)
    assert status(patient, path)["today"]["stage"] == "answered"
    assert not status(nurse, path)["tasks"]


def test_quick_report_records_a_choice_without_inventing_notes(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert report(patient, path, "same", "").status_code == 400
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 9)
    assert respond(patient, path, status(patient, path), "same").status_code == 201
    assert status(patient, path)["today"]["stage"] == "answered"
    entries = nurse.get(path + "/checkins").json()["entries"]
    assert [(entry["trend"], entry["body"]) for entry in entries] == [("same", "")]


def test_old_open_callback_is_not_displaced_by_more_than_forty_pending_reviews(team, cadence):
    patient, nurse, doctor, terminal, path, visit, *_ = team
    _, move, scheduler = cadence
    today = move(0, 8, tick=False)
    owner = doctor.get("/api/visits").json()["actor"]["id"]
    callback = uuid4().hex
    with scheduler.store.tx(write=True) as db:
        for window in range(4):
            first = today - timedelta(days=(4 - window) * 30)
            schedule = db.execute(
                """INSERT INTO followup_cadences
                   (visit_id,revision,doctor_id,signed_at,starts,ends,prompt,reminder,cutoff,threshold,enabled)
                   VALUES (?,1,?,?,?,?,'09:00','12:00','17:00',2,1)""",
                (visit, owner, stamp(first), first.date().isoformat(), (first + timedelta(days=29)).date().isoformat()),
            ).lastrowid
            for number in range(10):
                occurrence = first + timedelta(days=(number + 1) * 3 - 1)
                db.execute(
                    """INSERT INTO followup_cadence_tasks (id,cadence_id,visit_id,kind,day,reason,opened_at)
                       VALUES (?,?,?,'trend',?,'consecutive_worse',?)""",
                    (uuid4().hex, schedule, visit, occurrence.date().isoformat(), stamp(occurrence)),
                )
            if window == 0:
                db.execute(
                    """INSERT INTO followup_cadence_tasks (id,cadence_id,visit_id,kind,day,reason,opened_at)
                       VALUES (?,?,?,'contact',?,'missed',?)""",
                    (callback, schedule, visit, first.date().isoformat(), stamp(first.replace(hour=17))),
                )
    assert send(doctor, path + "/cancel", {"revision": "1"}).is_success
    assert {task["kind"] for task in status(nurse, path)["tasks"]} == {"contact", "trend"}
    assert any(task["id"] == callback and task["closed_at"] is None for task in status(nurse, path)["tasks"])
    assert len(status(doctor, path)["tasks"]) == 41
    assert status(patient, path)["callback"] == {"state": "pending"}
    terminal_row = staffing(terminal, visit)
    assert terminal_row["stopped"] and terminal_row["contact_due"] == 1 and terminal_row["trend_due"] == 40


@pytest.mark.parametrize("from_card", [False, True])
def test_patient_cadence_points_to_the_matching_report_after_resigning(team, cadence, from_card):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    current = status(patient, path)
    assert "report_id" not in current["today"]
    original_request = uuid4().hex
    matched = (respond(patient, path, current, "same", request_id=original_request) if from_card
               else report(patient, path, "same", "普通近况也能完成合成签到。"))
    assert matched.status_code == 201
    assert status(patient, path)["today"]["report_id"] == matched.json()["id"]

    move(0, 11)
    separate = send(patient, path + "/checkins", {
        "revision": "1", "trend": "better", "body": "稍后的独立合成近况。", "request_id": uuid4().hex,
        "separate": "1", "prepared_day": current["date"],
    })
    assert separate.status_code == 201
    move(0, 12)
    additional = report(patient, path, "worse", "当天另报的合成变化。")
    assert additional.status_code == 201
    entries = patient.get(path + "/checkins").json()["entries"]
    assert [entry["id"] for entry in entries] == [additional.json()["id"], separate.json()["id"], matched.json()["id"]]
    assert nurse.get(path + "/checkins").json()["entries"][0]["id"] == additional.json()["id"]
    assert status(patient, path)["today"]["report_id"] == matched.json()["id"]

    revised = send(doctor, path + "/cadence", {**fields, "schedule": str(current["schedule"]["id"]), "cutoff": "18:00"})
    assert revised.is_success
    assert status(patient, path)["today"]["report_id"] == matched.json()["id"]
    if from_card:
        assert respond(patient, path, current, "same", request_id=original_request).json() == matched.json()
    assert "report_id" not in status(nurse, path)["today"]
    move(1, 9)
    assert "report_id" not in status(patient, path)["today"]


def test_skipped_day_stays_skipped_after_an_additional_worsening_report(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    assert respond(patient, path, status(patient, path), "worse").is_success
    move(1, 10)
    state = status(patient, path)
    occurrence = {"schedule": str(state["schedule"]["id"]), "day": state["today"]["day"]}
    assert send(patient, path + "/cadence/skip", occurrence).is_success
    stored = report(patient, path, "worse", "跳过签到后另报的合成近况。")
    assert stored.status_code == 201
    assert status(patient, path)["today"]["stage"] == "skipped"
    assert "report_id" not in status(patient, path)["today"]
    assert status(doctor, path)["tasks"] == []
    assert nurse.get(path + "/checkins").json()["entries"][0]["id"] == stored.json()["id"]
    assert send(doctor, path + "/cadence", {
        **fields, "schedule": occurrence["schedule"], "starts": occurrence["day"], "cutoff": "18:00",
    }).is_success
    assert status(patient, path)["today"]["stage"] == "skipped"
    move(2, 10)
    assert respond(patient, path, status(patient, path), "worse").is_success
    assert status(doctor, path)["tasks"] == []


def test_quick_and_detailed_responses_cannot_slide_into_tomorrows_slot(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 23, 59)
    yesterday = status(patient, path)
    assert yesterday["today"]["stage"] == "overdue"
    move(1, 0, 1)
    late = respond(patient, path, yesterday, "worse", "昨天卡片上填写的合成原话。")
    assert late.status_code == 409 and "日期已变化" in late.json()["error"]
    assert status(patient, path)["today"]["stage"] == "upcoming"
    assert status(nurse, path)["tasks"][0]["day"] == yesterday["today"]["day"]
    assert nurse.get(path + "/checkins").json()["entries"] == []
    move(1, 9)
    today = status(patient, path)
    key = uuid4().hex
    fresh = respond(patient, path, today, "same", request_id=key)
    assert fresh.status_code == 201 and respond(patient, path, today, "same", request_id=key).json() == fresh.json()
    assert len(nurse.get(path + "/checkins").json()["entries"]) == 1


def test_recovered_receipt_stays_with_the_original_report_after_midnight(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    original_time = move(0, 10)
    first = status(patient, path)
    key = str(uuid4())
    claim = {"request_id": key, "action": "lookup"}
    receipt = path + "/checkin-receipt"
    body = "合成患者连续两天用了同一句话。"
    assert send(patient, receipt, claim).json() == {"state": "unknown"}
    assert send(nurse, receipt, claim).status_code == 403
    saved = respond(patient, path, first, "worse", body, request_id=key).json()

    move(1, 10)
    expected = {"state": "recorded", "id": saved["id"], "at": stamp(original_time), "day": first["today"]["day"]}
    assert send(patient, receipt, claim).json() == expected
    assert send(patient, receipt, {**claim, "action": "finish"}).json() == expected
    assert status(patient, path)["today"]["stage"] == "due"
    assert [entry["id"] for entry in nurse.get(path + "/checkins").json()["entries"]] == [saved["id"]]
    assert not [task for task in status(doctor, path)["tasks"] if task["kind"] == "trend"]

    next_report = respond(patient, path, status(patient, path), "worse", body)
    assert next_report.status_code == 201 and next_report.json()["id"] != saved["id"]
    assert len(nurse.get(path + "/checkins").json()["entries"]) == 2
    assert len([task for task in status(doctor, path)["tasks"] if task["kind"] == "trend"]) == 1
    assert send(doctor, path + "/cancel", {"revision": "1"}).is_success
    assert send(patient, receipt, claim).json() == expected


def test_finishing_unknown_receipt_prevents_late_report_from_affecting_this_slot(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    today = status(patient, path)
    key = str(uuid4())
    receipt = path + "/checkin-receipt"
    claim = {"request_id": key, "action": "lookup"}
    assert send(patient, receipt, claim).json() == {"state": "unknown"}
    finish = {**claim, "action": "finish"}
    assert send(patient, receipt, finish).json() == {"state": "closed"}
    assert send(patient, receipt, finish).json() == {"state": "closed"}
    assert send(patient, receipt, claim).json() == {"state": "closed"}
    assert respond(patient, path, today, "worse", request_id=key).status_code == 409
    assert status(patient, path)["today"] == today["today"]
    assert nurse.get(path + "/checkins").json()["entries"] == []
    assert not [task for task in status(doctor, path)["tasks"] if task["kind"] == "trend"]
    move(0, 17)
    assert [task["kind"] for task in status(nurse, path)["tasks"]] == ["contact"]


def test_simultaneous_report_and_finish_agree_on_the_only_outcome(team, cadence):
    patient, nurse, _, _, path, *_ = team
    _, move, _ = cadence
    move(0, 10)
    key = str(uuid4())
    ready = Barrier(2, timeout=5)

    def arrive(route, payload):
        ready.wait()
        return send(patient, path + route, {**payload, "request_id": key})

    note = "合成近况原请求。"
    with ThreadPoolExecutor(max_workers=2) as worker:
        report_future = worker.submit(arrive, "/checkins", {"revision": "1", "trend": "worse", "body": note})
        finish_future = worker.submit(arrive, "/checkin-receipt", {"action": "finish"})
        write, finish = report_future.result(), finish_future.result()
    assert finish.is_success
    receipt = finish.json()
    assert send(patient, path + "/checkin-receipt", {"request_id": key, "action": "lookup"}).json() == receipt
    entries = nurse.get(path + "/checkins").json()["entries"]
    if receipt["state"] == "closed":
        assert write.status_code == 409 and not entries
    else:
        assert receipt["state"] == "recorded" and write.status_code == 201
        assert receipt["id"] == write.json()["id"]
        assert [(entry["id"], entry["body"]) for entry in entries] == [(receipt["id"], note)]


def test_consecutive_is_distinct_days_and_unknown_breaks_the_streak(team, cadence):
    patient, nurse, doctor, terminal, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    assert report(patient, path, "worse").is_success
    assert report(patient, path, "worse").is_success
    assert not status(doctor, path)["tasks"]
    move(1, 10)
    assert report(patient, path, "unsure").is_success
    move(2, 10)
    assert report(patient, path, "worse").is_success
    assert not status(doctor, path)["tasks"]
    move(3, 10)
    urgent = report(patient, path, "worse", "突然喘不上气")
    assert "120" in urgent.json()["notice"]["text"]
    assert not status(doctor, path)["tasks"]
    assert report(patient, path, "worse").is_success
    assert report(patient, path, "worse").is_success
    tasks = status(doctor, path)["tasks"]
    assert len(tasks) == 1 and tasks[0]["kind"] == "trend"
    assert terminal.get("/api/terminal").json()["visits"][0]["trend_due"] == 1
    assert [item["day"] for item in tasks[0]["evidence"]] == [
        (datetime.fromisoformat(fields["starts"]).date() + timedelta(days=day)).isoformat() for day in (2, 3)
    ]
    assert act(nurse, path, tasks[0], "reviewed").status_code == 403
    assert act(doctor, path, tasks[0], "reviewed").is_success
    assert report(patient, path, "worse").is_success
    assert len(status(doctor, path)["tasks"]) == 1
    assert terminal.get("/api/terminal").json()["visits"][0]["trend_due"] == 0


@pytest.mark.parametrize("signed_first", [False, True])
def test_new_days_in_same_worsening_streak_update_only_the_open_review(team, cadence, signed_first):
    patient, nurse, doctor, terminal, path, visit, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    notes = [f"第 {index + 1} 天患者报告的合成变化。" for index in range(4)]
    days = []
    for day in (0, 1):
        days.append(move(day, 10).date().isoformat())
        assert respond(patient, path, status(patient, path), "worse", notes[day]).is_success
    initial = status(doctor, path)["tasks"][0]
    assert [entry["body"] for entry in initial["evidence"]] == notes[:2]
    assert staffing(terminal, visit)["trend_due"] == 1
    original_reply = uuid4().hex
    original_message = "医生对头两天的合成复核回复。"
    evidence_url = path + "/cadence/reply-evidence"
    if signed_first:
        assert act(doctor, path, initial, "reviewed", original_reply, original_message).is_success
        archived = send(nurse, evidence_url, {"reply": original_reply}).json()
        assert [row["day"] for row in archived["entries"]] == days

    days.append(move(2, 10).date().isoformat())
    current = status(patient, path)
    request = uuid4().hex
    result = respond(patient, path, current, "worse", notes[2], request)
    assert result.status_code == 201 and respond(patient, path, current, "worse", notes[2], request).json() == result.json()
    assert report(patient, path, "worse", "同一天另一条合成近况。").is_success
    pending = [task for task in status(doctor, path)["tasks"] if not task["closed_at"]]
    assert len(pending) == 1 and staffing(terminal, visit)["trend_due"] == 1
    next_task = pending[0]
    assert (next_task["id"] != initial["id"]) == signed_first
    assert next_task["reason"] == ("continuing_worse" if signed_first else "consecutive_worse")
    assert [entry["body"] for entry in next_task["evidence"]] == notes[(1 if signed_first else 0):3]
    assert next_task["basis"] and next_task["basis"] != initial["basis"]
    if signed_first:
        assert next_task["evidence"][0]["phase"] == "context"
        assert send(nurse, evidence_url, {"reply": original_reply}).json() == archived
        assert act(doctor, path, initial, "reviewed", original_reply, original_message).is_success
    else:
        assert next_task["evidence"][-1]["phase"] == "added"
        assert act(doctor, path, initial, "reviewed", original_reply, original_message).status_code == 409
        assert status(patient, path)["replies"] == []

    days.append(move(3, 10).date().isoformat())
    assert respond(patient, path, status(patient, path), "worse", notes[3]).is_success
    pending = [task for task in status(doctor, path)["tasks"] if not task["closed_at"]]
    assert len(pending) == 1 and pending[0]["id"] == next_task["id"]
    finished = pending[0]
    assert finished["basis"] != next_task["basis"] and finished["evidence"][-1]["phase"] == "added"
    assert [entry["day"] for entry in finished["evidence"]] == days[(1 if signed_first else 0):]
    reply = uuid4().hex
    assert act(doctor, path, next_task, "reviewed", reply, "合成回复。").status_code == 409
    assert act(doctor, path, finished, "reviewed", reply, "合成回复。").is_success
    assert staffing(terminal, visit)["trend_due"] == 0
    assert [item["id"] for item in status(patient, path)["replies"]] == [reply, original_reply][:2 if signed_first else 1]
    signed_now = send(nurse, evidence_url, {"reply": reply}).json()["entries"]
    assert [entry["day"] for entry in signed_now] == days[(1 if signed_first else 0):]
    assert signed_now[-1]["phase"] == "added" and signed_now[-1]["signed"]["body"] == notes[-1]
    if signed_first:
        assert send(nurse, evidence_url, {"reply": original_reply}).json() == archived


def test_correction_breaks_the_streak_without_rewriting_an_older_review(team, cadence):
    patient, _, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    for day in (0, 1):
        move(day, 10)
        report_id = respond(patient, path, status(patient, path), "worse").json()["id"]
    initial = status(doctor, path)["tasks"][0]
    assert amend(patient, path, report_id, "same", "第二天为合成无变化。").is_success
    days = []
    for day in (2, 3):
        days.append(move(day, 10).date().isoformat())
        assert respond(patient, path, status(patient, path), "worse").is_success
        assert len(status(doctor, path)["tasks"]) == day - 1
    previous, current = sorted(status(doctor, path)["tasks"], key=lambda task: task["day"])
    assert previous["id"] == initial["id"] and len(previous["evidence"]) == 2
    assert current["reason"] == "consecutive_worse" and [entry["day"] for entry in current["evidence"]] == days
    assert all("phase" not in entry for entry in current["evidence"])


def test_a_new_report_and_signature_serialize_without_losing_the_next_review(team, cadence):
    patient, nurse, doctor, terminal, path, visit, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    for day in (0, 1):
        move(day, 10)
        assert respond(patient, path, status(patient, path), "worse").is_success
    initial = status(doctor, path)["tasks"][0]
    today = move(2, 10).date().isoformat()
    state = status(patient, path)
    reply = uuid4().hex
    barrier = Barrier(2)

    def submit_report():
        barrier.wait(timeout=5)
        return respond(patient, path, state, "worse", "并发到达的合成变化。")

    def sign_review():
        barrier.wait(timeout=5)
        return act(doctor, path, initial, "reviewed", reply, "合成并发复核回复。")

    with ThreadPoolExecutor(max_workers=2) as workers:
        submitted = workers.submit(submit_report)
        signed = workers.submit(sign_review)
        assert submitted.result(timeout=10).status_code == 201
        outcome = signed.result(timeout=10).status_code
    assert outcome in {200, 409}
    pending = [task for task in status(doctor, path)["tasks"] if not task["closed_at"]]
    assert len(pending) == staffing(terminal, visit)["trend_due"] == 1
    assert pending[0]["evidence"][-1]["day"] == today
    assert (pending[0]["id"] != initial["id"]) == (outcome == 200)
    if outcome == 200:
        signed_entries = send(nurse, path + "/cadence/reply-evidence", {"reply": reply}).json()["entries"]
        assert [row["day"] for row in signed_entries] == [row["day"] for row in initial["evidence"]]
    else:
        assert status(patient, path)["replies"] == []


def test_resigned_plan_preserves_same_day_report_and_uses_its_own_threshold(team, cadence):
    patient, _, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    for day in (0, 1):
        move(day, 10)
        assert respond(patient, path, status(patient, path), "worse").is_success
    initial = status(doctor, path)
    previous = initial["tasks"][0]
    day_one_record = status(patient, path)["today"]["report_id"]
    assert act(doctor, path, previous, "reviewed").is_success
    assert send(doctor, path + "/cadence", {**fields, "threshold": "3", "starts": initial["date"],
                                         "schedule": str(initial["schedule"]["id"])}).is_success
    assert status(patient, path)["today"]["report_id"] == day_one_record
    assert report(patient, path, "worse", "同日重签后的合成记录。").is_success
    move(2, 10)
    assert respond(patient, path, status(patient, path), "worse").is_success
    assert len(status(doctor, path)["tasks"]) == 1
    move(3, 10)
    assert respond(patient, path, status(patient, path), "worse").is_success
    pending = [task for task in status(doctor, path)["tasks"] if not task["closed_at"]]
    assert len(pending) == 1 and pending[0]["reason"] == "consecutive_worse"
    assert len(pending[0]["evidence"]) == 3 and pending[0]["evidence"][0]["id"] == day_one_record


def test_trigger_evidence_survives_seven_day_window_and_doctor_can_reply(team, cadence):
    patient, nurse, doctor, terminal, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    for day, body in enumerate(("第一条合成原话。", "第二条合成原话。")):
        move(day, 10)
        checkin = report(patient, path, "worse", body).json()["id"]
        assert nurse_checkin_action(nurse, path, "review", {"checkin": checkin}).is_success
    move(9, 10)
    assert doctor.get(path + "/checkins").json()["entries"] == []
    tasks = status(doctor, path)["tasks"]
    trend = next(task for task in tasks if task["kind"] == "trend")
    assert [item["body"] for item in trend["evidence"]] == ["第一条合成原话。", "第二条合成原话。"]
    message = "已经读过合成近况，请拨打随访电话。"
    key = uuid4().hex
    assert act(doctor, path, trend, "reviewed", key, message).is_success
    assert act(doctor, path, trend, "reviewed", key, message).is_success
    assert act(doctor, path, trend, "reviewed", key, "不一样的回复").status_code == 409
    assert [item["message"] for item in status(patient, path)["replies"]] == [message]
    assert message not in terminal.get("/api/terminal").text


def test_patient_reply_receipt_is_explicit_scoped_and_stable_after_end_and_handoff(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, source = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    for day in (0, 1):
        move(day, 10)
        assert report(patient, path, "worse", "合成连续近况。").is_success
    review = next(task for task in status(doctor, path)["tasks"] if task["kind"] == "trend")
    assert status(patient, path)["replies"] == []
    reply = uuid4().hex
    message = "这是一条演练医生签署的回复。"
    assert act(doctor, path, review, "reviewed", reply, message).is_success
    expected = status(patient, path)["replies"][0]
    assert expected["id"] == reply and expected["message"] == message and expected["seen_at"] is None
    assert status(doctor, path)["replies"] == [expected]
    assert status(nurse, path)["replies"] == [expected]
    assert status(patient, path)["replies"][0]["seen_at"] is None

    route = path + "/cadence/reply-receipt"
    assert send(doctor, route, {"reply": reply}).status_code == 403
    assert send(nurse, route, {"reply": reply}).status_code == 403
    assert send(terminal, route, {"reply": reply}).status_code == 403
    assert send(patient, route, {"reply": review["id"]}).status_code == 404

    _, key = scheduler.store.coordinator("合成其他协调员")
    other = scheduler.store.publish(scheduler.store.login(key), {
        "kind": "check-appointment", "label": "合成其他患者", "instruction": "合成计划。",
        "provenance": "合成签署", "appointment": fields["ends"], "contact": "010-55550123",
    }, uuid4().hex)
    with TestClient(create_pilot_app(scheduler.store.path, origin=ORIGIN), base_url=ORIGIN) as stranger:
        assert send(stranger, "/api/invite", {"code": other["access_code"]}).is_success
        assert send(stranger, route, {"reply": reply}).status_code == 404
        own_route = "/api/visits/" + other["id"] + "/cadence/reply-receipt"
        assert send(stranger, own_route, {"reply": reply}).status_code == 404

    source["available"] = False
    move(2, 10)
    assert patient.get(path).json()["appointment_status"] == "unavailable"
    assert not next(task for task in status(doctor, path)["tasks"] if task["id"] == review["id"])["completed_today"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(lambda _: send(patient, route, {"reply": reply}), range(2)))
    assert all(result.is_success for result in receipts)
    seen_at = receipts[0].json()["seen_at"]
    assert seen_at and receipts[1].json()["seen_at"] == seen_at

    move(10, 11)
    assert patient.get(path).json()["stopped"]
    assert send(patient, route, {"reply": reply}).json()["seen_at"] == seen_at
    backup_id, successor = provision("doctor", "合成接班医生")
    with successor:
        assert reassign(terminal, visit, "doctor", backup_id).is_success
        assert status(successor, path)["replies"] == [{**expected, "seen_at": seen_at}]
    assert doctor.get(path + "/cadence").status_code == 404
    overview = terminal.get("/api/terminal").text
    assert message not in overview and reply not in overview and seen_at not in overview
    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_cadence_reply_receipts WHERE reply_id=?", (reply,)).fetchone()[0] == 1
        assert db.execute(
            "SELECT count(*) FROM access_events WHERE visit_id=? AND action='confirmed_cadence_reply_seen'", (visit,),
        ).fetchone()[0] == 1


def test_recent_reply_history_keeps_old_unconfirmed_and_newly_confirmed_replies(team, cadence):
    patient, _, doctor, _, path, visit, *_ = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    signed = status(doctor, path)["schedule"]["id"]
    now = move(0, 10)
    at = stamp(now)
    old_reply = uuid4().hex
    with scheduler.store.tx(write=True) as db:
        doctor_id, patient_id = db.execute("SELECT coordinator_id,patient_id FROM visits WHERE id=?", (visit,)).fetchone()
        for offset in range(15):
            task, reply = uuid4().hex, old_reply if offset == 0 else uuid4().hex
            day = (now.date() + timedelta(days=offset)).isoformat()
            db.execute(
                """INSERT INTO followup_cadence_tasks VALUES (?,?,?,'trend',?,'consecutive_worse',?,?,'reviewed')""",
                (task, signed, visit, day, at, at),
            )
            db.execute("INSERT INTO followup_cadence_actions VALUES (?,?,?,'reviewed',?,?)",
                       (reply, task, doctor_id, at, "合成医生回复"))
            if offset:
                db.execute("INSERT INTO followup_cadence_reply_receipts VALUES (?,?,?)", (reply, patient_id, at))

    history = status(patient, path)["replies"]
    assert len(history) == 13 and history[0]["id"] == old_reply
    assert history[0]["seen_at"] is None
    receipt = send(patient, path + "/cadence/reply-receipt", {"reply": old_reply})
    assert receipt.is_success
    history = status(doctor, path)["replies"]
    assert len(history) == 12 and history[-1]["id"] == old_reply
    assert history[-1]["seen_at"] == receipt.json()["seen_at"]


def test_reply_evidence_preserves_trigger_signature_and_later_versions_through_handoff(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, source = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    first = report(patient, path, "worse", "触发之前的合成初稿。").json()["id"]
    at_trigger = stamp(move(0, 10, 5))
    captured = amend(patient, path, first, "worse", "触发时采用的患者更正。").json()["id"]
    at_other = stamp(move(1, 10))
    second = report(patient, path, "worse", "签发时未更正的合成近况。").json()["id"]
    initial_review = next(task for task in status(doctor, path)["tasks"] if task["kind"] == "trend")
    at_sign_version = stamp(move(1, 10, 5))
    sign_version = amend(patient, path, first, "same", "签发时采用的患者更正。", previous=captured).json()["id"]
    reply = uuid4().hex
    message = "可交班的原署名合成回复。"
    assert act(doctor, path, initial_review, "reviewed", reply, message).status_code == 409
    review = next(task for task in status(doctor, path)["tasks"] if task["id"] == initial_review["id"])
    move(1, 10, 10)
    assert act(doctor, path, review, "reviewed", reply, message).is_success
    at_later = stamp(move(1, 9, 55, tick=False))
    latest_first = amend(patient, path, first, "unsure", "签发后写入但时钟回拨的更正。", previous=sign_version)
    latest_second = amend(patient, path, second, "better", "第二天后来才补的更正。")
    assert latest_first.is_success and latest_second.is_success
    assert amendment_action(nurse, path, first, latest_first.json()["id"], "review").is_success
    assert amendment_action(nurse, path, second, latest_second.json()["id"], "review").is_success
    assert act(doctor, path, review, "reviewed", reply, message).is_success

    payload = {"reply": reply}
    evidence = path + "/cadence/reply-evidence"
    expected = {"reply": reply, "seen_at": None, "entries": [
        {"day": fields["starts"], "trigger": {"trend": "worse", "body": "触发时采用的患者更正。", "at": at_trigger},
         "signed": {"trend": "same", "body": "签发时采用的患者更正。", "at": at_sign_version}, "same_version": False,
         "later": [{"trend": "unsure", "body": "签发后写入但时钟回拨的更正。", "at": at_later}]},
        {"day": move(1, 10, tick=False).date().isoformat(),
         "trigger": {"trend": "worse", "body": "签发时未更正的合成近况。", "at": at_other},
         "signed": {"trend": "worse", "body": "签发时未更正的合成近况。", "at": at_other}, "same_version": True,
         "later": [{"trend": "better", "body": "第二天后来才补的更正。", "at": at_later}]},
    ]}
    original_reply = status(patient, path)["replies"][0]
    assert set(original_reply) == {"id", "message", "at", "author", "seen_at"} and original_reply["seen_at"] is None
    assert send(patient, evidence, payload).status_code == 403
    assert send(terminal, evidence, payload).status_code == 403
    assert send(doctor, evidence, {"reply": review["id"]}).status_code == 404
    assert send(doctor, evidence, payload).json() == expected
    assert status(patient, path)["replies"][0] == original_reply
    seen = send(patient, path + "/cadence/reply-receipt", payload).json()["seen_at"]
    nurse_state = status(nurse, path)
    latest = nurse_state["latest_review"]
    assert latest == {"id": reply, "author": "演练医生", "at": original_reply["at"], "reply_sent": True, "seen_at": seen,
                      "basis": next(item["basis"] for item in nurse_state["tasks"] if item["id"] == review["id"])}

    source["available"] = False
    move(9, 10)
    assert doctor.get(path + "/checkins").json()["entries"] == []
    successor_id, successor = provision("doctor", "合成接班医生")
    new_nurse_id, new_nurse = provision("nurse", "合成接班护士")
    with successor, new_nurse:
        assert reassign(terminal, visit, "doctor", successor_id).is_success
        assert reassign(terminal, visit, "nurse", new_nurse_id).is_success
        for staff in (successor, new_nurse):
            assert send(staff, evidence, payload).json() == {**expected, "seen_at": seen}
            assert status(staff, path)["replies"] == [{**original_reply, "seen_at": seen}]
    for former in (doctor, nurse):
        assert send(former, evidence, payload).status_code == 404
    with scheduler.store.tx() as db:
        rows = [tuple(row) for row in db.execute(
            "SELECT day,amendment_id FROM followup_cadence_review_snapshots WHERE action_id=? ORDER BY day", (reply,),
        )]
        assert rows == [(expected["entries"][0]["day"], sign_version), (expected["entries"][1]["day"], None)]
        assert db.execute("SELECT count(*) FROM access_events WHERE action='opened_cadence_reply_evidence'").fetchone()[0] == 3


def test_silent_review_evidence_survives_midnight_and_nurse_handoff(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    original = report(patient, path, "worse", "第一天的合成近况。").json()["id"]
    move(1, 10)
    assert report(patient, path, "worse", "第二天的合成近况。").is_success
    task = next(item for item in status(doctor, path)["tasks"] if item["kind"] == "trend")
    at_review = stamp(move(1, 11))
    review = uuid4().hex
    assert act(doctor, path, task, "reviewed", review).is_success
    later = "复核结案以后追加的合成说明。"
    move(2, 8)
    assert amend(patient, path, original, "same", later).is_success
    patient_view = status(patient, path)
    assert patient_view["replies"] == [] and "latest_review" not in patient_view
    assert send(patient, path + "/cadence/reply-receipt", {"reply": review}).status_code == 404

    route = path + "/cadence/review-evidence"
    assert send(patient, route, {"review": review}).status_code == 403
    assert send(terminal, route, {"review": review}).status_code == 403
    successor_id, successor = provision("nurse", "合成接班护士")
    with successor:
        assert reassign(terminal, visit, "nurse", successor_id).is_success
        projection = status(successor, path)
        original_task = next(item for item in projection["tasks"] if item["id"] == task["id"])
        assert projection["latest_review"] == {
            "id": review, "at": at_review, "author": "演练医生", "reply_sent": False, "seen_at": None,
            "basis": original_task["basis"],
        }
        assert not original_task["completed_today"]
        saved = send(successor, route, {"review": review}).json()
        assert saved["review"] == review and saved["basis"] == original_task["basis"] and len(saved["entries"]) == 2
        first, second = saved["entries"]
        assert first["signed"] == first["trigger"] and first["signed"]["body"] == "第一天的合成近况。"
        assert [entry["body"] for entry in first["later"]] == [later]
        assert second["signed"] == second["trigger"] and second["later"] == []
        assert send(successor, path + "/cadence/reply-evidence", {"reply": review}).status_code == 404
    assert send(nurse, route, {"review": review}).status_code == 404


def test_reply_archive_finds_older_confirmed_replies_and_distinguishes_legacy_evidence(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    now = move(0, 10)
    at = stamp(now)
    old_checkin = report(patient, path, "same", "已签发旧记录的触发原话。").json()["id"]
    schedule = status(doctor, path)["schedule"]["id"]
    replies = []
    old_task = uuid4().hex
    with scheduler.store.tx(write=True) as db:
        doctor_id, patient_id = db.execute("SELECT coordinator_id,patient_id FROM visits WHERE id=?", (visit,)).fetchone()
        for index in range(44):
            task, reply = old_task if index == 0 else uuid4().hex, uuid4().hex
            day = (now.date() + timedelta(days=index)).isoformat()
            opened = stamp(now + timedelta(days=index))
            db.execute(
                """INSERT INTO followup_cadence_tasks VALUES (?,?,?,'trend',?,'consecutive_worse',?,?,'reviewed')""",
                (task, schedule, visit, day, opened, opened),
            )
            db.execute("INSERT INTO followup_cadence_actions VALUES (?,?,?,'reviewed',?,?)",
                       (reply, task, doctor_id, at, "同一时间签发的合成回复"))
            db.execute("INSERT INTO followup_cadence_reply_receipts VALUES (?,?,?)", (reply, patient_id, at))
            replies.append(reply)
        db.execute("INSERT INTO followup_cadence_evidence VALUES (?,?,?)", (old_task, old_checkin, fields["starts"]))
    assert amend(patient, path, old_checkin, "better", "历史记录目前的患者更正。").is_success
    assert len(status(patient, path)["replies"]) == 12
    assert old_task not in {task["id"] for task in status(doctor, path)["tasks"]}
    route = path + "/cadence/reply-history"
    detail = path + "/cadence/reply-evidence"
    assert send(patient, route, {}).status_code == 403
    assert send(terminal, route, {}).status_code == 403
    assert send(doctor, route, {"before": uuid4().hex}).status_code == 404

    received, cursor, first_cursor = [], "", ""
    for page_size in (12, 12, 12, 8):
        response = send(doctor, route, {"before": cursor})
        assert response.is_success and response.headers["cache-control"] == "no-store"
        page = response.json()
        assert len(page["replies"]) == page_size
        received.extend(item["id"] for item in page["replies"])
        cursor = page["before"]
        first_cursor = first_cursor or cursor
    assert cursor is None and received == list(reversed(replies))
    oldest = send(nurse, detail, {"reply": replies[0]}).json()["entries"][0]
    assert oldest["trigger"]["body"] == "已签发旧记录的触发原话。"
    assert oldest["signed"] is None and oldest["later"] == []
    assert oldest["current"]["body"] == "历史记录目前的患者更正。"
    assert not next(entry for entry in nurse.get(path + "/checkins").json()["entries"]
                    if entry["id"] == old_checkin)["reviewed_at"]

    with scheduler.store.tx() as db:
        nurse_id = db.execute("SELECT nurse_id FROM visit_staffing WHERE visit_id=?", (visit,)).fetchone()[0]
    second_case = scheduler.store.publish(doctor.cookies["continucare_pilot"], {
        "kind": "check-appointment", "label": "同医生的另一合成随访",
        "instruction": "合成计划。", "provenance": "合成签署",
        "appointment": fields["ends"], "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    other = "/api/visits/" + second_case + "/cadence"
    assert send(doctor, other + "/reply-history", {}).json() == {"replies": [], "before": None}
    assert send(doctor, other + "/reply-history", {"before": first_cursor}).status_code == 404
    assert send(doctor, other + "/reply-evidence", {"reply": replies[0]}).status_code == 404

    successor_id, successor = provision("doctor", "合成档案接班人")
    with successor:
        assert reassign(terminal, visit, "doctor", successor_id).is_success
        assert send(doctor, route, {"before": first_cursor}).status_code == 404
        second_page = send(successor, route, {"before": first_cursor}).json()["replies"]
        assert [item["id"] for item in second_page] == received[12:24]
        assert send(successor, detail, {"reply": replies[0]}).json()["entries"] == [oldest]


def test_question_source_and_exact_retry_survive_plan_revision_and_doctor_handoff(team, cadence):
    patient, nurse, physician, terminal, path, visit, provision, _ = team
    fields, move, scheduler = cadence
    assert send(physician, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    for day in (0, 1):
        move(day, 10)
        assert report(patient, path, "worse", f"第 {day + 1} 次合成近况。").is_success
    original = next(task for task in status(physician, path)["tasks"] if task["kind"] == "trend")
    reply_a = uuid4().hex
    assert act(physician, path, original, "reviewed", reply_a, "原医生给患者的合成回复。").is_success
    first_receipt = status(patient, path)["replies"][0]
    context = {key: value for key, value in first_receipt.items() if key != "seen_at"}

    with scheduler.store.tx() as db:
        nurse_id = db.execute("SELECT nurse_id FROM visit_staffing WHERE visit_id=?", (visit,)).fetchone()[0]
    other = scheduler.store.publish(physician.cookies["continucare_pilot"], {
        "kind": "check-appointment", "label": "另一合成患者", "instruction": "合成计划。",
        "provenance": "合成签署", "appointment": fields["ends"], "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = scheduler.store.release_invitation(nurse.cookies["continucare_pilot"], other, 1, uuid4().hex)
    with TestClient(create_pilot_app(scheduler.store.path, origin=ORIGIN), base_url=ORIGIN) as another_patient:
        assert send(another_patient, "/api/invite", {"code": invite}).is_success
        foreign = {"action": "ask", "revision": "1", "version": "0", "request_id": uuid4().hex,
                   "detail": "这条回复属于另一演练病例。", "reply_id": reply_a}
        assert send(another_patient, "/api/visits/" + other + "/action", foreign).status_code == 404
        assert another_patient.get("/api/visits/" + other).json()["task"]["events"] == []

    second_id, second = provision("doctor", "合成当班医生")
    successor_id, successor = provision("doctor", "合成再接班医生")
    with second, successor:
        assert reassign(terminal, visit, "doctor", second_id).is_success
        next_start = move(2, 8).date().isoformat()
        plan = status(second, path)["schedule"]["id"]
        assert send(second, path + "/cadence", {**fields, "schedule": str(plan), "starts": next_start}).is_success
        for day in (2, 3):
            move(day, 10)
            assert report(patient, path, "worse", "另一次合成近况。").is_success
        later = next(task for task in status(second, path)["tasks"] if task["kind"] == "trend" and not task["closed_at"])
        reply_b = uuid4().hex
        assert act(second, path, later, "reviewed", reply_b, "另一医生的合成回复。").is_success

        route = path + "/action"
        question = {"action": "ask", "revision": "1", "version": "0", "request_id": uuid4().hex,
                    "detail": "我想确认原医生回复里的安排。", "reply_id": reply_a}
        assert send(patient, route, {**question, "reply_id": original["id"]}).status_code == 404
        assert send(patient, route, {**question, "action": "finish", "detail": ""}).status_code == 400
        assert patient.get(path).json()["task"]["events"] == []
        assert send(patient, route, question).json() == {"saved": True}
        assert send(patient, route, {**question, "reply_id": reply_b}).status_code == 409
        assert send(patient, route, {k: v for k, v in question.items() if k != "reply_id"}).status_code == 409
        assert send(patient, route, question).is_success
        assert nurse.get(path).json()["task"]["events"][0]["reply_source"] == context

        assert send(nurse, path + "/escalate", {
            "revision": "1", "version": "1", **staff_assignment(nurse, path),
        }).is_success
        nurse_event = nurse.get(path).json()["task"]["events"][0]
        assert nurse_event["transfer"]["author"] == "演练护士"
        preview = send(second, path + "/preview-his", {"revision": "1"}).json()
        fresh = {"revision": "1", "instruction": "合成续签计划。", "contact": "010-55550123",
                 "kind": "check-appointment", "fingerprint": preview["fingerprint"]}
        assert send(second, path + "/refresh-his", fresh).is_success
        assert send(patient, route, {**question, "request_id": uuid4().hex}).status_code == 409
        assert reassign(terminal, visit, "doctor", successor_id).is_success
        assert second.get(path).status_code == 404
        new_state = successor.get(path).json()
        assert new_state["doctor"] == "合成再接班医生" and new_state["escalated"]
        assert new_state["task"]["events"] == [nurse_event]
        assert patient.get(path).json()["task"]["events"][0]["reply_source"] == context
        assert "transfer" not in patient.get(path).json()["task"]["events"][0]
        assert send(successor, path + "/cancel", {"revision": "2"}).is_success
        assert send(patient, route, question).json() == {"saved": True}

        answer = {"action": "answer", "revision": "2", "version": "1", "request_id": uuid4().hex,
                  "detail": "接班医生已核对原回复和这个问题。"}
        assert send(nurse, route, answer).status_code == 409
        assert send(successor, route, {**answer, **staff_assignment(successor, path)}).is_success
        task = patient.get(path).json()["task"]
        assert task["status"] == "returned" and [item["action"] for item in task["events"]] == ["ask", "answer"]
        assert task["events"][0]["reply_source"] == context
        assert all(item["seen_at"] is None for item in status(patient, path)["replies"])
        assert send(patient, path + "/cadence/reply-receipt", {"reply": reply_a}).is_success
        assert {item["id"] for item in status(patient, path)["replies"] if item["seen_at"]} == {reply_a}

    with scheduler.store.tx() as db:
        rows = [tuple(row) for row in db.execute(
            """SELECT revision,question_sequence,reply_id FROM followup_question_replies
               WHERE visit_id=? ORDER BY revision""", (visit,),
        )]
        assert rows == [(1, 1, reply_a), (2, 1, reply_a)]


def test_question_draft_rechecks_hospital_evidence_and_keeps_exact_saved_replay(team, cadence, monkeypatch):
    patient, nurse, doctor, terminal, path, visit, _, source = team
    _, _, scheduler = cadence
    assert patient.get(path).is_success
    base = {"revision": "1", "version": "1"}
    draft_path, action = path + "/question-draft", path + "/action"
    question = "复诊几点到？在哪里报到？"
    assert send(patient, action, {
        **base, "version": "0", "action": "ask", "detail": question, "request_id": uuid4().hex,
    }).is_success
    assert send(patient, draft_path, base).status_code == 403
    assert send(terminal, draft_path, base).status_code == 403
    assert send(doctor, draft_path, base).status_code == 409
    assert send(nurse, draft_path, {**base, "version": "0"}).status_code == 409
    nurse_basis = {**base, **staff_assignment(nurse, path)}
    draft_response = send(nurse, draft_path, nurse_basis)
    assert draft_response.is_success
    draft = draft_response.json()
    assert "09:40" in draft["text"] and "西区门诊三楼" in draft["text"]
    assert draft["source"]["label"].startswith("院内预约")
    assert patient.get(path).json()["task"]["status"] == "waiting"

    edited = draft["text"] + "合成医生补充说明。"
    answer = {**nurse_basis, "action": "answer", "detail": edited, "draft_basis": draft["basis"], "request_id": uuid4().hex}
    source["available"] = False
    offline = send(nurse, draft_path, nurse_basis).json()
    assert not offline["text"] and "目前需要核对" in offline["notice"] and "source" not in offline
    assert send(nurse, action, answer).status_code == 409
    assert patient.get(path).json()["task"]["status"] == "waiting"
    source["available"] = True
    store = scheduler.store
    authorized = store.hospital_binding(nurse.cookies["continucare_pilot"], visit, 1)
    doctor_id = doctor.get("/api/visits").json()["actor"]["id"]
    advance = PilotStore.advance

    def revoke_just_before_write(database, *args, **kwargs):
        if kwargs.get("requires_active_plan"):
            store.set_hospital_scope(doctor_id, authorized["namespace"], authorized["subject"], "")
        return advance(database, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(PilotStore, "advance", revoke_just_before_write)
        assert send(nurse, action, answer).status_code == 409
    assert patient.get(path).json()["task"]["status"] == "waiting"
    store.set_hospital_scope(doctor_id, authorized["namespace"], authorized["subject"], "合成病例")

    receipt = PilotStore.answer_receipt

    def commit_just_after_receipt(database, token, visit_id, request_id):
        result = receipt(database, token, visit_id, request_id)
        if not result["saved"] and request_id == answer["request_id"]:
            advance(database, token, visit_id, 1, 1, request_id, "answer", edited, requires_active_plan=True)
        return result

    with monkeypatch.context() as guard:
        guard.setattr(PilotStore, "answer_receipt", commit_just_after_receipt)
        assert send(nurse, action, answer).json() == {"saved": True}
    assert send(nurse, action, answer).json() == {"saved": True}
    source["available"] = False
    assert send(nurse, action, answer).json() == {"saved": True}
    assert send(nurse, action, {**answer, "detail": "换一份草稿。"}).status_code == 409
    event = patient.get(path).json()["task"]["events"][-1]
    assert event["detail"] == edited and "draft_basis" not in event and "source" not in event

    assert send(patient, action, {
        **base, "version": "2", "action": "ask", "detail": "发热了，复诊几点到？", "request_id": uuid4().hex,
    }).is_success
    assert not send(nurse, draft_path, {**nurse_basis, "version": "3"}).json()["text"]
    assert send(nurse, action, {
        **nurse_basis, "version": "3", "action": "answer", "detail": "合成医护人工答复。", "request_id": uuid4().hex,
    }).is_success
    assert send(patient, action, {
        **base, "version": "4", "action": "ask", "detail": "报告没出，我在哪查？", "request_id": uuid4().hex,
    }).is_success
    protected = send(nurse, draft_path, {**nurse_basis, "version": "5"}).json()
    assert "检查名称" in protected["text"] and "确认待出报告" in protected["source"]["label"]
    assert protected["source"]["url"].startswith("https://") and "basis" not in protected
    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM actions WHERE visit_id=? AND action='answer'", (visit,)).fetchone()[0] == 2


def test_question_draft_discards_result_if_question_is_transferred_during_hospital_read(team):
    patient, nurse, doctor, _, path, _, _, source = team
    from threading import Event

    assert send(patient, path + "/action", {
        "revision": "1", "version": "0", "action": "ask", "detail": "复诊几点到？", "request_id": uuid4().hex,
    }).is_success
    entered, release = Event(), Event()

    def paused():
        entered.set()
        assert release.wait(5)

    source["before_response"] = paused
    fields = {"revision": "1", "version": "1", **staff_assignment(nurse, path)}
    with ThreadPoolExecutor() as pool:
        result = pool.submit(send, nurse, path + "/question-draft", fields)
        try:
            assert entered.wait(5)
            # A second authenticated tab transfers the same question without changing its version.
            assert send(nurse, path + "/escalate", fields).is_success
        finally:
            release.set()
            source.pop("before_response")
        assert result.result(timeout=5).status_code == 409
    current = send(doctor, path + "/question-draft", {**fields, **staff_assignment(doctor, path)})
    assert current.is_success and "09:40" in current.json()["text"]
    assert patient.get(path).json()["task"]["status"] == "waiting"


def test_staff_answer_receipt_stays_with_its_author_request_and_original_revision(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    _, move, scheduler = cadence
    move(0, 10)
    assert patient.get(path).is_success
    route = path + "/action"
    receipt = path + "/question-answer-receipt"

    def action(kind, version, detail):
        return {"action": kind, "version": str(version), "revision": "1", "detail": detail,
                "request_id": uuid4().hex}

    def check(client, submission):
        return send(client, receipt, {"request_id": submission["request_id"]})

    first = {**action("answer", 1, "护士答复第一条合成问单。"), **staff_assignment(nurse, path)}
    second = {**action("answer", 3, "医生答复第二条合成问单。"), **staff_assignment(doctor, path)}
    assert send(patient, route, action("ask", 0, "第一条合成问单。")).is_success
    assert send(nurse, route, first).json() == {"saved": True}
    assert send(patient, route, action("ask", 2, "第二条合成问单。")).is_success
    assert send(nurse, path + "/escalate", {"revision": "1", "version": "3", **staff_assignment(nurse, path)}).is_success
    assert send(nurse, route, first).json() == {"saved": True}
    assert send(nurse, route, second).status_code == 409
    assert check(nurse, second).json() == {"saved": False}
    assert send(doctor, route, second).json() == {"saved": True}
    assert check(nurse, second).json() == check(doctor, first).json() == {"saved": False}
    assert check(doctor, {**second, "request_id": uuid4().hex}).json() == {"saved": False}
    assert check(patient, second).status_code == check(terminal, second).status_code == 403

    preview = send(doctor, path + "/preview-his", {"revision": "1"}).json()
    assert send(doctor, path + "/refresh-his", {
        "revision": "1", "instruction": "合成续签计划。", "contact": "010-55550123",
        "kind": "check-appointment", "fingerprint": preview["fingerprint"],
    }).is_success
    assert check(doctor, second).json() == {
        "saved": True, "revision": 1, "sequence": 4, "at": stamp(move(0, 10)),
    }
    assert send(doctor, route, second).json() == {"saved": True}
    assert send(doctor, route, {**second, "detail": "修改原答复。"}).status_code == 409
    assert send(doctor, route, {**second, "request_id": uuid4().hex}).status_code == 409

    successor_id, successor = provision("doctor", "合成接班医生")
    with successor:
        assert reassign(terminal, visit, "doctor", successor_id).is_success
        assert check(doctor, second).status_code == send(doctor, route, second).status_code == 404
        assert check(successor, second).json() == {"saved": False}
        assert send(successor, route, second).status_code == 409
        old_actor = doctor.get("/api/visits").json()["actor"]["id"]
        mismatch = {"Origin": ORIGIN, "X-Continu-Actor": old_actor}
        blocked = successor.post(route, json=second, headers=mismatch)
        assert blocked.status_code == 401 and blocked.json()["code"] == "session_changed"
        assert successor.post(receipt, json={"request_id": second["request_id"]}, headers=mismatch).status_code == 401
        assert successor.get(path + "/cadence", headers=mismatch).status_code == 401
    with scheduler.store.tx() as db:
        rows = db.execute(
            "SELECT request_id FROM actions WHERE visit_id=? AND action='answer' ORDER BY sequence", (visit,),
        ).fetchall()
        assert [row["request_id"] for row in rows] == [first["request_id"], second["request_id"]]


def test_only_patient_can_persist_opening_an_exact_question_answer(team, cadence):
    patient, nurse, doctor, terminal, path, visit, _, _ = team
    _, move, scheduler = cadence
    move(0, 10)
    assert patient.get(path).is_success

    def message(client, action, version, detail):
        fields = {"action": action, "version": str(version), "revision": "1", "detail": detail, "request_id": uuid4().hex}
        if action == "answer":
            fields.update(staff_assignment(client, path))
        return send(client, path + "/action", fields)

    assert message(patient, "ask", 0, "第一条合成留言。").is_success
    assert message(nurse, "answer", 1, "已经收到合成留言。").is_success
    route = path + "/question-answer-open"
    opened = {"revision": "1", "version": "2"}
    for client in (nurse, doctor, terminal):
        assert send(client, route, opened).status_code == 403
    assert send(patient, "/api/visits/" + uuid4().hex + "/question-answer-open", opened).status_code == 404
    assert send(patient, route, {**opened, "version": "1"}).status_code == 404
    assert send(patient, route, {**opened, "revision": "2"}).status_code == 404
    assert patient.get(path).json()["inbox"]["opened_answer"] is None
    assert send(patient, route, opened).json() == {"opened": True}
    assert send(patient, route, opened).json() == {"opened": True}
    assert patient.get(path).json()["inbox"]["opened_answer"] == 2
    assert "opened_answer" not in nurse.get(path).json()["inbox"]
    assert message(patient, "ask", 2, "第二条合成留言。").is_success
    assert message(nurse, "answer", 3, "已经收到合成留言。").is_success
    assert patient.get(path).json()["inbox"]["opened_answer"] == 2
    assert send(doctor, path + "/cancel", {"revision": "1"}).is_success
    assert send(patient, route, {**opened, "version": "4"}).json() == {"opened": True}
    assert patient.get(path).json()["inbox"]["opened_answer"] == 4
    assert send(patient, route, opened).json() == {"opened": True}
    assert patient.get(path).json()["inbox"]["opened_answer"] == 4
    with scheduler.store.tx() as db:
        assert db.execute(
            "SELECT count(*) FROM followup_question_reply_opens WHERE visit_id=?", (visit,),
        ).fetchone()[0] == 2


def test_question_inbox_projects_changed_task_and_role_without_reading_hospital(team, cadence):
    patient, nurse, doctor, terminal, path, visit, _, source = team
    _, move, _ = cadence
    move(0, 10)

    def hint(state):
        return {"X-Continu-Inbox": str(state["revision"]) + ":" + state["marker"]}

    def poll(client, state):
        response = client.get(path + "/cadence", headers=hint(state))
        assert response.is_success
        return response.json()

    initial = patient.get(path).json()["inbox"]
    assert initial["question"] is None and "doctor" not in initial
    assert "inbox" not in poll(patient, initial)
    assert terminal.get(path + "/cadence", headers=hint(initial)).status_code == 403
    ask = {"action": "ask", "revision": "1", "version": "0", "request_id": uuid4().hex, "detail": "合成协助问题。"}
    assert send(patient, path + "/action", ask).is_success
    awaiting = poll(patient, initial)["inbox"]
    assert awaiting["question"] == 1 and awaiting["task"]["version"] == 1
    assert awaiting["task"]["status"] == "waiting" and not awaiting["escalated"]
    nurse_before = nurse.get(path).json()["inbox"]
    assert send(nurse, path + "/escalate", {"revision": "1", "version": "1", **staff_assignment(nurse, path)}).is_success
    routed = poll(patient, awaiting)["inbox"]
    assert routed["marker"] != awaiting["marker"] and routed["question"] == awaiting["question"]
    assert routed["escalated"] and routed["task"]["version"] == awaiting["task"]["version"]
    assert "transfer" not in routed["task"]["events"][0]
    assert poll(nurse, nurse_before)["inbox"]["task"]["events"][0]["transfer"]["author"] == "演练护士"
    assert "inbox" not in poll(patient, routed)

    doctor_id = staffing(terminal, visit)["doctor_id"]
    assert send(terminal, "/api/terminal/scope", {"account": doctor_id, "subject": "TEST-A", "label": ""}).is_success
    paused = poll(patient, routed)["inbox"]
    assert paused["escalated"] and not paused["doctor_available"] and paused["question"] == 1
    assert send(terminal, "/api/terminal/scope", {
        "account": doctor_id, "subject": "TEST-A", "label": "演练病人",
    }).is_success
    source["available"] = False
    answer = {"action": "answer", "revision": "1", "version": "1", "request_id": uuid4().hex, "detail": "合成接续答复。"}
    assert send(doctor, path + "/action", {**answer, **staff_assignment(doctor, path)}).is_success
    answered = poll(patient, paused)["inbox"]
    assert answered["task"]["status"] == "returned" and answered["task"]["version"] == 2
    assert answered["task"]["events"][-1]["answer_author"] == "演练医生"
    assert answered["task"]["events"][-1]["detail"] == answer["detail"]
    assert poll(patient, answered).get("inbox") is None

    source["available"] = True
    preview = send(doctor, path + "/preview-his", {"revision": "1"}).json()
    revised = {"revision": "1", "instruction": "合成新版。", "contact": "010-55550123",
               "kind": "check-appointment", "fingerprint": preview["fingerprint"]}
    assert send(doctor, path + "/refresh-his", revised).is_success
    newer = poll(patient, answered)["inbox"]
    assert newer["revision"] == 2 and "task" not in newer


def test_withdrawal_and_reassignment_preserve_open_cadence_tasks(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 18)
    original = status(nurse, path)["tasks"][0]
    assert send(doctor, path + "/cancel", {"revision": "1"}).is_success
    move(1, 18)
    assert status(patient, path)["today"] is None
    assert terminal.get("/api/terminal").json()["visits"][0]["contact_due"] == 1
    backup_id, backup = provision("nurse", "接班护士")
    with backup:
        assert backup.get(path + "/cadence").status_code == 404
        assert reassign(terminal, visit, "nurse", backup_id).is_success
        assert nurse.get(path + "/cadence").status_code == 404
        assigned = status(backup, path)["tasks"]
        assert len(assigned) == 1 and assigned[0]["basis"] != original["basis"]
        assert {**assigned[0], "basis": original["basis"]} == original
        assert act(backup, path, assigned[0], "contacted").is_success


def test_nurse_and_doctor_handoffs_keep_their_original_tasks_and_reply_history(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    contact = status(nurse, path)["tasks"][0]
    assert act(nurse, path, contact, "no_answer").is_success
    contact = status(nurse, path)["tasks"][0]
    end = move(4, 17, tick=False).date().isoformat()
    move(0, 17)
    assert book(nurse, path, contact, end + "T17:30").is_success
    for day in (1, 2):
        move(day, 10)
        assert report(patient, path, "worse", f"第 {day} 天合成近况变差。").is_success
    review = next(task for task in status(doctor, path)["tasks"] if task["kind"] == "trend")
    assert act(doctor, path, review, "reviewed", message="旧医生的合成回复。此处仅用于交班验证。").is_success
    prior = status(patient, path)["replies"][0]
    assert send(patient, path + "/cadence/reply-receipt", {"reply": prior["id"]}).is_success
    receipt = status(patient, path)["replies"][0]
    day_three = move(3, 8).date().isoformat()
    old_schedule = status(doctor, path)["schedule"]["id"]
    assert send(doctor, path + "/cadence", {**fields, "schedule": str(old_schedule), "starts": day_three, "ends": end}).is_success
    for day in (3, 4):
        move(day, 10)
        assert report(patient, path, "worse", f"第 {day} 天合成近况变差。").is_success
    before = status(doctor, path)["tasks"]
    waiting = {task["kind"]: task for task in before if not task["closed_at"]}
    assert waiting.keys() == {"contact", "trend"}
    assert waiting["contact"]["id"] == contact["id"] and waiting["contact"]["callback_planned"]

    backup_nurse, next_nurse = provision("nurse", "下一班护士")
    backup_doctor, next_doctor = provision("doctor", "下一班医生")
    with next_nurse, next_doctor:
        base = staffing(terminal, visit)
        assert send(terminal, "/api/terminal/reassign", {
            "visit": visit, "nurse": backup_nurse, "basis": base["nurse_basis"], "request_id": uuid4().hex,
        }).is_success
        assert send(terminal, "/api/terminal/reassign-doctor", {
            "visit": visit, "doctor": backup_doctor, "basis": base["doctor_basis"], "request_id": uuid4().hex,
        }).is_success
        for previous in (nurse, doctor):
            assert previous.get(path + "/cadence").status_code == 404
        assert act(nurse, path, waiting["contact"], "contacted").status_code == 404
        assert act(doctor, path, waiting["trend"], "reviewed").status_code == 404
        assert act(next_doctor, path, waiting["contact"], "contacted").status_code == 403
        assert act(next_nurse, path, waiting["trend"], "reviewed").status_code == 403
        for next_owner in (next_nurse, next_doctor):
            state = status(next_owner, path)
            assert state["replies"] == [receipt]
            tasks = {task["kind"]: task for task in state["tasks"]}
            assert tasks["contact"]["basis"] != waiting["contact"]["basis"]
            assert [{**task, "basis": waiting["contact"]["basis"]} if task["kind"] == "contact" else task
                    for task in state["tasks"]] == before
        assert act(next_nurse, path, waiting["contact"], "contacted").status_code == 409
        assert act(next_nurse, path, tasks["contact"], "contacted").is_success
        assert act(next_doctor, path, waiting["trend"], "reviewed", message="新医生署名的合成回复。").is_success
    visible = status(patient, path)
    assert "tasks" not in visible
    assert visible["replies"][1] == receipt
    assert visible["replies"][0]["author"] == "下一班医生"
    assert terminal.get(path + "/cadence").status_code == 403
    operations = staffing(terminal, visit)
    assert operations["contact_due"] == operations["trend_due"] == 0
    assert "replies" not in operations and "tasks" not in operations


def test_pausing_after_staffed_day_stops_future_prompts(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 12)
    assert status(patient, path)["today"]["stage"] == "reminded"
    schedule_id = str(status(doctor, path)["schedule"]["id"])
    assert send(doctor, path + "/cadence/pause", {"revision": "1", "schedule": schedule_id}).is_success
    move(2, 19)
    assert status(patient, path)["today"] is None
    assert not status(nurse, path)["tasks"]


def test_new_appointment_revision_stops_old_prompts_but_preserves_existing_work(team, cadence):
    patient, nurse, doctor, terminal, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    original = status(nurse, path)["tasks"][0]
    preview = send(doctor, path + "/preview-his", {"revision": "1"}).json()
    assert send(doctor, path + "/refresh-his", {
        "revision": "1", "fingerprint": preview["fingerprint"], "kind": "check-appointment",
        "contact": "010-55550123，工作日 9–17 点", "instruction": "已修改的合成出院说明。",
    }).is_success
    move(1, 19)
    assert status(doctor, path)["schedule"]["needs_resign"]
    assert status(patient, path)["today"] is None
    assert status(nurse, path)["tasks"] == [original]
    assert terminal.get("/api/terminal").json()["visits"][0]["contact_due"] == 1


@pytest.mark.parametrize("transition", ["resign", "pause", "replace", "withdraw"])
def test_elapsed_signed_checkin_survives_worker_outage_and_plan_transition(team_on_controlled_clock, cadence, transition):
    patient, nurse, doctor, terminal, path, visit, *_ = team_on_controlled_clock
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    last_tick = stamp(move(0, 16))
    assert status(patient, path)["today"]["stage"] == "reminded"
    original = status(doctor, path)["schedule"]["id"]
    now = move(1, 10, tick=False)
    assert status(nurse, path)["tasks"] == []

    if transition == "resign":
        result = send(doctor, path + "/cadence", {**fields, "schedule": str(original), "starts": now.date().isoformat()})
    elif transition == "pause":
        result = send(doctor, path + "/cadence/pause", {"revision": "1", "schedule": str(original)})
    elif transition == "replace":
        preview = send(doctor, path + "/preview-his", {"revision": "1"}).json()
        result = send(doctor, path + "/refresh-his", {
            "revision": "1", "fingerprint": preview["fingerprint"], "kind": "check-appointment",
            "contact": "010-55550123，工作日 9–17 点", "instruction": "调度中断后更新的合成出院说明。",
        })
    else:
        result = send(doctor, path + "/cancel", {"revision": "1"})
    assert result.is_success

    first = terminal.get("/api/terminal").json()
    assert first["cadence_health"]["last_tick"] == last_tick and first["cadence_health"]["stalled"]
    assert staffing(terminal, visit)["contact_due"] == 1
    tasks = status(nurse, path)["tasks"]
    assert len(tasks) == 1
    task = tasks[0]
    assert (task["day"], task["last_day"], task["missing"], task["reason"]) == (fields["starts"], fields["starts"], 1, "missed")
    assert status(patient, path)["callback"] == {"state": "pending"}

    scheduler.tick()
    scheduler.tick()
    assert status(nurse, path)["tasks"] == tasks
    if transition == "resign":
        active = status(patient, path)
        assert active["today"]["stage"] == "due"
        assert respond(patient, path, active, "same").is_success
        assert status(nurse, path)["tasks"] == tasks
    else:
        move(3, 19)
        assert status(nurse, path)["tasks"] == tasks
    assert act(nurse, path, task, "contacted").is_success
    assert all(row["contact_due"] == 0 for row in terminal.get("/api/terminal").json()["visits"] if row["id"] == visit)


@pytest.mark.parametrize("activity,reason", [
    ("first-invite", "not_invited"), ("first-open", "unopened"), ("rotate-opened", "missed"),
])
def test_late_invitation_activity_keeps_the_elapsed_cutoff_reason(cadence, activity, reason):
    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成签到医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成邀请患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (first + timedelta(days=4)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    if activity != "first-invite":
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
    if activity == "rotate-opened":
        store.detail(patient, visit)
    move(0, 16)
    assert not scheduler.status(nurse, visit)["tasks"]
    move(1, 10, tick=False)
    if activity == "first-open":
        store.detail(patient, visit)
    else:
        store.release_invitation(nurse, visit, 1, uuid4().hex)

    scheduler.tick()
    scheduled = scheduler.status(nurse, visit)["tasks"]
    assert len(scheduled) == 1
    task = scheduled[0]
    assert (task["day"], task["last_day"], task["reason"]) == (first.isoformat(), first.isoformat(), reason)
    assert task["missing"] == 1 and task["closed_at"] is None
    scheduler.tick()
    assert scheduler.status(nurse, visit)["tasks"] == scheduled


def test_same_day_schedule_edit_carries_patient_reply_or_already_asked_question(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 13)
    opened = status(doctor, path)
    assert opened["today"]["stage"] == "reminded"
    updated = {**fields, "schedule": str(opened["schedule"]["id"]), "reminder": "14:00"}
    assert send(doctor, path + "/cadence", updated).is_success
    assert status(patient, path)["today"]["stage"] == "reminded"
    assert report(patient, path, "same").is_success
    changed = {**updated, "schedule": str(status(doctor, path)["schedule"]["id"]), "cutoff": "18:00"}
    assert send(doctor, path + "/cadence", changed).is_success
    move(0, 19)
    assert status(patient, path)["today"]["stage"] == "answered"
    assert status(nurse, path)["tasks"] == []


@pytest.mark.parametrize("off_day_report", [False, True])
def test_alternate_days_do_not_generate_unscheduled_callback_and_consider_intervening_reports(team, cadence, off_day_report):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", {**fields, "repeat": "alternate"}).is_success
    assert patient.get(path).is_success
    move(0, 10)
    assert report(patient, path, "worse").is_success
    move(1, 18)
    if off_day_report:
        assert report(patient, path, "better").is_success
    off_day = status(patient, path)
    assert off_day["today"] is None
    assert off_day["next"]["day"] == (datetime.fromisoformat(fields["starts"]).date() + timedelta(days=2)).isoformat()
    assert status(nurse, path)["tasks"] == []
    move(2, 10)
    assert report(patient, path, "worse").is_success
    assert len(status(doctor, path)["tasks"]) == (0 if off_day_report else 1)


def test_after_midnight_correction_preserves_old_observation_day_and_blocks_stale_doctor_review(team, cadence):
    patient, nurse, doctor, terminal, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    first = report(patient, path, "worse", "首日患者原话。").json()["id"]
    move(1, 23, 57)
    second = report(patient, path, "worse", "这是误选时的原话。").json()["id"]
    for report_id in (first, second):
        assert nurse_checkin_action(nurse, path, "review", {"checkin": report_id}).is_success
    before = status(doctor, path)["tasks"][0]
    assert before["kind"] == "trend" and before["basis"] == ""

    move(2, 0, 3)
    text = "我把选项点错了，情况差不多。"
    assert amend(nurse, path, second, "same", text).status_code == 403
    assert amend(patient, path, uuid4().hex, "same", text).status_code == 404
    emergency = amend(patient, path, second, "worse", "突然喘不上气")
    assert "120" in emergency.json()["notice"]["text"]
    key = uuid4().hex
    fixed = amend(patient, path, second, "same", text, request_id=key)
    assert fixed.status_code == 201
    assert amend(patient, path, second, "same", text, request_id=key).json() == fixed.json()
    assert amend(patient, path, second, "same", "改成别的", request_id=key).status_code == 409
    assert status(patient, path)["today"]["stage"] == "upcoming"
    patient_history = patient.get(path + "/checkins").json()
    assert patient_history["counts"] == {"worse": 1, "same": 1}
    original = next(item for item in patient_history["entries"] if item["id"] == second)
    assert original["body"] == text and original["original_body"] == "这是误选时的原话。"
    assert original["original_reviewed_at"] and not original["reviewed_at"]
    assert len(original["amendments"]) == 1
    assert nurse_checkin_action(nurse, path, "review", {"checkin": second}).is_success
    assert nurse.get("/api/visits").json()["visits"][0]["amended_checkins"] == 1
    assert text not in terminal.get("/api/terminal").text
    assert act(doctor, path, before, "reviewed", message="合成草稿。").status_code == 409

    move(2, 10)
    assert respond(patient, path, status(patient, path), "worse").is_success
    tasks = [task for task in status(doctor, path)["tasks"] if task["kind"] == "trend"]
    assert len(tasks) == 1
    after = tasks[0]
    assert after["id"] == before["id"] and after["basis"] != before["basis"] and not after["closed_at"]
    evidence = after["evidence"][-1]
    assert evidence["trend"] == "worse" and evidence["body"] == "这是误选时的原话。"
    assert evidence["correction"]["trend"] == "same" and evidence["correction"]["body"] == text
    assert act(doctor, path, after, "reviewed", message="看到了更正。").is_success
    assert status(patient, path)["replies"][0]["message"] == "看到了更正。"
    assert amendment_action(nurse, path, second, fixed.json()["id"], "review").is_success
    assert nurse.get("/api/visits").json()["visits"][0]["amended_checkins"] == 0


@pytest.mark.parametrize("action", ["review", "refer"])
def test_original_nurse_action_cannot_apply_after_patient_correction(team, action):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    original = report(patient, path, "worse", "原始的合成近况。").json()["id"]
    pointer = {"checkin": original, **staff_assignment(nurse, path)}
    assert nurse.get(path + "/checkins").json()["entries"][0]["amendment_id"] is None
    correction = amend(patient, path, original, "same", "患者已更正原选项。").json()["id"]
    stale = send(nurse, path + "/checkins/" + action, pointer)
    assert stale.status_code == 409 and stale.json()["code"] == "checkin_changed"
    entry = patient.get(path + "/checkins").json()["entries"][0]
    assert not entry["original_reviewed_at"] and not entry["referred_at"] and not entry["doctor_pending"]
    assert amendment_action(doctor, path, original, correction, "reply", "未转交的合成回复。").status_code == 409
    assert amendment_action(nurse, path, original, correction, action).is_success
    assert send(nurse, path + "/checkins/" + action, pointer).status_code == 409
    assert patient.get(path + "/checkins").json()["entries"][0]["doctor_pending"] == (action == "refer")

    another = report(patient, path, "worse", "先处理后更正的合成近况。").json()["id"]
    assert nurse_checkin_action(nurse, path, action, {"checkin": another}).is_success
    assert amend(patient, path, another, "same", "处理后的患者更正。").is_success
    assert send(nurse, path + "/checkins/" + action, {"checkin": another, **staff_assignment(nurse, path)}).is_success
    successor, incoming = provision("nurse", "合成接班护士")
    with incoming:
        assert reassign(terminal, visit, "nurse", successor).is_success
        assert send(nurse, path + "/checkins/" + action, {"checkin": another}).status_code == 404
        assert nurse_checkin_action(incoming, path, action, {"checkin": another}).status_code == 409


def test_manual_doctor_handoff_survives_newer_correction_and_retains_previous_replies(team):
    patient, nurse, doctor, terminal, path, *_ = team
    original = report(patient, path, "worse", "原记录。").json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": original}).is_success
    first = amend(patient, path, original, "same", "第一版更正。").json()["id"]
    assert send(doctor, path + "/checkins/reply", {"checkin": original, "body": "旧页面的回复。"}).status_code == 409
    assert amendment_action(doctor, path, original, first, "reply", "第一版回复。").is_success
    second = amend(patient, path, original, "better", "第二版更正。", previous=first).json()["id"]
    assert amendment_action(nurse, path, original, second, "refer").is_success
    third = amend(patient, path, original, "unsure", "第三版更正。", previous=second).json()["id"]
    assert amend(patient, path, original, "worse", "旧标签页另一次提交。", previous=second).status_code == 409
    assert amendment_action(doctor, path, original, second, "reply", "旧页面的回复。").status_code == 409
    assert doctor.get("/api/visits").json()["visits"][0]["referred_checkins"] == 1
    assert amendment_action(doctor, path, original, third, "reply", "第三版回复。").is_success
    entry = patient.get(path + "/checkins").json()["entries"][0]
    assert [(item["id"], item["reply"]) for item in entry["amendments"]] == [
        (third, "第三版回复。"), (second, None), (first, "第一版回复。"),
    ]
    pointers = status(patient, path)["direct_replies"]
    assert {(row["checkin"], row["amendment"]) for row in pointers} == {(original, third), (original, first)}
    assert terminal.get("/api/terminal").json()["visits"][0]["referred_checkins"] == 0
    assert "第三版更正" not in terminal.get("/api/terminal").text


def test_late_amendment_reply_stays_visible_outside_weekly_report_window(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    _, move, _ = cadence
    move(0, 10)
    report_id = report(patient, path, "worse", "原始的合成近况。").json()["id"]
    version = amend(patient, path, report_id, "same", "更正说明。").json()["id"]
    assert amendment_action(nurse, path, report_id, version, "refer").is_success
    move(9, 10)
    assert amendment_action(doctor, path, report_id, version, "reply", "现在处理更正。").is_success
    view = patient.get(path + "/checkins").json()
    assert view["counts"] == {} and len(view["entries"]) == 1
    assert view["entries"][0]["amendments"][0]["reply"] == "现在处理更正。"


def test_later_checkin_uses_amended_trend_and_pins_amendment_time_in_its_evidence(team, cadence):
    patient, _, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    original = report(patient, path, "same", "前一天的原话。").json()["id"]
    amendment_time = move(1, 8)
    fixed = amend(patient, path, original, "worse", "更正前一天的观察。").json()["id"]
    assert all(task["kind"] != "trend" for task in status(doctor, path)["tasks"])
    move(1, 9)
    assert respond(patient, path, status(patient, path), "worse").is_success
    task = next(task for task in status(doctor, path)["tasks"] if task["kind"] == "trend")
    evidence = task["evidence"][0]
    assert evidence["day"] == fields["starts"] and evidence["id"] == original
    assert evidence["captured_amendment"] == fixed and evidence["captured_at"] == stamp(amendment_time)
    assert evidence["body"] == "更正前一天的观察。" and "correction" not in evidence


def test_patient_pause_survives_downtime_and_preserves_preexisting_callback(team, cadence, tmp_path):
    patient, nurse, doctor, terminal, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 18)
    original = status(nurse, path)["tasks"][0]
    assert act(nurse, path, original, "no_answer").is_success
    day_two = move(1, 9)
    cutoff_day = (day_two.date() + timedelta(days=1)).isoformat()
    assert send(nurse, path + "/cadence/callback", {
        "task": original["id"], "time": cutoff_day + "T16:00", "request_id": uuid4().hex,
        "basis": status(nurse, path)["tasks"][0]["basis"],
    }).is_success
    card = status(patient, path)
    assert card["today"]["stage"] == "due"
    assert pause_patient(nurse, path, card["schedule"], cutoff_day).status_code == 403
    key = uuid4().hex
    assert pause_patient(patient, path, card["schedule"], cutoff_day, key).is_success
    assert pause_patient(patient, path, card["schedule"], cutoff_day, key).is_success
    assert pause_patient(patient, path, card["schedule"], fields["ends"], key).status_code == 409
    paused = status(patient, path)
    assert paused["patient_pause"]["id"] == key and paused["today"]["stage"] == "paused"
    assert paused["next"]["day"] == fields["ends"]
    booked_at = status(nurse, path)["tasks"][0]["next_callback"]
    assert paused["callback"] == {"state": "planned", "at": booked_at}
    assert respond(patient, path, card, "worse").status_code == 409
    assert send(patient, path + "/cadence/skip", {"schedule": str(card["schedule"]["id"]),
                                                 "day": card["today"]["day"]}).status_code == 409
    assert report(patient, path, "worse", "暂停期间自愿补充的合成近况。").is_success
    assert status(patient, path)["today"]["stage"] == "paused"
    assert nurse.get(path + "/checkins").json()["entries"][0]["body"] == "暂停期间自愿补充的合成近况。"
    assert "120" in report(patient, path, "worse", "突然呼吸困难").json()["notice"]["text"]

    now = move(3, 9, tick=False)
    with TestClient(create_pilot_app(tmp_path / "team.sqlite", origin=ORIGIN), base_url=ORIGIN):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if terminal.get("/api/terminal").json()["cadence_health"]["last_tick"] == stamp(now):
                break
            time.sleep(0.01)
        else:
            pytest.fail("Restarted scheduler did not process due slots")
    after = status(patient, path)
    assert after["patient_pause"] is None and after["today"]["stage"] == "due"
    assert after["callback"] == {"state": "awaiting_result", "at": booked_at}
    tasks = status(nurse, path)["tasks"]
    assert len(tasks) == 1 and tasks[0]["id"] == original["id"] and tasks[0]["missing"] == 1
    assert tasks[0]["last_attempt"] and tasks[0]["next_callback"]
    assert respond(patient, path, after, "worse").is_success
    assert [task["kind"] for task in status(doctor, path)["tasks"]] == ["contact"]


@pytest.mark.parametrize("worker_first", [False, True])
def test_voluntary_report_can_close_missed_contact_without_counting_toward_review(team, cadence, worker_first):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    assert respond(patient, path, status(patient, path), "worse").is_success

    move(1, 16)
    day = move(1, 18, tick=worker_first).date().isoformat()
    assert len(status(nurse, path)["tasks"]) == int(worker_first)
    current = status(patient, path)
    assert pause_patient(patient, path, current["schedule"], day).is_success
    assert report(patient, path, "worse", "暂停期间主动补充的合成近况。").is_success
    move(1, 19)
    assert status(patient, path)["callback"] is None
    contacts = status(nurse, path)["tasks"]
    assert len(contacts) == 1 and contacts[0]["day"] == day and contacts[0]["outcome"] == "reported"

    resumed_day = move(2, 10).date().isoformat()
    assert respond(patient, path, status(patient, path), "worse").is_success
    assert not any(task["kind"] == "trend" for task in status(doctor, path)["tasks"])
    move(3, 10)
    assert respond(patient, path, status(patient, path), "worse").is_success
    review = next(task for task in status(doctor, path)["tasks"] if task["kind"] == "trend")
    assert [entry["day"] for entry in review["evidence"]] == [resumed_day, fields["ends"]]


@pytest.mark.parametrize("hour,expected", [(8, "due"), (10, "paused")])
def test_manual_resume_waits_for_the_next_prompt_and_survives_resigning(team, cadence, hour, expected):
    patient, _, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, hour)
    old = status(patient, path)
    assert pause_patient(patient, path, old["schedule"], fields["ends"]).is_success
    paused = status(patient, path)
    assert paused["today"]["stage"] == "paused"
    fields["schedule"] = str(old["schedule"]["id"])
    assert send(doctor, path + "/cadence", fields).is_success
    assert status(patient, path)["patient_pause"]["id"] == paused["patient_pause"]["id"]
    key = uuid4().hex
    assert resume_patient(patient, path, paused["patient_pause"], key).is_success
    assert resume_patient(patient, path, paused["patient_pause"], key).is_success
    move(0, 10)
    fresh = status(patient, path)
    assert fresh["today"]["stage"] == expected and fresh["patient_pause"] is None
    assert respond(patient, path, old, "same").status_code == 409
    if expected == "paused":
        assert respond(patient, path, fresh, "same").status_code == 409
    move(1, 9)
    assert status(patient, path)["today"]["stage"] == "due"


def test_patient_resume_cannot_restart_a_doctor_paused_plan(team, cadence):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    state = status(patient, path)
    assert pause_patient(patient, path, state["schedule"], fields["ends"]).is_success
    paused = status(patient, path)["patient_pause"]
    assert send(doctor, path + "/cadence/pause", {"revision": "1", "schedule": str(state["schedule"]["id"])}).is_success
    assert resume_patient(patient, path, paused).is_success
    move(2, 18)
    assert status(patient, path)["patient_pause"] is None
    assert status(patient, path)["today"] is None
    assert status(nurse, path)["tasks"] == []


@pytest.mark.parametrize("after_resume_report", [False, True])
def test_resigning_cannot_backfill_a_report_volunteered_during_patient_pause(team, cadence, after_resume_report):
    patient, _, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 7)
    old = status(patient, path)
    assert pause_patient(patient, path, old["schedule"], fields["ends"]).is_success
    move(0, 7, 15)
    assert report(patient, path, "worse", "暂停期间自愿补录。").is_success
    move(0, 8)
    assert resume_patient(patient, path, status(patient, path)["patient_pause"]).is_success
    if after_resume_report:
        move(0, 8, 15)
        assert report(patient, path, "same", "提前恢复后主动填报。").is_success
    move(0, 8, 30)
    replacement = {**fields, "schedule": str(old["schedule"]["id"])}
    assert send(doctor, path + "/cadence", replacement).is_success
    move(0, 9)
    assert status(patient, path)["today"]["stage"] == ("answered" if after_resume_report else "due")
    assert any(entry["body"] == "暂停期间自愿补录。" for entry in patient.get(path + "/checkins").json()["entries"])


def test_resigned_future_prompt_does_not_inherit_the_prompt_of_a_retired_occurrence(team, cadence):
    patient, _, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    old = status(patient, path)
    assert old["today"]["stage"] == "due"
    assert pause_patient(patient, path, old["schedule"], fields["ends"]).is_success
    move(0, 11)
    assert resume_patient(patient, path, status(patient, path)["patient_pause"]).is_success
    assert status(patient, path)["today"]["stage"] == "paused"
    revised = {**fields, "schedule": str(old["schedule"]["id"]), "prompt": "13:00", "reminder": "15:00"}
    assert send(doctor, path + "/cadence", revised).is_success
    move(0, 12)
    assert status(patient, path)["today"]["stage"] == "upcoming"
    move(0, 13)
    assert status(patient, path)["today"]["stage"] == "due"


@pytest.mark.parametrize("worker_first", [False, True])
def test_pause_at_cutoff_serializes_with_worker_without_mutating_committed_work(team, cadence, worker_first):
    patient, nurse, doctor, _, path, *_ = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 9)
    state = status(patient, path)
    now = move(0, 17, tick=False)
    if worker_first:
        scheduler.tick(now)
    before = status(nurse, path)["tasks"]
    assert len(before) == int(worker_first)
    assert pause_patient(patient, path, state["schedule"], state["today"]["day"]).is_success
    scheduler.tick(now)
    assert status(nurse, path)["tasks"] == before


def test_completed_scheduled_response_keeps_exact_retry_receipt_after_pause(team, cadence):
    patient, _, doctor, _, path, *_ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    state = status(patient, path)
    key = uuid4().hex
    sent = respond(patient, path, state, "same", request_id=key)
    assert sent.status_code == 201
    assert pause_patient(patient, path, state["schedule"], fields["ends"]).is_success
    assert respond(patient, path, state, "same", request_id=key).json() == sent.json()
    assert respond(patient, path, state, "same").status_code == 409
