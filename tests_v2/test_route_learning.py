"""A learned second reading may recover a missed task, never grant a tool action."""

from contextlib import contextmanager

import pytest
from starlette.testclient import TestClient
from test_patient_discharge import ORIGIN, send
from test_patient_question_history import answer, ask, publish
from test_preparation_semantics import query
from test_timeline_workspace import Script

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

QUESTION = "办手续我有个问题，复诊那天我还要再带医保卡吗？"


@contextmanager
def visit_case(tmp_path, *, learned, retry):
    store = PilotStore(tmp_path / "route.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    ask(store, store.login(invite, role="patient"), visit, "我需要准备什么？")
    answer(store, doctor, nurse, visit, "本次复诊请带医保卡。")
    planner, reader = Script(), Script()
    planner.choices = ["previous", "agenda", "replies", "finish"]
    reader.choices = [{"intent": "other"}, retry, {"decision": "supported"}]
    if learned:
        from continucare_v2.route_lesson import RoutePlanner

        delegate = (RoutePlanner(planner, ("context",), "purpose", "b" * 64, (), ("how",))
                    if learned == "accepted" else RoutePlanner(planner, ("context",), "purpose", "a" * 64, ("procedure",)))
    else:
        delegate = planner
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_planner=delegate,
                           timeline_interpreter=reader, timeline_reviewer=reader)
    with TestClient(app, base_url=ORIGIN) as client:
        send(client, "/api/invite", {"code": invite}).raise_for_status()
        yield client, "/api/visits/" + visit, reader, planner


def test_reconsider_an_other_exit_without_leaking_the_question(tmp_path):
    with visit_case(tmp_path, learned=True, retry={"intent": "requirements"}) as (patient, path, reader, planner):
        response = query(patient, path, QUESTION).raise_for_status().json()
        result = response["preparation"]
        assert result["intent"] == "requirements" and "replies" in planner.calls[0]["required"]
        step = next(s for s in result["steps"] if s["tool"] == "replies")
        assert step["resolution"]["status"] == "supported"
        initial, second = reader.calls[:2]
        assert second == {"request": initial["clauses"][-1], "context": initial["clauses"][:-1],
                          "documents": initial["documents"]}
        assert "医保卡" not in str(reader.calls) and "手续" not in str(reader.calls)


@pytest.mark.parametrize("answer", ["offline", {"intent": "other"}, {"intent": "progress"},
                                    {"intent": "requirements", "tool": "send"}])
def test_unconfirmed_review_keeps_the_original_exit(tmp_path, answer):
    with visit_case(tmp_path, learned=True, retry=answer) as (patient, path, reader, planner):
        assert "preparation" not in query(patient, path, QUESTION).raise_for_status().json()
        assert len(reader.calls) == 2 and not planner.calls


def test_other_is_final_without_an_approved_lesson(tmp_path):
    with visit_case(tmp_path, learned=False, retry={}) as (patient, path, reader, planner):
        assert "preparation" not in query(patient, path, QUESTION).raise_for_status().json()
        assert len(reader.calls) == 1 and not planner.calls


def test_unreviewed_single_clause_cannot_invoke_a_second_read(tmp_path):
    with visit_case(tmp_path, learned=True, retry={"intent": "requirements"}) as (patient, path, reader, planner):
        result = query(patient, path, "我这次复诊还得再带医保卡吗？").raise_for_status().json()
        assert "preparation" not in result
        assert len(reader.calls) == 1 and not planner.calls


def test_a_second_read_cannot_override_a_recognized_task(tmp_path):
    with visit_case(tmp_path, learned=True, retry={}) as (patient, path, reader, _):
        reader.choices = [{"intent": "requirements"}, {"decision": "supported"}]
        result = query(patient, path, QUESTION).raise_for_status().json()["preparation"]
        assert result["intent"] == "requirements"
        assert len(reader.calls) == 2 and "replies" in reader.calls[-1]


