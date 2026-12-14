from uuid import uuid4

import pytest
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_longitudinal_memory import NAMESPACE
from test_longitudinal_memory import visits as visits  # noqa: PLC0414
from test_patient_plan_history import plan

from continucare_v2.patient_timeline import PatientTimeline
from continucare_v2.preparation_memory import PreparationMemory
from continucare_v2.previsit import Previsit
from continucare_v2.store import WorkflowError


def test_preparation_distinguishes_saved_submitted_and_signed_without_private_text(visits):
    store, appointment, _ = visits
    case = appointment(0, "nephrology", paper=True)
    patient, visit = case["patient"], case["visit"]
    previsit = Previsit(store, None)
    memory = PreparationMemory(PatientTimeline(store), previsit)
    draft = {"round": case["round"], "reason": "合成草稿原文", "changes": "我觉得资料齐了"}
    previsit.command(patient, visit, "save", uuid4().hex, 1, 1, draft)
    result = memory.read(patient, visit, 1)
    assert result["stage"] == "draft"
    current, progress = result["items"]
    assert current["kind"] == "plan" and current["status"] == "current"
    assert case["fields"]["instruction"] in current["text"]
    assert progress["step"] == "daily" and progress["version"] == 2
    assert "饮食、睡眠" in progress["text"] and "肾内科" in progress["source"]
    assert "合成草稿原文" not in str(result) and "资料齐了" not in str(result)

    previsit.command(patient, visit, "submit", uuid4().hex, 1, 2, {**draft, "daily": "合成活动详情"})
    submitted = memory.read(patient, visit, 1)
    assert submitted["stage"] == "submitted" and "等待" in submitted["items"][1]["text"]
    assert "合成活动详情" not in str(submitted) and "step" not in submitted["items"][1]
    previsit.command(case["doctor"], visit, "sign", uuid4().hex, 1, 3, {
        "assignment": store.detail(case["doctor"], visit)["reply_draft_scope"],
        "round": case["round"], "confirmed": "1", "source": "none", "note": "合成接诊全文",
    })
    signed = memory.read(patient, visit, 1)
    assert signed["stage"] == "signed" and signed["items"][1]["version"] == 4
    assert "合成接诊全文" not in str(signed) and "合成医生" in signed["items"][1]["source"]


def test_plan_replaced_stops_stale_prompt_and_withdrawal_denies_access(visits):
    store, appointment, _ = visits
    case = appointment(0, "cardiology", paper=True)
    memory = PreparationMemory(PatientTimeline(store), Previsit(store, None))
    patient, visit = case["patient"], case["visit"]
    assert memory.read(patient, visit, 1)["items"][1]["step"] == "reason"
    store.replace(case["doctor"], visit, 1, False, plan(2, instruction="新的准备事项"))
    with pytest.raises(WorkflowError) as stale:
        memory.read(patient, visit, 1)
    assert stale.value.status == 409
    updated = memory.read(patient, visit, 2)
    assert updated["stage"] == "changed" and "step" not in updated["items"][1]
    assert "新的准备事项" in updated["items"][0]["text"] and "合成安排" not in str(updated)
    store.withdraw(case["doctor"], visit, 2)
    with pytest.raises(WorkflowError) as stopped:
        memory.read(patient, visit, 2)
    assert stopped.value.status == 409


@pytest.mark.parametrize("remember", [True, False])
def test_same_specialty_remembers_only_the_latest_opted_in_carry(visits, remember):
    store, appointment, move = visits
    case = appointment(0, "respiratory", paper=True, text="过时的确认事项")
    doctor, patient, visit = case["doctor"], case["patient"], case["visit"]
    previsit = Previsit(store, None)
    memory = PreparationMemory(PatientTimeline(store), previsit)

    def next_round(revision):
        move(revision - 1, 9)
        store.replace(doctor, visit, revision - 1, False, plan(0))
        pending = memory.read(patient, visit, revision)
        assert pending["stage"] == "changed" and "过时的确认事项" not in str(pending)
        assignment = store.detail(doctor, visit)["reply_draft_scope"]
        started = previsit.command(doctor, visit, "start", uuid4().hex, revision, 3,
                                   {"specialty": "respiratory", "confirmed": "1", "assignment": assignment})
        return started["round"], assignment

    second, assignment = next_round(2)
    previsit.command(patient, visit, "submit", uuid4().hex, 2, 1, {
        "round": second, "reason": "合成", "changes": "合成", "daily": "合成", "remember": "1" if remember else "",
    })
    previsit.command(doctor, visit, "sign", uuid4().hex, 2, 2, {
        "round": second, "confirmed": "1", "assignment": assignment, "source": "none",
        "note": "合成完整签署意见", "carry": "最新确认事项" if remember else "",
    })
    next_round(3)
    result = memory.read(patient, visit, 3)
    assert "过时的确认事项" not in str(result) and "合成完整签署意见" not in str(result)
    previous = [item for item in result["items"] if item["kind"] == "previous"]
    if remember:
        assert [(row["text"], row["source_round"], row["source_version"]) for row in previous] == [
            ("最新确认事项", second, 3),
        ]
        index, = [item for item in result["items"] if item["kind"] == "history_index"]
        assert index["source_round"] == case["round"] and index["source_version"] == 3
    else:
        assert not previous


