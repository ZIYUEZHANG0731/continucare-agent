"""Exercise resolution-triggered recovery through the actual pilot HTTP routes."""

from contextlib import ExitStack
from uuid import uuid4

import pytest
from test_patient_question_history import answer, ask, publish
from test_timeline_workspace import Script

from benchmarks.hospital.timeline_live import REVIEW, login, serve
from continucare_v2.pilot_store import PilotStore

QUESTIONS = (
    "帮我对照一下我报过的近况，复诊材料还缺哪些？",
    "我补了近况，这次复诊清单还有哪样没准备好？",
    "结合我提交的近况核对一下，这回复诊的资料备齐了吗？",
    "看看我发过的近况，复查时要带的东西还有什么漏了？",
)
DIRECT = "这次复诊请带上门诊病历和预约单。"
TRIGGER = "reports_unresolved"


@pytest.fixture
def clinic(tmp_path):
    store = PilotStore(tmp_path / "recovery.sqlite")
    _, key = store.issue_staff("合成审核员", "terminal")
    planner = Script()
    with serve(store.path, planner) as origin, ExitStack() as stack:
        operator = login(stack, origin, "terminal", key)

        def patient(reply=DIRECT, report="今天在花园看书。"):
            visit, invite, doctor, nurse, *_ = publish(store)
            assert visit and invite
            if reply:
                ask(store, store.login(invite, role="patient"), visit, "复诊时需要带什么？")
                answer(store, doctor, nurse, visit, reply)
            client = login(stack, origin, "patient", invite)
            client.base_url = f"{origin}/api/visits/{visit}/"
            if report:
                client.post("checkins", json={
                    "revision": "1", "trend": "same", "body": report, "request_id": uuid4().hex,
                }).raise_for_status()
            return client, lambda: store.withdraw(doctor, visit, 1)

        yield patient, planner, operator


def query(client, question, retry=""):
    return client.post("ask-plan", json={"revision": "1", "question": question, "preparation_retry": retry})


def feedback(client, question, ticket, result="yes"):
    return client.post("timeline/feedback", json={
        "revision": "1", "question": question, "basis": ticket, "result": result,
    })


def discovered(operator):
    return [row for row in operator.get(REVIEW).raise_for_status().json()["rules"] if row.get("discovered")]


def offer(client, planner, question):
    planner.choices = ["previous", "agenda", "reports", "finish"]
    plan = query(client, question).raise_for_status().json()["preparation"]
    reports, = (step for step in plan["steps"] if step["tool"] == "reports")
    assert reports["resolution"]["status"] == "unsupported" and reports["items"]
    recovery, = (row for row in plan["offers"] if row["tool"] == "replies")
    assert recovery["failed"] == TRIGGER and len(recovery["retry"]) <= 128
    return recovery["retry"]


def approve(operator, rule):
    fields = {key: rule[key] for key in ("goal", "failed", "recovery", "basis")}
    return operator.post(REVIEW, json={**fields, "operation": "approve"})


@pytest.mark.parametrize("counterexample", ["patient", "empty", "unrelated"])
def test_confirmations_generalize_only_after_terminal_approval_and_pause_independently(clinic, counterexample):
    patient, planner, operator = clinic
    for index, question in enumerate(QUESTIONS[:3]):
        client, _ = patient()
        retry = offer(client, planner, question)
        result = query(client, question, retry).raise_for_status().json()["preparation"]
        assert result["mode"] == "manual" and DIRECT in str(result)
        ticket = result["feedback"]
        assert query(client, question, retry).json()["preparation"]["feedback"] == ticket
        rule, = discovered(operator)
        assert (rule["failed"], rule["positive"], rule["pending"]) == (TRIGGER, index, 1)
        assert approve(operator, rule).status_code == 409
        feedback(client, question, ticket).raise_for_status()
        assert feedback(client, question, ticket).status_code == 409
        assert "feedback" not in query(client, question, retry).json()["preparation"]

    rule, = discovered(operator)
    assert rule["can_approve"] and rule["positive"] == rule["helpful"] == 3
    question = QUESTIONS[-1]
    client, _ = patient({"patient": DIRECT, "empty": "", "unrelated": "停车场在东侧。"}[counterexample])
    offer(client, planner, question)
    approve(operator, rule).raise_for_status()
    planner.choices = ["previous", "reports", "replies", "agenda"]
    plan = query(client, question).raise_for_status().json()["preparation"]
    assert plan["mode"] == "model" and any(s["tool"] == "replies" for s in plan["steps"])
    assert any("replies" in call["required"] for call in planner.calls)
    if counterexample == "patient":
        assert DIRECT in str(plan)
        feedback(client, question, plan["feedback"], "no").raise_for_status()
    else:
        assert "feedback" not in plan
    paused, = discovered(operator)
    assert paused["state"] == "paused" and paused["last_decision"] == "counterexample"
    assert all(text not in str([paused, planner.calls]) for text in (question, DIRECT, "今天在花园看书"))
    offer(client, planner, question)


