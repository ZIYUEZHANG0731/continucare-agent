from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_discharge import ORIGIN, send
from test_patient_plan_history import plan
from test_patient_question_history import answer, ask, publish

from continucare_v2.patient_plan_history import (
    issue_plan_display_proof,
    record_plan_display,
)
from continucare_v2.patient_timeline import TIMELINE_LIMIT, PatientTimeline
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_report_drafts import PatientReportDrafts
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.previsit import Previsit
from continucare_v2.store import WorkflowError


def test_timeline_preserves_patient_versions_and_signed_replies_without_opening_them(tmp_path):
    store = PilotStore(tmp_path / "report-timeline.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite)
    timeline = PatientTimeline(store)
    scope, initial = timeline.read(patient, visit, 1)

    checkin = store.record_checkin(patient, visit, 1, "same", "same", uuid4().hex)
    store.refer_checkin(nurse, visit, checkin)
    store.reply_checkin(doctor, visit, checkin, "合成原近况的署名回复。")
    first = store.amend_checkin(patient, visit, checkin, "", "worse", "合成第一次更正。", uuid4().hex)
    latest = store.amend_checkin(patient, visit, checkin, first, "better", "合成第二次更正。", uuid4().hex)
    store.act_on_amendment(nurse, visit, checkin, latest, "refer", "")
    store.act_on_amendment(doctor, visit, checkin, latest, "reply", "合成第二次更正的署名回复。")

    again, result = timeline.read(patient, visit, 1)
    assert again == scope == timeline.read(store.login(invite), visit, 1)[0]
    assert PatientTimeline(store, "unrelated-hospital").read(patient, visit, 1) == (scope, result)
    assert timeline.read(patient, visit, 1) == (scope, result)
    assert initial["snapshot"] != result["snapshot"]
    assert len(scope) == len(result["snapshot"]) == 64 and scope not in str(result)
    assert not result["more"] and result["revision"] == 1
    events = {event["text"]: event for event in result["events"]}
    assert len({event["id"] for event in result["events"]}) == len(result["events"])
    assert checkin not in str(result) and latest not in str(result)
    dates = [datetime.fromisoformat(event["at"]) for event in result["events"]]
    assert dates == sorted(dates, reverse=True)
    assert events["same"]["kind"] == "report" and events["same"]["status"] == "obsolete"
    assert events["same"]["title"] == "提交近况 · 差不多"
    assert events["合成第一次更正。"]["status"] == "obsolete"
    assert events["合成第二次更正。"]["status"] == "current"
    assert events["合成原近况的署名回复。"]["status"] == "obsolete"
    assert events["合成第二次更正的署名回复。"]["source"] == "医生 · 合成签发医生"
    args = (patient, visit, 1)
    assert [event["text"] for event in timeline.read(*args, kinds=("report", "correction"), current_only=True)[1]["events"]] == [
        "合成第二次更正。",
    ]
    assert [event["text"] for event in timeline.read(*args, kinds=("reply",), current_only=True)[1]["events"]] == [
        "合成第二次更正的署名回复。",
    ]
    with store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_checkin_reply_opens").fetchone()[0] == 0


def test_plan_replacement_excludes_prior_signatures_but_keeps_later_replies_to_retained_reports(cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    move(0, 8)
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite)
    timeline = PatientTimeline(store)
    first, second = [
        store.record_checkin(patient, visit, 1, "same", body, uuid4().hex)
        for body in ("合成首次近况。", "合成待回复近况。")
    ]
    for checkin in (first, second):
        store.refer_checkin(nurse, visit, checkin)
    original = "原安排请带上身份证。"
    amended = "更正后还请带上报告。"
    store.reply_checkin(doctor, visit, first, original)
    correction = store.amend_checkin(patient, visit, first, "", "better", "合成更正。", uuid4().hex)
    store.act_on_amendment(nurse, visit, first, correction, "refer", "")
    store.act_on_amendment(doctor, visit, first, correction, "reply", amended)
    # The clock is fixed. A prior signature can share the replacement's timestamp.
    store.replace(doctor, visit, 1, False, plan(6))
    args = patient, visit, 2
    _, history = timeline.read(*args, kinds=("reply",))
    assert {row["text"]: row["status"] for row in history["events"]} == {original: "obsolete", amended: "previous"}
    assert not timeline.read(*args, kinds=("reply",), current_only=True)[1]["events"]

    move(0, 9)
    current = "新安排请带上复诊卡。"
    store.reply_checkin(doctor, visit, second, current)
    _, fresh = timeline.read(*args, kinds=("reply",), current_only=True)
    assert [row["text"] for row in fresh["events"]] == [current]


def test_timeline_only_reads_shown_prior_plan_and_opened_question_in_the_same_invitation(tmp_path):
    store = PilotStore(tmp_path / "receipt-timeline.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite)
    timeline = PatientTimeline(store)
    initial_day = store.detail(patient, visit, record_open=False)["appointment"]
    ask(store, patient, visit, "合成已查看的留言原文。")
    first = answer(store, doctor, nurse, visit, "合成已查看的留言署名回复。")
    inbox = store.detail(patient, visit, history_namespace="")["inbox"]
    assert isinstance(inbox, dict)
    proof = inbox["answer_open_proof"]
    ask(store, patient, visit, "合成未查看的留言原文。")
    answer(store, doctor, nurse, visit, "合成未查看的留言署名回复。")
    scope, current = timeline.read(patient, visit, 1)
    assert len([event for event in current["events"] if event["kind"] == "question_reply"]) == 2
    with store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_question_reply_opens").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM followup_plan_displays").fetchone()[0] == 0

    plan_proof = issue_plan_display_proof(store, patient, visit, 1, "")["plan_display_proof"]
    record_plan_display(store, patient, visit, 1, plan_proof, "")
    store.open_question_answer(patient, visit, 1, int(first["version"]), proof=proof)
    store.replace(doctor, visit, 1, False, plan(6))
    renewed_scope, data = timeline.read(patient, visit, 2)
    events = {event["text"]: event for event in data["events"]}
    assert renewed_scope == scope
    assert events[initial_day]["status"] == "previous"
    assert events["合成已查看的留言署名回复。"]["status"] == "previous"
    assert "合成已查看的留言原文。" in events
    assert "合成未查看的留言署名回复。" not in events
    assert "合成未查看的留言原文。" not in events

    replacement = store.release_invitation(nurse, visit, 2, uuid4().hex)
    assert replacement
    replacement_patient = store.login(replacement)
    reissued_scope, latest = timeline.read(replacement_patient, visit, 2)
    assert reissued_scope != scope
    assert [(event["kind"], event["status"]) for event in latest["events"]] == [("plan", "current")]
    other_visit, _, *_ = publish(store)
    assert other_visit
    for token, visit_id, revision, status in (
        (patient, visit, 2, 401), (replacement_patient, other_visit, 1, 404),
        (replacement_patient, visit, 1, 409), (doctor, visit, 2, 403),
    ):
        with pytest.raises(WorkflowError) as error:
            timeline.read(token, visit_id, revision)
        assert error.value.status == status
    store.withdraw(doctor, visit, 2)
    with pytest.raises(WorkflowError) as error:
        timeline.read(replacement_patient, visit, 2)
    assert error.value.status == 409


def test_timeline_reads_signed_previsit_milestones_and_only_draft_status(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "previsit-timeline.sqlite")
    visit, invite, doctor, _, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite)
    timeline = PatientTimeline(store)
    previsit = Previsit(store, None)
    visit_day = local_day() + timedelta(days=4)

    def start(revision, version):
        assignment = store.detail(doctor, visit)["reply_draft_scope"]
        return previsit.command(doctor, visit, "start", uuid4().hex, revision, version,
                                {"confirmed": "1", "assignment": assignment})

    def enter(revision, round_state, operation):
        return previsit.command(patient, visit, operation, uuid4().hex, revision, round_state["version"], {
            "round": round_state["round"], "reason": "合成诊前私密字段", "daily": "合成日常活动", "changes": "合成变化",
            "paper_text": "合成纸面资料", "paper_title": "合成报告", "paper_date": local_day().isoformat(), "remember": "1",
        })

    started = start(1, 0)
    saved = enter(1, started, "save")
    draft = PatientReportDrafts(store)
    draft.write(patient, visit, 1, 0, uuid4().hex, {
        "mode": "ordinary", "body": "合成未提交近况原文", "trend": "same", "prepared_day": local_day().isoformat(),
        "revision": 1, "origin_revision": 1,
    }, local_day())
    _, snapshot = timeline.read(patient, visit, 1)
    assert {(event["kind"], event["status"]) for event in snapshot["events"]} == {
        ("previsit", "saved"), ("report_draft", "saved"), ("plan", "current"),
    }
    submitted = enter(1, saved, "submit")
    monkeypatch.setattr("continucare_v2.previsit.local_day", lambda: visit_day)
    monkeypatch.setattr("continucare_v2.pilot_store.local_day", lambda: visit_day)
    signed = previsit.command(doctor, visit, "sign", uuid4().hex, 1, submitted["version"], {
        "round": started["round"], "confirmed": "1", "source": "paper", "note": "合成接诊医生签署原文。",
        "carry": "合成下次接诊带入内容", "assignment": store.detail(doctor, visit)["reply_draft_scope"],
    })
    store.replace(doctor, visit, 1, False, plan(7))
    second = start(2, signed["version"])
    enter(2, second, "save")
    _, snapshot = timeline.read(patient, visit, 2)
    events = [event for event in snapshot["events"] if event["kind"] == "previsit"]
    assert {event["status"] for event in events} == {"saved", "submitted", "signed"}
    signed_event = next(event for event in events if event["status"] == "signed")
    assert signed_event["text"] == "合成接诊医生签署原文。"
    assert signed_event["source"] == "医生 · 合成签发医生"
    assert signed_event["at"] == previsit.read(patient, visit)["history"][0]["at"]
    for hidden in ("合成诊前私密字段", "合成纸面资料", "合成下次接诊带入内容", "合成未提交近况原文"):
        assert hidden not in str(snapshot)


