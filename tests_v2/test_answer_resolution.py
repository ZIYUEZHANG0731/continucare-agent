"""A retrieved reply need not resolve the patient's preparation task."""

import asyncio
from contextlib import ExitStack, contextmanager

import pytest
from test_discovered_recovery import discoveries
from test_patient_discharge import send
from test_patient_question_history import answer, ask, publish
from test_timeline_learning import approve, clients
from test_timeline_workspace import Script, report

from continucare_v2.pilot_store import PilotStore

QUERY = "复诊材料已经备了一部分，能帮我核对还缺什么吗？"
DIRECT = "复诊请带上身份证和检查报告。"
ACK = "消息已收到，护士会尽快给您回电话。"


@contextmanager
def clinic(tmp_path, replies):
    store = PilotStore(tmp_path / "feedback.sqlite")
    terminal = store.issue_staff("合成审核人", "terminal")
    visits = []
    for reply in replies:
        visit, code, doctor, nurse, *_ = publish(store)
        assert visit and code
        patient = store.login(code, role="patient")
        ask(store, patient, visit, "复诊时还需要带哪些材料？")
        answer(store, doctor, nurse, visit, reply)
        visits.append((visit, code))
    with ExitStack() as stack:
        planner = Script()
        operator, patients = clients(stack, (store, None, visits, terminal, None), planner)
        yield planner, operator, patients


def review(case, question=QUERY, retry=""):
    patient, path = case
    fields = {"revision": "1", "question": question}
    if retry:
        fields["preparation_retry"] = retry
    response = send(patient, path + "/ask-plan", fields).raise_for_status().json()
    return response["preparation"]


def supplement(planner, case, question=QUERY):
    planner.choices = ["agenda", "previous", "finish"]
    result = review(case, question)
    offer = next(o for o in result["offers"] if o["tool"] == "replies")
    return review(case, question, offer["retry"])


def test_acknowledgements_cannot_train_a_successful_path(tmp_path):
    with clinic(tmp_path, [ACK] * 3) as (planner, operator, patients):
        for patient in patients:
            response = supplement(planner, patient)
            assert ACK in str(response)
        candidate, = discoveries(operator)
        assert candidate["positive"] == 0 and candidate["negative"] == 3 and not candidate["can_approve"]
        assert approve(operator, candidate).status_code == 409


def test_nonempty_unrelated_response_stops_an_approved_route(tmp_path):
    with clinic(tmp_path, [DIRECT] * 3 + ["停车场从西门进入。"]) as (planner, operator, patients):
        for patient in patients[:3]:
            ticket = supplement(planner, patient)["feedback"]
            feedback(patient, ticket, "yes").raise_for_status()
        approve(operator, discoveries(operator)[0]).raise_for_status()
        planner.choices = ["previous", "replies", "agenda", "finish"]
        result = review(patients[-1])
        assert "停车场从西门进入。" in str(result)
        assert discoveries(operator)[0]["state"] == "paused"


@pytest.mark.parametrize(("message", "status"), [
    ("复诊当天拿上之前的报告和医保卡。", "supported"),
    ("上回带的报告现在已经作废。", "unsupported"),
    ("好，我会再核对一下。", "unsupported"),
    ("复诊地点在门诊楼二楼。", "unsupported"),
    ("身份证说不准是否要带。", "uncertain"),
    ("这份材料是否需要补交，要再问接诊处。", "uncertain"),
    ("身份证不用带。请带身份证。", "uncertain"),
    ("报告和身份证都备齐了，不用再补材料。", "supported"),
])
def test_signed_words_are_preserved_but_only_current_answers_count(tmp_path, message, status):
    with clinic(tmp_path, [message]) as (planner, operator, patients):
        result = supplement(planner, patients[0])
        replies = next(step for step in result["steps"] if step["tool"] == "replies")
        assert replies["items"][0]["text"] == message
        assert replies["resolution"]["status"] == status
        assert ("feedback" in result) == (status == "supported")
        rows = discoveries(operator)
        if status == "uncertain":
            assert not rows
        else:
            assert rows[0]["positive"] == 0 and not rows[0]["can_approve"]
            assert rows[0]["pending"] == int(status == "supported")
            assert rows[0]["negative"] == int(status == "unsupported")


def test_specific_question_does_not_take_another_documents_answer(tmp_path):
    with clinic(tmp_path, ["请带好身份证。"]) as (planner, operator, patients):
        response = supplement(planner, patients[0], "复诊材料还差哪些？这回我最想核对的是出院小结。")
        assert "feedback" not in response
        assert discoveries(operator)[0]["positive"] == 0


