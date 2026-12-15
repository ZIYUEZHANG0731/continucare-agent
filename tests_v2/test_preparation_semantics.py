"""Semantic decisions on synthetic documents, tested through the patient request path."""

import asyncio
import json
import time
from contextlib import contextmanager
from threading import BoundedSemaphore

import pytest
from starlette.testclient import TestClient
from test_patient_discharge import ORIGIN, send
from test_patient_question_history import answer, ask, publish
from test_timeline_workspace import Script, report

from continucare_v2.answer_resolution import RELATION, assess
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.preparation_review import requested_sources
from continucare_v2.preparation_semantics import CONCEPTS, INTERPRET, project


@contextmanager
def case(tmp_path, reply, intent="requirements", decision="supported"):
    store = PilotStore(tmp_path / "visit.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    ask(store, store.login(invite, role="patient"), visit, "复诊需要带哪些资料？")
    answer(store, doctor, nurse, visit, reply)

    class Reader:
        def __init__(self):
            self.calls = []

        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            self.calls.append((prompt, observations))
            assert 0 < timeout <= 2.5
            if prompt == INTERPRET:
                return {"intent": intent} if isinstance(intent, str) else intent
            assert prompt == RELATION
            return {"decision": decision}

    reader = Reader()
    planner = Script()
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_planner=planner, timeline_interpreter=reader,
                           timeline_reviewer=reader)
    with TestClient(app, base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        yield patient, "/api/visits/" + visit, reader, planner


def query(patient, path, question, retry=""):
    return send(patient, path + "/ask-plan", {"question": question, "revision": "1", "preparation_retry": retry})


def test_model_understands_an_implicit_request_and_an_unfamiliar_action(tmp_path):
    text = "合成甲 000723，转介函呢，回去捎不捎呀？"
    signed = "合成乙 000333，请把转介函捎过来。"
    assert requested_sources(text) is None
    with case(tmp_path, signed) as (patient, path, model, planner):
        planner.choices = ["previous", "agenda", "replies", "finish"]
        plan = query(patient, path, text).raise_for_status().json()["preparation"]
        assert plan["intent"] == "requirements" and "replies" in planner.calls[0]["required"]
        step = next(s for s in plan["steps"] if s["tool"] == "replies")
        assert step["items"][0]["text"] == signed
        assert step["resolution"] == {"mode": "model", "status": "supported", "reason": "instruction"}
        assert "feedback" not in plan
        assert [prompt for prompt, _ in model.calls] == [INTERPRET, RELATION]
        sent = json.dumps([v for _, v in model.calls] + planner.calls, ensure_ascii=False)
        assert not any(secret in sent for secret in ["合成", "000", "转介", "捎", path.split("/")[-1]])
        assert all(set(row) <= CONCEPTS for row in model.calls[0][1]["clauses"])
        assert model.calls[-1][1]["requested"] == ["referral"]


def test_intent_can_decline_an_overbroad_local_match(tmp_path):
    text = "我准备代领资料，得核对哪些证件？"
    assert requested_sources(text) is not None
    with case(tmp_path, "请带好证件。", "other") as (patient, path, model, planner):
        assert "preparation" not in query(patient, path, text).raise_for_status().json()
        assert len(model.calls) == 1 and not planner.calls


def test_direct_requests_and_refusals_do_not_delegate(tmp_path):
    with case(tmp_path, "请带检查单。") as (patient, path, model, planner):
        for text in ("我妈的病历这回复诊还要带吗？", "复诊要改期，资料还没备好。", "不用核对我的材料", "复诊还差什么？今天签到没？",
                     "上次医生让我复诊带什么？", "我现在喘不上气，复诊还缺什么？"):
            assert "preparation" not in query(patient, path, text).raise_for_status().json()
        assert not model.calls and not planner.calls


@pytest.mark.parametrize("response", [{"intent": "progress", "tool": "replies"}, {"intent": "send"}, {}])
def test_invalid_intent_cannot_expand_access(tmp_path, response):
    with case(tmp_path, "请带好检查单。", response) as (patient, path, model, planner):
        assert "preparation" not in query(patient, path, "转介函呢，回去捎不捎呀？").raise_for_status().json()
        planner.choices = ["previous", "agenda", "finish"]
        plan = query(patient, path, "我复诊还缺哪些材料？").raise_for_status().json()["preparation"]
        assert len(model.calls) == 2 and "intent" not in plan
        assert not any(step["tool"] == "replies" for step in plan["steps"])


def test_semantic_supplement_carries_original_intent_and_is_bound_to_its_vote(tmp_path):
    text = "结合我的近况看看复诊清单还有哪些没勾？"
    with case(tmp_path, "请带上门诊病历。", "progress") as (patient, path, model, planner):
        report(patient, path, "今天在花园里散步。")
        planner.choices = ["reports", "previous", "agenda", "finish"]
        first = query(patient, path, text).raise_for_status().json()["preparation"]
        offer = next(o for o in first["offers"] if o["tool"] == "replies")
        assert offer["failed"] == "reports_unresolved"
        assert query(patient, path, text, offer["retry"].replace("progress.", "verification.")).status_code == 409
        again = query(patient, path, text, offer["retry"]).raise_for_status().json()["preparation"]
        assert again["mode"] == "manual"
        assert [prompt for prompt, _ in model.calls] == [INTERPRET, RELATION]
        ticket = again["feedback"]
        payload = {"revision": "1", "question": text, "result": "yes", "basis": ticket}
        forged = {**payload, "basis": ticket.removeprefix("progress.")}
        assert send(patient, path + "/timeline/feedback", forged).status_code == 409
        assert send(patient, path + "/timeline/feedback", payload).raise_for_status().json() == {"helpful": True}


def test_word_order_and_polarity_survive_local_projection():
    before = project("先不用带报告，后来请带上医保卡。")
    after = project("先带报告，后来不用带医保卡。")
    assert before != after and "none_needed" in before[0] and "none_needed" in after[1]
    assert project("0000340 合成甲 🎁") == []


@pytest.mark.parametrize(("question", "reply", "intent"), [
    ("复诊还缺那张小蓝条吗？", "请携带身份证。", "requirements"),
    ("这回我还要带转介函吗？", "请带好出院小结。", "requirements"),
    ("检查报告电子版能用吗？", "复诊携带检查报告。", "requirements"),
    ("我交的病历审核通过了没？", "请携带门诊病历。", "verification"),
    ("身份证需要再带吗？", "身份证无需携带。身份证请带来。", "requirements"),
    ("我这次还要带出院单吗？", "您问的出院单需要带吗，已转给医生。", "requirements"),
    ("还要拿上病历本和出院证明吗？", "请携带病历本。", "requirements"),
    ("还要交身份证吗？", "身份证件请携带。该要求已撤销。", "requirements"),
    ("我上传的材料通过了没有？", "材料审核通过后，页面会显示。", "verification"),
])
def test_an_optimistic_model_cannot_grant_unsupported_credit(question, reply, intent):
    reader = Script()
    reader.choices = [{"decision": "supported"}]
    step = {"tool": "replies", "items": [{"text": reply}]}
    result = asyncio.run(assess(question, step, reader, BoundedSemaphore(1), time.monotonic() + 3, intent=intent))
    assert result["status"] != "supported"


@pytest.mark.parametrize(("text", "reply", "intent", "expected"), [
    ("报告到了吗，你们收到没？", "您的报告已收到。", "verification", "supported"),
    ("报告审核通过没？", "您的报告已上传成功。", "verification", "unsupported"),
    ("病历要带吗？", "报告不用带但病历要带。病历不用带上。", "requirements", "uncertain"),
    ("我复诊还要带那一份吗？", "请带上报告。", "requirements", "uncertain"),
    ("我有一份报告，它这次还要带吗？", "请带上报告。", "requirements", "supported"),
    ("病历要带吗？", "复诊请带妈妈的病历。", "requirements", "unsupported"),
    ("不是问病历，而是问报告要不要带？", "请带上报告。", "requirements", "supported"),
])
def test_scope_survives_contrast_reference_and_verification(text, reply, intent, expected):
    reader = Script()
    reader.choices = [{"decision": "supported"}]
    step = {"tool": "replies", "items": [{"text": reply}]}
    result = asyncio.run(assess(text, step, reader, BoundedSemaphore(1), time.monotonic() + 3, intent=intent))
    assert result["status"] == expected


def test_found_but_irrelevant_report_can_prompt_a_new_model_lookup_without_learning(tmp_path):
    with case(tmp_path, "请带好门诊病历。", "progress") as (patient, path, _, planner):
        report(patient, path, "今天在公园看书。")
        planner.choices = ["reports", "replies", "previous", "agenda", "finish"]
        plan = query(patient, path, "我提交的近况里，复诊准备清单还差什么？").raise_for_status().json()["preparation"]
        assert planner.calls[1]["results"] == [{"tool": "reports", "state": "unresolved"}]
        assert any(step["tool"] == "replies" for step in plan["steps"])
        assert "feedback" not in plan


@pytest.mark.parametrize(("reply", "expected"), [
    ("请把橙色取件联带上。", "supported"),
    ("请把绿色取件联带上。", "uncertain"),
    ("请把身份证带上。", "uncertain"),
])
def test_unknown_named_item_must_recur_in_the_same_evidence_without_exporting_it(reply, expected):
    reader = Script()
    reader.choices = [{"decision": "supported"}]
    step = {"tool": "replies", "items": [{"text": reply}]}
    text = "下次还要带那张橙色取件联吗？"
    result = asyncio.run(assess(text, step, reader, BoundedSemaphore(1), time.monotonic() + 3, intent="requirements"))
    assert result["status"] == expected
    assert "取件" not in json.dumps(reader.calls, ensure_ascii=False)


@pytest.mark.parametrize(("reply", "expected"), [
    ("请带病历原件。病历复印件不用带。", "supported"),
    ("请带病历原件。病历原件不用带。", "uncertain"),
    ("请带病历原件。病历不用带。", "uncertain"),
    ("请带病历原件。", "uncertain"),
])
def test_opposing_actions_on_different_versions_are_not_always_a_conflict(reply, expected):
    reader = Script()
    reader.choices = [{"decision": "supported"}]
    step = {"tool": "replies", "items": [{"text": reply}]}
    result = asyncio.run(assess("病历原件和复印件都要带吗？", step, reader, BoundedSemaphore(1),
                                time.monotonic() + 3, intent="requirements"))
    assert result["status"] == expected


def test_semantic_observations_preserve_source_and_compare_coverage():
    reader = Script()
    reader.choices = [{"decision": "unsupported"}]
    step = {"tool": "replies", "items": [{"text": "还缺一份病历。"}]}
    asyncio.run(assess("复诊清单还缺身份证吗？", step, reader, BoundedSemaphore(1),
                       time.monotonic() + 3, intent="requirements"))
    observation, = reader.calls
    assert observation["document_match"] == "disjoint"
    assert observation["replies"][0][0]["signals"] == ["missing"]


def test_classification_settings_leave_tool_selection_alone():
    from test_handoff_review import stub_api

    from continucare_v2.alignment import CompatibleFocus

    calls = []

    def model(method, url, payload, headers):
        calls.append(payload)
        return 200, {"choices": [{"message": {"content": '{"intent":"other"}'}, "finish_reason": "stop"}]}

    with stub_api(model) as url:
        client = CompatibleFocus(url, "synthetic")
        client.for_classification().complete_json(INTERPRET, {"documents": [], "clauses": [["list"]]}, timeout=1)
        client.complete_json("Choose a tool", {}, timeout=1)
    assert calls[0]["temperature"] == 0 and "temperature" not in calls[1]


def test_named_but_uncatalogued_item_survives_both_model_stages(tmp_path):
    with case(tmp_path, "请带好紫色核销联。") as (patient, path, model, planner):
        planner.choices = ["previous", "agenda", "replies", "finish"]
        result = query(patient, path, "下次我还得带那张紫色核销联吗？").raise_for_status().json()["preparation"]
        assert model.calls[0][1]["documents"] == ["specific_document"]
        assert model.calls[1][1]["document_match"] == "full"
        assert "核销联" not in json.dumps(model.calls, ensure_ascii=False)
        step = next(s for s in result["steps"] if s["tool"] == "replies")
        assert step["resolution"]["status"] == "supported"


@pytest.mark.parametrize("online", [False, True])
@pytest.mark.parametrize(("question", "reply", "intent"), [
    ("复诊清单还缺什么？", "上次病历已审核通过。", "requirements"),
    ("这次复诊我妈的病历还缺什么？", "请携带本人的病历。", "progress"),
    ("我的病历审核通过没？", "病历已收齐。", "verification"),
    ("我的病历审核通过没？", "病历审核通过的话就能取。", "verification"),
    ("我的病历审核通过没？", "请带上病历。", "progress"),
    ("病历原件和报告复印件都要带吗？", "请携带病历复印件和报告原件。", "requirements"),
])
def test_wrong_subject_time_stage_or_format_never_earns_a_ballot(online, question, reply, intent):
    reader = Script()
    reader.choices = [{"decision": "supported"}]
    step = {"tool": "replies", "items": [{"text": reply}]}
    result = asyncio.run(assess(question, step, reader if online else None, BoundedSemaphore(1),
                                time.monotonic() + 3, intent=intent if online else ""))
    assert result["status"] != "supported"


@pytest.mark.parametrize("online", [False, True])
@pytest.mark.parametrize(("message", "applicable"), [
    ("复诊时我来提交申请表。", False),
    ("复诊时请您提交申请表。", True),
    ("这次护士负责填写登记表。", False),
    ("我建议您复诊前填写登记表。", True),
    ("请带上表格交给我。", True),
])
def test_an_action_owned_by_the_signer_is_not_a_task_for_the_patient(online, message, applicable):
    reader = Script()
    reader.choices = [{"decision": "supported"}]
    step = {"tool": "replies", "items": [{"text": message}]}
    result = asyncio.run(assess("这次复诊材料还要我准备什么？", step, reader if online else None,
                                BoundedSemaphore(1), time.monotonic() + 3, intent="requirements" if online else ""))
    assert (result["status"] == "supported") is applicable


@pytest.mark.parametrize(("asked", "signed", "same"), [
    ("随身带", "填好", False),
    ("交上去", "拿来", False),
    ("填", "出示", False),
    ("带", "拿来", True),
    ("填", "填写", True),
    ("传", "提交", True),
])
def test_same_document_does_not_imply_same_action(asked, signed, same):
    reader = Script()
    reader.choices = [{"decision": "supported"}]
    step = {"tool": "replies", "items": [{"text": f"请{signed}申请表。"}]}
    result = asyncio.run(assess(f"这回申请表还得{asked}吗？", step, reader, BoundedSemaphore(1),
                                time.monotonic() + 3, intent="requirements"))
    assert (result["status"] == "supported") is same


@pytest.mark.parametrize(("message", "complete"), [
    ("请带上申请表。", False),
    ("请填写申请表。", False),
    ("请带上申请表。请填写申请表。", True),
])
def test_two_requested_operations_require_both_even_for_a_single_form(message, complete):
    step = {"tool": "replies", "items": [{"text": message}]}
    result = asyncio.run(assess("申请表要带去吗？出门前还需要填写吗？", step, None,
                                BoundedSemaphore(1), time.monotonic() + 3))
    assert (result["status"] == "supported") is complete