def test_timeline_never_projects_unverified_hospital_details_and_rechecks_grant(tmp_path):
    store = PilotStore(tmp_path / "bound-timeline.sqlite")
    namespace = "synthetic-hospital"
    day = (local_day() + timedelta(days=5)).isoformat()
    authority = {"namespace": namespace, "subject": "TEST-TIMELINE", "fingerprint": "synthetic",
                 "reference": "Appointment/Hidden", "slot": {"day": day, "time": "17:31", "place": "合成院内地点"}}
    visit, invite, doctor, _, _, nurse_id = publish(store, authority)
    assert visit and invite
    patient = store.login(invite)
    timeline = PatientTimeline(store, namespace)
    scope, result = timeline.read(patient, visit, 1)
    assert result["events"][0]["status"] == "unverified"
    for hidden in (day, "17:31", "合成院内地点", "Appointment/Hidden", authority["subject"], namespace):
        assert hidden not in str(result)
    with pytest.raises(WorkflowError) as error:
        PatientTimeline(store, "other-hospital").read(patient, visit, 1)
    assert error.value.status == 403

    store.set_hospital_scope(nurse_id, namespace, authority["subject"], "")
    with pytest.raises(WorkflowError) as error:
        timeline.read(patient, visit, 1)
    assert error.value.status == 403
    store.set_hospital_scope(nurse_id, namespace, authority["subject"], "合成重新授权")
    assert timeline.read(patient, visit, 1)[0] != scope
    store.withdraw(doctor, visit, 1)
    with pytest.raises(WorkflowError) as error:
        timeline.read(patient, visit, 1)
    assert error.value.status == 409


