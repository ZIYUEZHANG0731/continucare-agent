"""Synthetic checks at the patient and reviewer boundaries."""

import asyncio
import json
from threading import BoundedSemaphore
from time import monotonic

import pytest
from starlette.testclient import TestClient
from test_lesson_review import artifact, write_package
from test_patient_discharge import ORIGIN, send
from test_patient_question_history import answer, ask, publish
from test_preparation_semantics import case, query
from test_timeline_workspace import Script, report

from continucare_v2.answer_resolution import RELATION, assess
from continucare_v2.lesson_review import load_review, strategy_contract
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.preparation_semantics import INTERPRET, project
from continucare_v2.review_strategy import prompt_for


@pytest.mark.parametrize("online", [True, False])
@pytest.mark.parametrize(("question", "reply", "covered"), [
    ("我想确认就诊卡带不带？", "请拿来就诊卡。", True),
    ("我想确认一下就诊卡带不带？", "请拿来就诊卡。", True),
    ("之前交了介绍信，这次它和随访卡都要带吗？", "请携带随访卡。", False),
    ("就诊前这张问卷还要拍下来吗？", "请在问卷上签字。", False),
    ("我之前补交的申请表，医院流转了吗？", "请带申请表。", False),
    ("上回我交了护照，这次身份证要交吗？", "请提交身份证。", True),
    ("上回我交了护照，这次身份证要交吗？", "请提交护照。", False),
    ("身份证和护照，后者得带去吗？", "请带上护照。", True),
    ("身份证和护照，后者得带去吗？", "请带上身份证。", False),
    ("这份申请表可以请人代交吗？", "申请表不用您填写，由护士代填。", False),
    ("这份申请表可以请人代填吗？", "申请表不用您填写，由护士代填。", True),
    ("复诊还要拿外院听力报告吗？", "请带好本院听力报告。", False),
    ("领用证和配送清单这两份都要带吗？", "复诊时请带领用证。", False),
])
def test_positive_review_cannot_cross_documents_or_actions(online, question, reply, covered):
    reader = Script()
    reader.choices = [{"decision": "supported"}]
    step = {"tool": "replies", "items": [{"text": reply}]}
    result = asyncio.run(assess(question, step, reader if online else None, BoundedSemaphore(1),
                                monotonic() + 3, intent="requirements" if online else ""))
    assert (result["status"] == "supported") is covered


@pytest.mark.parametrize(("subject", "status"), [("浅蓝留档联", "supported"), ("深蓝留档联", "unsupported")])
def test_unfamiliar_subject_stays_local_in_both_model_requests(tmp_path, subject, status):
    signed = f"请携带{subject}。"
    with case(tmp_path, signed) as (patient, path, model, planner):
        planner.choices = ["previous", "agenda", "replies", "finish"]
        plan = query(patient, path, "下回到院还得捎上浅蓝留档联吗？").raise_for_status().json()["preparation"]
        step = next(s for s in plan["steps"] if s["tool"] == "replies")
        assert step["resolution"]["status"] == status
        assert step["items"][0]["text"] == signed
        assert [p for p, _ in model.calls] == [INTERPRET, RELATION]
        assert "留档联" not in json.dumps([data for _, data in model.calls] + planner.calls, ensure_ascii=False)
        assert model.calls[1][1]["document_match"] == ("full" if subject == "浅蓝留档联" else "disjoint")


def test_requested_communication_and_the_material_are_both_preserved():
    assert "edit" in project("麻烦修改一下留言")[0]
    assert "verbatim" in project("我只想看下原文")[0]
    assert {"set_up", "reminder"} <= set(project("能安排个提醒吗？")[0])
    assert project("我想找人代交。") != project("我想找人代填。")
    assert project("要带哪几页？") != project("整本都要带？")
    assert project("先打印再签字？") != project("先签字再打印？")


def strategy_package():
    return {"validation": artifact()["validation"], "contract": strategy_contract("synthetic"),
            "intents": ["verification"],
            "strategy": {"scope": "outcomes", "cause": "stage", "checks": ["stage", "actor"]}}


@pytest.mark.parametrize("field", ["contract", "strategy", "validation", "intents"])
def test_local_approval_cannot_expand_scope_or_override_a_rejection(tmp_path, field):
    package = strategy_package()
    package[field] = {
        "contract": strategy_contract("other"),
        "strategy": {**package["strategy"], "verdict": "supported"},
        "validation": {**package["validation"], "unstable": 1},
        "intents": ["progress"],
    }[field]
    with pytest.raises(ValueError):
        load_review(Script(), "synthetic", *write_package(tmp_path, package))


def test_loaded_procedure_is_only_a_review_question_even_through_http(tmp_path):
    store = PilotStore(tmp_path / "visit.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    ask(store, store.login(invite, role="patient"), visit, "资料核对到哪一步了？")
    answer(store, doctor, nurse, visit, "您的病历已收到。")
    package = strategy_package()
    observed = []

    class Model:
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            observed.append((prompt, observations))
            return {"intent": "verification"} if prompt == INTERPRET else {"decision": "supported"}

    model = Model()
    reviewer = load_review(model, "synthetic", *write_package(tmp_path, package))
    planner = Script()
    planner.choices = ["previous", "agenda", "replies", "finish"]
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_planner=planner,
                           timeline_interpreter=model, timeline_reviewer=reviewer)
    with TestClient(app, base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        plan = query(patient, "/api/visits/" + visit, "我的病历审核过关了吗？").raise_for_status().json()["preparation"]
        step = next(s for s in plan["steps"] if s["tool"] == "replies")
        assert step["resolution"]["status"] != "supported" and "feedback" not in plan
        assert step["items"][0]["text"] == "您的病历已收到。"
    (first, _), (second, data) = observed
    assert first == INTERPRET
    assert second != RELATION and second == RELATION + prompt_for(package["strategy"], data)
    assert "examples" not in data and "strategy" not in data


def test_retry_is_bound_to_the_reviewed_package(tmp_path, monkeypatch):
    question = "结合我的近况看看复诊清单还有哪些没勾？"
    with case(tmp_path, "请带上门诊病历。", "progress") as (patient, path, model, planner):
        report(patient, path, "今天在公园见了朋友。")
        planner.choices = ["reports", "previous", "agenda", "finish"]
        monkeypatch.setattr(model, "approval", "1" * 64, raising=False)
        first = query(patient, path, question).raise_for_status().json()["preparation"]
        offer = next(o for o in first["offers"] if o["tool"] == "replies")
        monkeypatch.setattr(model, "approval", "2" * 64, raising=False)
        assert query(patient, path, question, offer["retry"]).status_code == 409
        monkeypatch.setattr(model, "approval", "1" * 64, raising=False)
        again = query(patient, path, question, offer["retry"]).raise_for_status().json()["preparation"]
        payload = {"revision": "1", "question": question, "result": "yes", "basis": again["feedback"]}
        monkeypatch.setattr(model, "approval", "", raising=False)
        assert send(patient, path + "/timeline/feedback", payload).status_code == 409
        monkeypatch.setattr(model, "approval", "1" * 64, raising=False)
        assert send(patient, path + "/timeline/feedback", payload).raise_for_status().json() == {"helpful": True}


@pytest.mark.parametrize("text", ["不用替我翻复诊资料。", "别给我盘点这份清单。", "不必帮我查上次的病历。"])
def test_refusal_cannot_be_rerouted_by_the_model(tmp_path, text):
    with case(tmp_path, "请携带病历。") as (patient, path, model, planner):
        assert "preparation" not in query(patient, path, text).raise_for_status().json()
        assert not model.calls and not planner.calls