def test_hospital_preparation_hides_unverified_slot_and_follows_current_grants(visits):
    store, appointment, _ = visits
    other = appointment(0, "nephrology", subject="TEST-B", text="另一个人的事项")
    case = appointment(1, "nephrology")
    patient, visit = case["patient"], case["visit"]
    memory = PreparationMemory(PatientTimeline(store, NAMESPACE), Previsit(store, None))
    result = memory.read(patient, visit, 1)
    assert result["items"][0]["status"] == "unverified"
    assert "合成安排" not in str(result) and "另一个人的事项" not in str(result)
    for token in (case["nurse"], case["doctor"], other["patient"]):
        with pytest.raises(WorkflowError) as unauthorized:
            memory.read(token, visit, 1)
        assert unauthorized.value.status in (403, 404)
    store.set_hospital_scope(case["doctor_id"], NAMESPACE, "TEST-A", "")
    with pytest.raises(WorkflowError) as revoked:
        memory.read(patient, visit, 1)
    assert revoked.value.status == 403


def test_coordinator_preparation_contains_only_the_current_plan(cadence):
    _, _, scheduler = cadence
    store = scheduler.store
    _, code = store.coordinator("合成协调员")
    saved = store.publish(store.login(code), plan(2), uuid4().hex)
    assert saved["access_code"] and saved["id"]
    patient = store.login(saved["access_code"])
    memory = PreparationMemory(PatientTimeline(store), Previsit(store, None))
    result = memory.read(patient, saved["id"], 1)
    current, = result["items"]
    assert result["stage"] == "inactive" and "协调员" in current["source"]
    assert result["task"]["status"] == "open" and result["task"]["checklist"]


def test_same_patient_carry_requires_an_active_chart_link_and_matching_specialty(visits):
    store, appointment, _ = visits
    prior = appointment(0, "endocrinology", text="已核对的随身记录")
    appointment(1, "cardiology", text="另一个科室的事项")
    case = appointment(2, "endocrinology")
    visit, doctor = case["visit"], case["doctor"]
    previsit = Previsit(store, None)
    memory = PreparationMemory(PatientTimeline(store, NAMESPACE), previsit)
    args = case["patient"], visit, 1
    initial = memory.read(*args)
    assert len(initial["items"]) == 2
    chart = previsit.continuity
    match, = chart.candidates(doctor, visit, "", case["round"])["candidates"]
    assert match["visit"] == prior["visit"]
    fields = {"assignment": store.detail(doctor, visit)["reply_draft_scope"], "round": case["round"],
              "revision": "1", "confirmed": "1"}
    link = chart.link(doctor, visit, uuid4().hex, {**fields, "prior": match["visit"], "basis": match["basis"]})
    linked = memory.read(*args)
    assert linked["items"][-1]["text"] == "已核对的随身记录"
    assert linked["items"][-1]["source_round"] == prior["round"]
    assert "另一个科室" not in str(linked) and "完整签署意见" not in str(linked)
    chart.unlink(doctor, visit, uuid4().hex, {**fields, "link": link["link"]})
    assert memory.read(*args) == initial


def test_saved_warning_takes_priority_without_copying_intake_text(visits):
    store, appointment, _ = visits
    case = appointment(0, "respiratory", paper=True)
    args = case["patient"], case["visit"]
    previsit = Previsit(store, None)
    memory = PreparationMemory(PatientTimeline(store), previsit)
    for version, action in enumerate(("save", "submit"), 1):
        response = previsit.command(*args, action, uuid4().hex, 1, version, {
            "round": case["round"], "reason": "合成标记", "changes": "我现在喘不上气，怎么办？", "daily": "合成记录",
        })
        result = memory.read(*args, 1)
        assert result["items"][1]["notice"] == response["notice"]
        assert "合成标记" not in str(result) and "合成记录" not in str(result)


def test_current_task_keeps_checked_items_and_waiting_state_without_message_text(visits):
    store, appointment, _ = visits
    case = appointment(0, "respiratory", paper=True)
    patient, visit = case["patient"], case["visit"]
    memory = PreparationMemory(PatientTimeline(store), Previsit(store, None))
    args = patient, visit, 1
    task = memory.read(*args)["task"]
    assert set(task) == {"status", "version", "checklist"}
    assert task["status"] == "open" and task["version"] == 0
    first = task["checklist"][0]["id"]
    store.advance(*args, task["version"], uuid4().hex, "check", first)
    checked = memory.read(*args)["task"]
    assert checked["version"] == 1 and [i["id"] for i in checked["checklist"] if i["checked"]] == [first]
    store.advance(*args, checked["version"], uuid4().hex, "ask", "合成待核对留言")
    waiting = memory.read(*args)
    assert waiting["task"] == {**checked, "status": "waiting", "version": 2}
    assert "合成待核对留言" not in str(waiting)
