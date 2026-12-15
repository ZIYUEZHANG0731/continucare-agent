"""An action mismatch must be learned separately from a missing document."""

from contextlib import ExitStack

import pytest
from starlette.testclient import TestClient
from test_answer_resolution import feedback
from test_patient_discharge import ORIGIN, send
from test_patient_question_history import answer, ask, publish
from test_preparation_semantics import query
from test_reply_recovery import earlier, patient_case, review
from test_timeline_learning import approve, rule
from test_timeline_workspace import Script
from test_tool_learning import _feedback, _rule
from test_tool_learning import clinic as clinic  # noqa: PLC0414

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError
from continucare_v2.tool_learning import ACTION_RULE

QUESTION = "复诊我还要带身份证吗？"
EARLY = "复诊请携带身份证。"
NOTICE = "一楼有饮水机。"


def test_same_document_is_not_an_answer_or_permission_to_read_further(tmp_path):
    # Even a model that calls every document match sufficient must be checked.
    with patient_case(tmp_path, (EARLY, "复诊前请上传身份证。", NOTICE)) as (patient, path, _, sign):
        plan = review(patient, path, QUESTION)
        ticket = earlier(plan)
        assert ticket and "feedback" not in plan
        assert all(s["tool"] != "earlier" for s in plan["steps"])
        assert query(patient, path, QUESTION + "请确认。", ticket).status_code == 409
        confirm = review(patient, path, QUESTION, ticket)
        assert confirm["feedback"]
        extra, = (s for s in confirm["steps"] if s["tool"] == "earlier")
        assert extra["resolution"]["status"] == "supported"
        assert [item["text"] for item in extra["items"]] == [EARLY]
        sign("是否还要带身份证，等确认后再答复。")
        assert query(patient, path, QUESTION, ticket).status_code == 409


@pytest.mark.parametrize("text", [
    "复诊请携带身份证。", "不用再上传身份证。", "身份证已收到。", "等通知再上传身份证。",
    "身份证上传的要求已经取消。", "之前请你上传身份证。", "身份证先上传，是否携带等确认。",
])
def test_no_supplement_on_unclear_changed_or_answered_instruction(tmp_path, text):
    with patient_case(tmp_path, (EARLY, text, NOTICE)) as (patient, path, *_):
        plan = review(patient, path, QUESTION)
        assert not earlier(plan) and "feedback" not in plan


def test_generalization_requires_diverse_confirmed_examples_and_stops_on_failure(tmp_path):
    store = PilotStore(tmp_path / "actions.sqlite")
    _, key = store.issue_staff("合成审核人", "terminal")
    planner, reader = Script(), Script()
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_planner=planner,
                           timeline_interpreter=reader, timeline_reviewer=reader)
    with ExitStack() as stack:
        terminal = stack.enter_context(TestClient(app, base_url=ORIGIN))
        send(terminal, "/api/login", {"code": key}).raise_for_status()

        def run(subject, wanted, other, *, auto="", oldest="", choice="earlier"):
            visit, invite, doctor, nurse, *_ = publish(store)
            assert visit and invite
            token = store.login(invite, role="patient")
            for text in (oldest or f"复诊请{wanted}{subject}。", f"复诊前请{other}{subject}。", NOTICE):
                ask(store, token, visit, "复诊要带哪些资料？")
                answer(store, doctor, nurse, visit, text)
            patient = stack.enter_context(TestClient(app, base_url=ORIGIN))
            send(patient, "/api/invite", {"code": invite}).raise_for_status()
            path = "/api/visits/" + visit
            question = f"复诊我还要{wanted}{subject}吗？"
            planner.choices = ["previous", "agenda", "replies", "finish"]
            choices: list = [{"intent": "requirements"}, {"decision": "unsupported"}, {"action": choice}]
            if auto:
                choices.append({"decision": auto} if auto != "offline" else "offline")
            reader.choices = choices
            plan = review(patient, path, question)
            assert plan["mode"] == "model" and not reader.choices
            if choice == "task":
                assert plan["clarify"] == "task" and not earlier(plan)
                return
            if not auto:
                ticket = earlier(plan)
                assert ticket and "feedback" not in plan
                reader.choices = [{"decision": "unsupported"}, {"decision": "supported"}]
                plan = review(patient, path, question, ticket)
            assert not earlier(plan)
            assert any(s["tool"] == "earlier" for s in plan["steps"])
            if not auto or auto == "supported":
                feedback((patient, path), plan["feedback"], "yes", question).raise_for_status()
            else:
                assert "feedback" not in plan

        for doc in ("身份证", "身份证", "转诊单"):
            run(doc, "带", "上传")
        candidate = rule(terminal, "visit", "earlier")
        assert candidate["failed"] == "action_gap" and candidate["state"] == "candidate"
        assert (candidate["subjects"], candidate["operations"], candidate["positive"]) == (2, 1, 3)
        assert approve(terminal, candidate).status_code == 409
        run("就诊卡", "上传", "带")
        verified = rule(terminal, "visit", "earlier")
        assert (verified["subjects"], verified["operations"], verified["positive"]) == (3, 2, 4)
        assert approve(terminal, candidate).status_code == 409
        approve(terminal, verified).raise_for_status()
        run("随访卡", "带", "上传", choice="task")
        run("出院小结", "打印", "上传", auto="supported")
        active = rule(terminal, "visit", "earlier")
        assert active["positive"] == 5 and active["operations"] == 3
        run("病历本", "带", "上传", auto="offline")
        assert rule(terminal, "visit", "earlier") == active
        run("检查报告", "带", "上传", auto="unsupported", oldest="请打印检查报告。")
        paused = rule(terminal, "visit", "earlier")
        assert (paused["state"], paused["last_decision"]) == ("paused", "counterexample")
        assert (paused["subjects"], paused["operations"], paused["positive"]) == (0, 0, 0)