def test_timeline_bounds_the_feed_without_losing_recent_current_corrections(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "bounded-timeline.sqlite")
    visit, invite, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite)
    timeline = PatientTimeline(store)
    at = datetime.now().astimezone().isoformat()
    monkeypatch.setattr("continucare_v2.pilot_store.utc_now", lambda: at)
    checkin = store.record_checkin(patient, visit, 1, "same", "合成原近况。", uuid4().hex)
    parent = ""
    for index in range(TIMELINE_LIMIT + 2):
        parent = store.amend_checkin(patient, visit, checkin, parent, "same", f"合成更正 {index}。", uuid4().hex)
    args = (patient, visit, 1)
    first = timeline.read(*args)
    assert timeline.read(*args) == first
    snapshot = first[1]
    assert len(snapshot["events"]) == TIMELINE_LIMIT and snapshot["more"]
    assert snapshot["events"][0]["text"] == f"合成更正 {TIMELINE_LIMIT + 1}。"
    filtered = timeline.read(*args, kinds=("report", "correction"), current_only=True)[1]
    assert filtered["events"] == [snapshot["events"][0]] and not filtered["more"]


@pytest.mark.parametrize("replace_plan", [False, True])
def test_timeline_keeps_cadence_reply_after_a_report_correction_without_calling_it_current(cadence, replace_plan):
    fields, move, scheduler = cadence
    store = scheduler.store
    move(0, 8)
    visit, invite, doctor, _, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite)
    timeline = PatientTimeline(store)
    scheduler.sign(doctor, visit, fields)
    store.detail(patient, visit)
    first_day = move(0, 10).date().isoformat()
    schedule = scheduler.status(patient, visit)["schedule"]["id"]
    first = store.record_checkin(patient, visit, 1, "worse", "", uuid4().hex, (schedule, first_day))
    assert any(event["text"] == "患者选择「变重了」。" for event in timeline.read(patient, visit, 1)[1]["events"])
    move(1, 10)
    store.record_checkin(patient, visit, 1, "worse", "签到合成原话。", uuid4().hex)
    trend = next(task for task in scheduler.status(doctor, visit)["tasks"] if task["kind"] == "trend")
    signed = "合成签到复核署名回复。"
    scheduler.act(doctor, visit, trend["id"], "reviewed", uuid4().hex, signed, trend["basis"])
    args = (patient, visit, 1)
    _, current = timeline.read(*args, kinds=("cadence_reply",), current_only=True)
    assert [event["text"] for event in current["events"]] == [signed]
    with store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_cadence_reply_receipts").fetchone()[0] == 0

    if replace_plan:
        move(1, 11)
        store.replace(doctor, visit, 1, False, plan(6))
        args = (patient, visit, 2)
        _, replaced = timeline.read(*args, kinds=("cadence_reply",))
        assert [(event["text"], event["status"]) for event in replaced["events"]] == [(signed, "previous")]
        assert not timeline.read(*args, kinds=("cadence_reply",), current_only=True)[1]["events"]

    store.amend_checkin(patient, visit, first, "", "same", "合成改正签到。", uuid4().hex)
    _, historical = timeline.read(*args, kinds=("cadence_reply",))
    assert [(event["text"], event["status"]) for event in historical["events"]] == [(signed, "obsolete")]
    assert not timeline.read(*args, kinds=("cadence_reply",), current_only=True)[1]["events"]


