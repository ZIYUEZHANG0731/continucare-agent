from uuid import uuid4

import pytest
from test_followup_cadence import act, book, send
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team as team  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import change, staff_assignment
from test_ortho_previsit import command
from test_previsit_transfer_policy import SOURCES, TARGET, teach

from continucare_v2.previsit_transfer import TransferReview

CORE = {"reason": "合成来诊目标，保留在草稿原文。", "changes": "合成变化记录。", "daily": "合成日常活动情况。"}


def ask(client, path, question="今天先做什么？", revision="1"):
    return send(client, path + "/ask-plan", {"revision": revision, "question": question})


def start(doctor, path, specialty="orthopedics"):
    route = path + "/previsit"
    command(doctor, route, "start", doctor.get(route).json(), data={"confirmed": "1", "specialty": specialty},
            assignment=doctor.get(path).json()["reply_draft_scope"]).raise_for_status()


def save(patient, route, fields, operation="save"):
    receipt = command(patient, route, operation, patient.get(route).json(), data=fields)
    receipt.raise_for_status()
    return receipt.json()


def agenda(patient, path):
    cadence_response = patient.get(path + "/cadence")
    cadence_response.raise_for_status()
    state = cadence_response.json()
    assert patient.get(path + "/checkins").json()["cadence"]["next_action"] == state["next_action"]
    return state


def projected_step(patient, path, step):
    action = agenda(patient, path)["next_action"]
    assert action is not None and action["previsit_step"] == step
    assert action["target"] == "#orthopedic-previsit"
    assert ask(patient, path).json() == {**action, "today_action": True}
    return action


def test_unscheduled_patient_agenda_projects_private_draft_without_his(team_on_controlled_clock):
    patient, nurse, doctor, terminal, path, _, _, source = team_on_controlled_clock
    route = path + "/previsit"
    assert agenda(patient, path)["next_action"] is None
    assert not ask(patient, path).json().get("today_action")
    start(doctor, path, "respiratory")
    source["available"] = False
    reads = source["appointment_reads"]
    first = agenda(patient, path)["next_action"]
    saved = save(patient, route, {"reason": CORE["reason"]})
    state = agenda(patient, path)
    assert state["schedule"] is None
    assert state["next_action"] is not None, ask(patient, path).json()
    action = projected_step(patient, path, "changes")
    assert first["previsit_step"] == "reason" and first["target_label"] == "开始填写诊前资料"
    assert first["source"].startswith("预问诊 · 20") and first["source"].endswith(" 发起 · 呼吸科")
    assert action["target_label"] == "继续填写诊前资料"
    assert action["previsit_round"] == saved["round"] and action["previsit_version"] == saved["version"]
    assert action["previsit_revision"] == 1
    assert action["source"].startswith("诊前草稿 · 20") and action["source"].endswith(" 保存 · 呼吸科")
    assert action["answer"] == patient.get(route).json()["agent"]["summary"]
    assert CORE["reason"] not in str(state) and CORE["reason"] not in ask(patient, path).text
    mixed = ask(patient, path, "今天先做什么，伤口比昨天更红。").json()["replies"]
    assert mixed[0]["previsit_step"] == "changes" and mixed[1]["source_url"]
    assert mixed[1]["report"] == "伤口比昨天更红。"
    for staff in (nurse, doctor, terminal):
        assert ask(staff, path).status_code == 403
        assert "previsit_step" not in staff.get(path + "/cadence").text
    assert ask(patient, path, revision="2").status_code == 409
    assert source["appointment_reads"] == reads


def test_patient_agenda_moves_through_paper_review_and_submission(team_on_controlled_clock, cadence):
    patient, _, doctor, _, path, *_ = team_on_controlled_clock
    _, move, _ = cadence
    day = move(0, 10).date().isoformat()
    route = path + "/previsit"
    start(doctor, path)
    save(patient, route, {**CORE, "paper_title": "合成报告标题"})
    action = projected_step(patient, path, "paper_date")
    assert "合成报告标题" not in str(action)
    save(patient, route, {**CORE, "paper_title": "合成报告标题", "paper_date": day, "paper_text": "合成报告原文。"})
    action = projected_step(patient, path, "confirm_submission")
    assert action["target_label"] == "核对诊前资料"
    assert "合成报告原文" not in str(action)
    save(patient, route, CORE, operation="submit")
    assert agenda(patient, path)["next_action"] is None
    assert not ask(patient, path).json().get("today_action")


@pytest.mark.parametrize("excluded", ["expired", "withdrawn", "revoked_scope"])
def test_unavailable_draft_is_not_recommended(team_on_controlled_clock, cadence, excluded):
    patient, _, doctor, terminal, path, *_ = team_on_controlled_clock
    _, move, _ = cadence
    start(doctor, path)
    save(patient, path + "/previsit", {"reason": CORE["reason"]})
    projected_step(patient, path, "changes")
    if excluded == "expired":
        move(5, 10)
    elif excluded == "withdrawn":
        send(doctor, path + "/cancel", {"revision": "1"}).raise_for_status()
    else:
        doctor_id = doctor.get("/api/visits").json()["actor"]["id"]
        send(terminal, "/api/terminal/scope", {"account": doctor_id, "subject": "TEST-A", "label": ""}).raise_for_status()
    assert agenda(patient, path)["next_action"] is None
    assert "previsit_step" not in ask(patient, path).text