def feedback(case, basis, result="no", question=QUERY):
    patient, path = case
    return send(patient, path + "/timeline/feedback", {
        "revision": "1", "question": question, "basis": basis, "result": result,
    })


def test_negative_patient_feedback_revokes_credit_and_cannot_replay(tmp_path):
    with clinic(tmp_path, [DIRECT] * 4) as (planner, operator, patients):
        tickets = [supplement(planner, patient)["feedback"] for patient in patients[:3]]
        first, second = patients[:2]
        assert feedback(second, tickets[0]).status_code == 409
        assert feedback(first, tickets[0], question=QUERY + "继续").status_code == 409
        assert feedback(first, tickets[0], "bad").status_code == 400
        pending = discoveries(operator)[0]
        assert pending["pending"] == 3 and not pending["positive"] and not pending["can_approve"]
        assert approve(operator, pending).status_code == 409
        for patient, ticket in zip(patients[:3], tickets, strict=True):
            feedback(patient, ticket, "yes").raise_for_status()
        approved = discoveries(operator)[0]
        assert approved["positive"] == 3
        approve(operator, approved).raise_for_status()
        planner.choices = ["previous", "agenda", "replies", "finish"]
        automatic = review(patients[3])
        latest = automatic["feedback"]
        assert feedback(patients[3], latest).raise_for_status().json() == {"helpful": False}
        assert feedback(patients[3], latest).status_code == 409
        assert feedback(first, tickets[0]).status_code == 409
        assert feedback(second, tickets[1]).status_code == 409
        updated, = discoveries(operator)
        assert updated["state"] == "paused" and updated["unhelpful"] == 1
        assert QUERY not in str(updated) and DIRECT not in str(updated)


def test_changed_evidence_and_duplicate_clicks_cannot_add_votes(tmp_path):
    with clinic(tmp_path, [DIRECT] * 2) as (planner, operator, patients):
        first, second = patients
        ticket = supplement(planner, first)["feedback"]
        report(*first)
        assert feedback(first, ticket).status_code == 409
        ticket = supplement(planner, second)["feedback"]
        assert feedback(second, ticket, "yes").raise_for_status().json() == {"helpful": True}
        assert feedback(second, ticket, "yes").status_code == 409
        assert "feedback" not in supplement(planner, second)
        stats = discoveries(operator)[0]
        assert stats["positive"] == 1 and stats["pending"] == 1 and stats["helpful"] == 1 and not stats["can_approve"]


@pytest.mark.parametrize(("verdict", "reason"), [
    ({"decision": "uncertain"}, "disagreement"),
    ({"decision": "supported", "leak": "excess"}, "unavailable"),
    ("offline", "unavailable"),
])
def test_service_failure_or_disagreement_never_credits_a_reply(tmp_path, monkeypatch, verdict, reason):
    import test_timeline_learning

    reviewer = Script()
    reviewer.choices = [verdict]
    original = test_timeline_learning.create_pilot_app
    monkeypatch.setattr(test_timeline_learning, "create_pilot_app",
                        lambda *a, **kw: original(*a, **kw, timeline_reviewer=reviewer))
    with clinic(tmp_path, [DIRECT]) as (planner, operator, patients):
        plan = supplement(planner, patients[0])
        step = next(s for s in plan["steps"] if s["tool"] == "replies")
        assert reviewer.calls == [{"requested": [], "records": [
            {"topics": ["identity", "results"], "signals": ["bring"]},
        ]}]
        assert step["resolution"]["status"] == "uncertain"
        assert step["resolution"]["reason"] == reason
        assert step["items"][0]["text"] == DIRECT
        assert "feedback" not in plan and not discoveries(operator)


def test_model_can_replan_on_an_unresolved_reply_without_seeing_the_text(tmp_path, monkeypatch):
    import test_timeline_learning

    reviewer = Script()
    reviewer.choices = [{"decision": "supported"}]
    original = test_timeline_learning.create_pilot_app
    monkeypatch.setattr(test_timeline_learning, "create_pilot_app",
                        lambda *a, **kw: original(*a, **kw, timeline_reviewer=reviewer))
    with clinic(tmp_path, [ACK]) as (planner, operator, patients):
        planner.choices = ["previous", "agenda", "replies", "reports"]
        plan = review(patients[0])
        assert any({"tool": "replies", "state": "unresolved"} in row["results"] for row in planner.calls)
        assert ACK not in str([planner.calls, reviewer.calls]) and QUERY not in str([planner.calls, reviewer.calls])
        assert [s["tool"] for s in plan["steps"]][-2:] == ["replies", "reports"]
        assert "feedback" not in plan and not discoveries(operator)