@pytest.mark.parametrize("change", [
    "复诊改为上传身份证。", "复诊仅需上传身份证。", "复诊上传身份证就行。", "复诊只上传身份证即可。",
])
def test_later_replacement_does_not_license_recovering_an_old_requirement(tmp_path, change):
    with patient_case(tmp_path, (EARLY, change, NOTICE)) as (patient, path, *_):
        plan = review(patient, path, QUESTION)
        assert not earlier(plan) and "feedback" not in plan


@pytest.mark.parametrize(("question", "recent", "old"), [
    ("复诊还得上传身份证吗？", EARLY, "请到窗口交身份证。"),
    (QUESTION, "复诊请上传身份证。", "复诊请在手机上出示身份证。"),
    ("复诊需要带身份证原件吗？", "复诊请上传身份证。", "请上传身份证原件并携带复印件。"),
])
def test_nearby_operation_or_format_cannot_supply_positive_feedback(tmp_path, question, recent, old):
    with patient_case(tmp_path, (old, recent, NOTICE)) as (patient, path, *_):
        ticket = earlier(review(patient, path, question))
        assert ticket
        checked = review(patient, path, question, ticket)
        assert "feedback" not in checked
        assert all(s.get("resolution", {}).get("status") != "supported" for s in checked["steps"])


def test_late_feedback_does_not_revive_old_diversity_and_backup_drops_examples(clinic, tmp_path):
    store, learning, terminal, patient = clinic

    def sample(example):
        case = patient()
        with store.tx(write=True) as db:
            learning.observe(db, *case, *ACTION_RULE, True, namespace="", selected=True, action_example=example)
            return case, learning.feedback_basis(db, *case, namespace="", rule=ACTION_RULE)

    with pytest.raises(WorkflowError):
        sample(("arbitrary name", "carry"))
    old = sample(("identity", "print"))
    _feedback(learning, *sample(("chart", "carry")), False, context="")
    _feedback(learning, *old, True, context="")
    for _ in range(3):
        _feedback(learning, *sample(("form", "submit")), True, context="")
    row = _rule(learning, terminal, ACTION_RULE)
    assert row["consecutive_positive"] == 3 and not row["can_approve"]
    assert (row["subjects"], row["operations"]) == (1, 1)
    with store.tx() as db:
        examples = db.execute("SELECT subject,operation FROM followup_action_examples").fetchall()
        assert len(examples) == 5 and all(len(v) == 32 for sample_row in examples for v in sample_row)
    copy = tmp_path / "copy.sqlite"
    store.backup(copy)
    with PilotStore(copy).tx() as db:
        assert db.execute("SELECT count(*) FROM followup_action_examples").fetchone()[0] == 0


def test_unanswered_action_ballot_follows_a_freshly_rechecked_page(tmp_path):
    with patient_case(tmp_path, (EARLY, NOTICE, "来院前请上传身份证。")) as (patient, path, _, sign):
        def supplement():
            ticket = earlier(review(patient, path, QUESTION))
            assert ticket
            return review(patient, path, QUESTION, ticket)

        previous = supplement()["feedback"]
        sign("门诊电梯在东侧。")
        assert feedback((patient, path), previous, "yes", QUESTION).status_code == 409
        current = supplement()["feedback"]
        assert current != previous
        assert feedback((patient, path), previous, "yes", QUESTION).status_code == 409
        feedback((patient, path), current, "no", QUESTION).raise_for_status()
        assert "feedback" not in supplement()