def test_route_approval_covers_model_method_and_validation(tmp_path):
    import json
    from hashlib import sha256

    from continucare_v2.route_lesson import contract, load_route

    path = tmp_path / "package.json"
    stats = {"misses": 3, "tested": 4, "controls": 3, "gains": 3, "losses": 0, "unstable": 0}
    package = {"contract": contract("model"), "method": "context", "profiles": ["context"],
               "preserve": ["procedure"], "results": {"context": stats}}

    def save(data):
        raw = json.dumps(data).encode()
        path.write_bytes(raw)
        return sha256(raw).hexdigest()

    digest = save(package)
    planner = Script()
    assert load_route(planner, "model", str(path), digest).approval == digest
    with pytest.raises(ValueError):
        load_route(planner, "different-model", str(path), digest)
    save({**package, "method": "purpose"})
    with pytest.raises(ValueError):
        load_route(planner, "model", str(path), digest)
    for changed in ({"misses": 1}, {"controls": 1}, {"losses": 1}, {"unstable": 1}, {"gains": 5}, {"losses": False}):
        digest = save({**package, "results": {"context": {**stats, **changed}}})
        with pytest.raises(ValueError):
            load_route(planner, "model", str(path), digest)
    for bad in ({"preserve": []}, {"preserve": ["unknown"]}, {"method": "other"}, {"profiles": ["context", "named"]}, {"prompt": "unexpected"}):
        digest = save({**package, **bad})
        with pytest.raises(ValueError):
            load_route(planner, "model", str(path), digest)


def test_explicit_administrative_goal_preserves_first_exit(tmp_path):
    with visit_case(tmp_path, learned=True, retry={"intent": "requirements"}) as (patient, path, reader, planner):
        question = "我有个问题，回诊时再拍一次医保卡还收费吗？"
        assert "preparation" not in query(patient, path, question).raise_for_status().json()
        assert len(reader.calls) == 1 and not planner.calls


def test_cost_and_document_name_are_distinct_without_exposing_amounts():
    from continucare_v2.preparation_review import interpretation_input

    for goal in ("要付钱吗", "多少钱", "能用现金支付吗", "要收三十块钱吗", "要收费不"):
        words = interpretation_input(f"我复诊再次打印门诊病历{goal}？", recognized=True)[-1]
        assert {"general", "procedure"} <= set(words)
        assert goal not in str(words) and "三十" not in str(words)
    for item in ("收费凭证", "缴费单", "支付凭据", "门诊费用清单"):
        rows = interpretation_input(f"我去复诊要再打印{item}吗？", recognized=True)
        assert "general" not in rows[-1]
    rows = interpretation_input("付钱的事已经问过了，我到复诊那天还需要把委托书再交一遍吗？", recognized=True)
    assert "general" in rows[0] and "general" not in rows[-1]


@pytest.mark.parametrize("intent", [{"intent": "requirements"}, "offline"])
def test_a_signed_instruction_cannot_answer_a_fee_question(tmp_path, intent):
    with visit_case(tmp_path, learned=True, retry={}) as (patient, path, reader, planner):
        reader.choices = [intent, {"decision": "supported"}]
        result = query(patient, path, "复诊前我再带医保卡去办手续要付钱吗？").raise_for_status().json()
        assert "preparation" not in result
        assert not planner.calls


@pytest.mark.parametrize("retry,retained", [
    ({"intent": "other"}, False), ({"intent": "verification"}, True),
    ("offline", True), ({"intent": "other", "tool": "send"}, True),
])
def test_learned_false_start_can_only_cancel_a_lookup(tmp_path, retry, retained):
    with visit_case(tmp_path, learned="accepted", retry=retry) as (patient, path, reader, planner):
        reader.choices = [{"intent": "requirements"}, retry, {"decision": "supported"}]
        result = query(patient, path, "请问一下，我这次复诊怎么重新打印医保卡？").raise_for_status().json()
        assert "request" in reader.calls[1]
        assert ("preparation" in result) == retained and bool(planner.calls) == retained
        if retained:
            assert result["preparation"]["intent"] == "requirements"


def test_acceptance_review_does_not_reopen_other_or_recheck_every_request(tmp_path):
    with visit_case(tmp_path, learned="accepted", retry={}) as (patient, path, reader, planner):
        question = "我想问问，去复诊怎么重新打印医保卡？"
        assert "preparation" not in query(patient, path, question).raise_for_status().json()
        assert len(reader.calls) == 1 and not planner.calls
        reader.choices = [{"intent": "requirements"}, {"decision": "supported"}]
        assert "preparation" in query(patient, path, QUESTION).raise_for_status().json()
        assert len(reader.calls) == 3 and "replies" in reader.calls[-1]