@pytest.mark.parametrize(("message", "expected"), [
    ("资料上传成功后，页面会提示下一步。", "unsupported"),
    ("材料审核完成以后请关注通知。", "unsupported"),
    ("报告已经上传，收到您的资料。", "unsupported"),
    ("关于要带材料的问题，已转给门诊。", "unsupported"),
    ("上次的报告和身份证都带齐了。", "unsupported"),
    ("报告复印件收到，下午会有人联系。", "unsupported"),
    ("上次要求提交报告，该要求已经作废。", "unsupported"),
    ("假如需要带报告，护士会告诉您。", "uncertain"),
    ("这个月出院小结和身份证要不要带？", "uncertain"),
    ("身份证不用带，报告请带上。", "supported"),
])
def test_clauses_keep_their_own_time_and_direction(message, expected):
    from continucare_v2.answer_resolution import _assess, _clauses

    assert _assess(_clauses(message), set(), False)[0] == expected


def test_retraction_keeps_both_originals_but_does_not_reward_the_older_reply(tmp_path):
    from test_discovered_recovery import workspace

    store = PilotStore(tmp_path / "retracted.sqlite")
    visit, code, doctor, nurse, *_ = publish(store)
    assert visit and code
    patient = store.login(code, role="patient")
    timeline = workspace(store)
    for message in (DIRECT, "上条要求已撤销。"):
        ask(store, patient, visit, "复诊清单还有变动吗？")
        answer(store, doctor, nurse, visit, message)
    args = (patient, visit, 1, "visit")
    first = asyncio.run(timeline.ask(*args))
    ticket = next(o["retry"] for o in first["discovery"] if o["tool"] == "replies")
    result = asyncio.run(timeline.ask(*args, ticket))
    step = next(s for s in result["steps"] if s["tool"] == "replies")
    assert len(step["items"]) == 2 and DIRECT in str(step["items"])
    assert step["resolution"]["status"] == "uncertain"
    assert "feedback" not in result
    with store.tx() as db:
        assert not db.execute("SELECT * FROM followup_tool_observations").fetchall()


@pytest.mark.parametrize("message", [
    "就诊材料清单标注全部齐了，另一处却写还缺一项。",
    "一份已通过，另一份还要核实的是哪张。",
    "复诊请带申请资料。另一处要求不用带申请资料。",
])
def test_disputed_checklist_cannot_be_overridden_by_an_optimistic_reviewer(tmp_path, monkeypatch, message):
    import test_timeline_learning

    reviewer = Script()
    reviewer.choices = [{"decision": "supported"}]
    original = test_timeline_learning.create_pilot_app
    monkeypatch.setattr(test_timeline_learning, "create_pilot_app",
                        lambda *a, **kw: original(*a, **kw, timeline_reviewer=reviewer))
    with clinic(tmp_path, [message]) as (planner, operator, patients):
        result = supplement(planner, patients[0])
        assert not discoveries(operator) and "feedback" not in result


@pytest.mark.parametrize("question", [
    "我这次复诊的影像光盘、病历本，哪些还要带？",
    "医生怎么说的？这次我的影像还要带过去吗？",
    "这回我递交的证明审核好了吗？",
    "复查要用的那份转诊单审核完没？",
    "回诊前的记录册我传好了没有？",
    "医生说出院证明还有哪页要我重新传？复诊前得准备好。",
])
def test_review_progress_of_named_documents(question):
    from continucare_v2.preparation_review import requested_sources

    assert requested_sources(question) is not None


@pytest.mark.parametrize("verb", ["备", "交", "收"])
def test_claim_of_completeness_conflicts_with_a_specific_missing_document(verb):
    from continucare_v2.answer_resolution import _assess, _clauses

    clauses = _clauses(f"复查清单上的资料都已{verb}齐。现在还缺一份影像光盘。")
    assert _assess(clauses, set(), False) == ("uncertain", "conflict")


@pytest.mark.parametrize("question", [
    "复印住院病历要出示哪些材料？",
    "亲属代领检查单需要哪些证明材料？",
    "补办住院发票，窗口需要核实哪些资料？",
])
def test_general_paperwork_questions_are_not_personal_checklist_reviews(question):
    from continucare_v2.preparation_review import requested_sources

    assert requested_sources(question) is None