def test_patient_timeline_http_reports_review_and_referral_without_exposing_staff_notes(cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    move(0, 8)
    visit, invite, _, nurse, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite)
    move(0, 9)
    checkin = store.record_checkin(patient, visit, 1, "worse", "合成原近况。", uuid4().hex)
    move(0, 10)
    store.review_checkin(nurse, visit, checkin)
    move(0, 11)
    store.refer_checkin(nurse, visit, checkin)
    move(0, 12)
    amendment = store.amend_checkin(patient, visit, checkin, "", "same", "合成更正。", uuid4().hex)
    move(0, 13)
    store.act_on_amendment(nurse, visit, checkin, amendment, "review", "")
    move(0, 14)
    store.act_on_amendment(nurse, visit, checkin, amendment, "refer", "")

    path = f"/api/visits/{visit}/timeline"
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as client:
        assert client.get(path, params={"revision": 1}).status_code == 401
        send(client, "/api/invite", {"code": invite}).raise_for_status()
        response = client.get(path, params={"revision": 1})
        response.raise_for_status()
        data = response.json()
    assert set(data) == {"revision", "events", "more", "snapshot", "bookmark", "team"}
    assert data["team"] is True
    events = [event for event in data["events"] if event["kind"] in {"report_review", "report_referral"}]
    assert [(event["title"], event["status"]) for event in events] == [
        ("更正已转交医生", "current"), ("更正已核对", "current"),
        ("原近况已转交医生", "obsolete"), ("原近况已核对", "obsolete"),
    ]
    assert "合成随访护士" not in response.text and all(event["kind"] != "reply" for event in data["events"])