def test_own_or_required_lookup_and_uncertain_or_obsolete_replies_do_not_train(clinic):
    patient, planner, operator = clinic
    client, _ = patient()
    planner.choices = ["previous", "reports", "agenda", "finish"]
    optional = query(client, "复诊材料还缺什么？").raise_for_status().json()["preparation"]
    assert all(row["failed"] != TRIGGER for row in optional["offers"])
    for question in (QUESTIONS[0], "我报过近况，医生回复说这次复诊还差哪些材料？"):
        planner.choices = ["reports", "replies", "previous", "agenda", "finish"]
        plan = query(client, question).raise_for_status().json()["preparation"]
        assert DIRECT in str(plan) and "feedback" not in plan
    for message in ("身份证说不准是否要带。", "上回带的报告现在已经作废。"):
        client, _ = patient(message)
        retry = offer(client, planner, QUESTIONS[0])
        plan = query(client, QUESTIONS[0], retry).raise_for_status().json()["preparation"]
        assert message in str(plan) and "feedback" not in plan
    assert not discovered(operator)


def test_retry_and_feedback_recheck_patient_question_report_and_withdrawal(clinic):
    patient, planner, operator = clinic
    question, another = QUESTIONS[:2]
    client, _ = patient()
    other, withdraw = patient()
    retry = offer(client, planner, question)
    assert query(other, question, retry).status_code == 409
    assert query(client, another, retry).status_code == 409
    ticket = query(client, question, retry).raise_for_status().json()["preparation"]["feedback"]
    assert feedback(client, another, ticket).status_code == 409
    assert feedback(other, question, ticket).status_code == 409
    client.post("checkins", json={
        "revision": "1", "trend": "same", "body": "我已带齐资料。", "request_id": uuid4().hex,
    }).raise_for_status()
    assert query(client, question, retry).status_code == 409
    assert feedback(client, question, ticket).status_code == 409
    retry = offer(other, planner, question)
    ticket = query(other, question, retry).raise_for_status().json()["preparation"]["feedback"]
    withdraw()
    assert feedback(other, question, ticket).status_code in (403, 409)
    assert query(other, question, retry).status_code in (403, 409)
    rule, = discovered(operator)
    assert rule["positive"] == 0 and not rule["can_approve"]


def test_approved_empty_source_cannot_own_the_same_reply_or_mask_a_new_failure(clinic):
    patient, planner, operator = clinic
    generic = "复诊材料还缺什么？"
    clients = [patient()[0] for _ in range(3)]
    for client in clients:
        planner.choices = ["previous", "agenda", "finish"]
        plan = query(client, generic).raise_for_status().json()["preparation"]
        old, = (row for row in plan["offers"] if row["tool"] == "replies")
        assert old["failed"] == "previous"
        ticket = query(client, generic, old["retry"]).json()["preparation"]["feedback"]
        feedback(client, generic, ticket).raise_for_status()
    previous, = discovered(operator)
    approve(operator, previous).raise_for_status()
    active, = discovered(operator)

    # The very same patients can independently validate a different failure.
    for client, question in zip(clients, QUESTIONS[:3], strict=True):
        retry = offer(client, planner, question)
        ticket = query(client, question, retry).json()["preparation"]["feedback"]
        feedback(client, question, ticket).raise_for_status()
    previous, new = discovered(operator)
    assert previous == active and new["failed"] == TRIGGER
    approve(operator, new).raise_for_status()
    client, _ = patient()
    question = QUESTIONS[-1]
    planner.choices = ["replies", "reports", "previous", "agenda"]
    early = query(client, question).json()["preparation"]
    assert "feedback" not in early
    assert all(row["pending"] == 0 for row in discovered(operator))
    planner.choices = ["reports", "previous", "replies", "agenda"]
    plan = query(client, question).json()["preparation"]
    feedback(client, question, plan["feedback"], "no").raise_for_status()
    previous, new = discovered(operator)
    assert previous == active and new["state"] == "paused"