def test_draft_alert_prompts_urgent_notice_without_returning_original_text(team_on_controlled_clock):
    patient, _, doctor, _, path, *_ = team_on_controlled_clock
    route = path + "/previsit"
    start(doctor, path)
    original = "合成的草稿原话：我现在喘不上气。"
    save(patient, route, {"reason": original})
    action = projected_step(patient, path, "urgent_help")
    assert action["notice"] == patient.get(route).json()["agent"]["notice"]
    assert action["answer"] == action["notice"]["text"]
    assert original not in str(action)
    for question in ("今天先做什么？昨天签到了吗？", "今天先做什么？这次复诊要带什么？"):
        assert ask(patient, path, question).json() == {**action, "today_action": True}
    assert set(ask(patient, path, "今天先做什么？我突然喘不上气。").json()) == {"notice"}


def test_existing_replies_due_checkin_and_callback_take_priority(team_on_controlled_clock, cadence):
    patient, nurse, doctor, _, path, *_ = team_on_controlled_clock
    fields, move, _ = cadence
    move(0, 8)
    start(doctor, path)
    projected_step(patient, path, "reason")
    assert patient.get(path).is_success
    send(doctor, path + "/cadence", fields).raise_for_status()
    projected_step(patient, path, "reason")
    move(0, 10)
    assert agenda(patient, path)["next_action"]["target"] == "#reminder-checkin-title"
    save(patient, path + "/previsit", {"reason": "合成近况：我现在喘不上气。"})
    urgent = projected_step(patient, path, "urgent_help")
    assert urgent["notice"]["text"] == urgent["answer"]
    save(patient, path + "/previsit", {})
    send(patient, path + "/action", change("ask", "合成的普通留言。")).raise_for_status()
    send(nurse, path + "/action", {**change("answer", "合成回复。", version="1"),
                                  **staff_assignment(nurse, path)}).raise_for_status()
    state = agenda(patient, path)
    assert state["next_action"]["target"] == "#patient-question-reply-notice"
    assert state["after_reply_action"]["target"] == "#reminder-checkin-title"
    send(patient, path + "/question-answer-open", {"revision": "1", "version": "2"}).raise_for_status()
    move(0, 17, 30)
    task = nurse.get(path + "/cadence").json()["tasks"][0]
    act(nurse, path, task, "no_answer").raise_for_status()
    task = nurse.get(path + "/cadence").json()["tasks"][0]
    book(nurse, path, task, move(1, 10).date().isoformat() + "T14:00").raise_for_status()
    move(1, 14)
    assert agenda(patient, path)["next_action"]["target"] == "#patient-callback"
    assert ask(patient, path).json()["target"] == "#patient-callback"


def test_agenda_uses_only_the_reviewed_optional_prompt(team_on_controlled_clock, cadence):
    patient, _, doctor, terminal, path, *_ = team_on_controlled_clock
    _, _, scheduler = cadence
    route = path + "/previsit"
    start(doctor, path, TARGET)
    values = {**CORE, "weight_context": "合成称重记录说明"}
    save(patient, route, values)
    review = TransferReview(scheduler.store)
    for source in SOURCES:
        teach(review, source)
    desk = "/api/terminal/previsit-transfer"
    profile = next(p for p in terminal.get(desk).json()["profiles"] if p["specialty"] == TARGET)
    assert profile["state"] == "pending"
    projected_step(patient, path, "confirm_submission")
    send(terminal, desk, {"specialty": TARGET, "basis": profile["basis"], "operation": "enable",
                          "attempt": uuid4().hex}).raise_for_status()
    action = projected_step(patient, path, "weight_value")
    assert "体重" in action["answer"] and "可跳过" in action["answer"]
    assert values["weight_context"] not in str(action)
    save(patient, route, values, operation="submit")
    assert agenda(patient, path)["next_action"] is None


def test_agenda_does_not_guess_planner_order_or_confirm_partial_paper(monkeypatch, cadence, request):
    import test_followup_team

    calls = []

    class Planner:
        def next_prompt(self, missing, *, has_previous):
            calls.append(missing)
            return missing[-1]

    create = test_followup_team.create_pilot_app
    monkeypatch.setattr(test_followup_team, "create_pilot_app", lambda *args, **kwargs: create(
        *args, **kwargs, previsit_planner=Planner(), previsit_skill=(),
    ))
    patient, _, doctor, _, path, *_ = request.getfixturevalue("team")
    start(doctor, path)
    route = path + "/previsit"
    projected_step(patient, path, "resume_intake")
    assert not calls
    assert patient.get(route).json()["agent"]["next_action"] == "daily"
    assert len(calls) == 1
    save(patient, route, {"reason": CORE["reason"], "daily": CORE["daily"]})
    projected_step(patient, path, "changes")
    save(patient, route, {**CORE, "paper_title": "合成纸面报告"})
    assert "提交" not in projected_step(patient, path, "review_paper")["answer"]
