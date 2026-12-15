"""Exercise conditional evidence recovery through the patient entry point."""

from collections.abc import Callable
from contextlib import contextmanager

import pytest
from starlette.testclient import TestClient
from test_patient_discharge import ORIGIN, send
from test_patient_question_history import answer, ask, publish
from test_preparation_semantics import query
from test_timeline_workspace import Script

from continucare_v2.answer_resolution import ACTION_REVIEW, RELATION
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.preparation_semantics import INTERPRET

QUESTION = "我这次复诊还需要带护照吗？"
OLDER = "请带上护照。"
RECENT = ("请带来医保卡。", "请填写问卷。")


@contextmanager
def patient_case(tmp_path, replies=(OLDER, *RECENT), *, choice="earlier", optimistic=False):
    store = PilotStore(tmp_path / "visit.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    token = store.login(invite, role="patient")

    def sign(text):
        ask(store, token, visit, "请核对一下资料。")
        answer(store, doctor, nurse, visit, text)

    for text in replies:
        sign(text)
    planner = Script()
    planner.choices = ["replies", "previous", "agenda", "finish"] * 5

    class Reader:
        def __init__(self):
            self.calls = []
            self.mutate: Callable[[], None] | None = None

        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            self.calls.append((prompt, observations))
            if prompt == INTERPRET:
                return {"intent": "requirements"}
            if prompt in (RELATION, ACTION_REVIEW):
                if self.mutate and len(observations["replies"]) > 2:
                    self.mutate()
                hit = optimistic or observations["document_match"] == "full"
                return {"decision": "supported" if hit else "unsupported"}
            if choice == "offline":
                raise TimeoutError
            return {"action": choice}

    reader = Reader()
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_planner=planner,
                           timeline_interpreter=reader, timeline_reviewer=reader)
    with TestClient(app, base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        yield patient, "/api/visits/" + visit, reader, sign


def review(patient, path, question=QUESTION, ticket=""):
    return query(patient, path, question, ticket).raise_for_status().json()["preparation"]


def earlier(plan):
    return next((o["retry"] for o in plan["offers"] if o["tool"] == "earlier"), None)


def test_older_signed_reply_requires_a_scoped_supplement(tmp_path):
    with patient_case(tmp_path) as (patient, path, reader, _):
        first = review(patient, path)
        assert "feedback" not in first
        ticket = earlier(first)
        assert ticket
        assert not any(x["tool"] == "earlier" for x in first["steps"])
        assert query(patient, path, QUESTION + "请确认。", ticket).status_code == 409
        second = review(patient, path, ticket=ticket)
        assert not earlier(second) and second["mode"] == "manual"
        extra, = [s for s in second["steps"] if s["tool"] == "earlier"]
        assert extra["resolution"]["status"] == "supported"
        assert [i["text"] for i in extra["items"]] == [OLDER]
        assert reader.calls[-1][0] == RELATION and len(reader.calls[-1][1]["replies"]) == 3
        assert not any(text in str(reader.calls) for text in (QUESTION, OLDER, *RECENT))
        vote = {"revision": "1", "question": QUESTION, "result": "yes", "basis": second["feedback"]}
        assert send(patient, path + "/timeline/feedback", vote).status_code == 200
        assert send(patient, path + "/timeline/feedback", vote).status_code == 409


def test_different_replies_must_not_supply_each_others_action_and_format(tmp_path):
    with patient_case(tmp_path, ("请带上护照复印件。", "请上传护照原件。"), optimistic=True) as (patient, path, *_):
        plan = review(patient, path, "我复诊要随身带护照原件吗？")
        step = next(s for s in plan["steps"] if s["tool"] == "replies")
        assert step["resolution"]["status"] != "supported"


@pytest.mark.parametrize("replies", [
    (OLDER, "请核对预约。", "本次不用带护照。"),
    (OLDER, "原来要求带护照的通知已撤销。", *RECENT),
    ("本次不用带护照。", "请核对预约。", OLDER),
])
def test_opposing_or_withdrawn_instructions_show_both_pages_without_a_vote(tmp_path, replies):
    with patient_case(tmp_path, replies, optimistic=True) as (patient, path, *_):
        plan = review(patient, path)
        pages = [s for s in plan["steps"] if s["tool"] in ("replies", "earlier")]
        assert [i["text"] for s in pages for i in s["items"]] == list(reversed(replies))
        assert all(s["resolution"]["reason"] == "conflict" for s in pages)
        assert not plan["offers"] and "feedback" not in plan


@pytest.mark.parametrize("choice", ["task", "document", "finish", "offline", "other"])
def test_followup_only_exposes_the_selected_action(tmp_path, choice):
    with patient_case(tmp_path, choice=choice) as (patient, path, *_):
        plan = review(patient, path)
        assert not plan["offers"] and "feedback" not in plan
        assert plan.get("clarify") == (choice if choice in ("task", "document") else None)
        assert OLDER not in str(plan) and "_next" not in str(plan)


@pytest.mark.parametrize("notice", ["之前那条先别照做了。", "请等新的要求。", "暂时还不确定。"])
def test_unscoped_deferral_blocks_the_older_page(tmp_path, notice):
    with patient_case(tmp_path, (OLDER, RECENT[0], notice)) as (patient, path, *_):
        plan = review(patient, path)
        assert not earlier(plan) and "feedback" not in plan


def test_recheck_current_version_after_the_older_page_was_reviewed(tmp_path):
    with patient_case(tmp_path) as (patient, path, reader, sign):
        ticket = earlier(review(patient, path))
        assert ticket
        reader.mutate = lambda: sign("新的材料要求还需核实。")
        assert query(patient, path, QUESTION, ticket).status_code == 409
        assert query(patient, path, QUESTION, ticket).status_code == 409


@pytest.mark.parametrize("notice", [
    "请勿按之前的要求办理。", "前面说的不用照办了。", "毋须依照原要求办理。",
    "原来要求带护照的通知不再有效。", "之前那条先别照做了。", "请等新的要求。", "所有资料都不用带。", "前面的要求已经改了。",
])
@pytest.mark.parametrize("in_recent_page", [False, True])
def test_older_instruction_cannot_override_a_later_notice_on_either_page(tmp_path, notice, in_recent_page):
    replies = (OLDER, RECENT[0], notice) if in_recent_page else (OLDER, notice, *RECENT)
    with patient_case(tmp_path, replies) as (patient, path, *_):
        plan = review(patient, path)
        ticket = earlier(plan)
        if ticket:
            assert not in_recent_page
            plan = review(patient, path, ticket=ticket)
        assert "feedback" not in plan
        assert all(s.get("resolution", {}).get("status") != "supported" for s in plan["steps"])


def test_different_clauses_do_not_prove_the_requested_form_and_action(tmp_path):
    with patient_case(tmp_path, ("请带上护照复印件，另外上传护照原件。",), optimistic=True) as (patient, path, *_):
        plan = review(patient, path, "我复诊要随身带护照原件吗？")
        step = next(s for s in plan["steps"] if s["tool"] == "replies")
        assert step["resolution"]["status"] != "supported"


def test_recovery_is_bounded_and_never_includes_a_fifth_record(tmp_path):
    with patient_case(tmp_path, (OLDER, *RECENT, *RECENT)) as (patient, path, reader, _):
        first = review(patient, path)
        ticket = earlier(first)
        assert ticket
        plan = review(patient, path, ticket=ticket)
        assert OLDER not in str(plan) and "feedback" not in plan and not earlier(plan)
        assert len(reader.calls[-1][1]["replies"]) == 4


def test_irrelevant_earlier_cancellation_does_not_force_a_lookup(tmp_path):
    replies = ("本周末的院内摆渡车已取消。", OLDER, *RECENT)
    with patient_case(tmp_path, replies, choice="finish") as (patient, path, *_):
        plan = review(patient, path)
        assert OLDER not in str(plan) and not any(s["tool"] == "earlier" for s in plan["steps"])


def test_each_requested_item_needs_the_right_action_and_format(tmp_path):
    replies = ("请上传身份证原件。", "请带身份证复印件和医保卡。", "请带病历本。", "请填写问卷。")
    with patient_case(tmp_path, replies) as (patient, path, *_):
        question = "我复诊要带身份证原件和医保卡吗？"
        ticket = earlier(review(patient, path, question))
        assert ticket
        plan = review(patient, path, question, ticket)
        extra, = [s for s in plan["steps"] if s["tool"] == "earlier"]
        assert extra["resolution"]["status"] != "supported" and "feedback" not in plan
