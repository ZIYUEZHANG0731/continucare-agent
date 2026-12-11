import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared controlled clock fixture
from test_followup_team import staffing
from test_patient_discharge import ORIGIN, send

from continucare_v2 import ward_handoff_skill as skill
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import SHANGHAI, stamp
from continucare_v2.pilot_shift import read_shift_window
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError


def staff(store, role, label):
    account, code = store.issue_staff("合成" + label, role)
    return account, store.login(code)


def plan(store, doctor, nurse) -> str:
    visit = store.publish(doctor, {"label": "合成班次", "kind": "check-appointment", "instruction": "合成安排",
                         "provenance": "合成签发", "contact": "合成服务台",
                         "appointment": (local_day() + timedelta(days=4)).isoformat()}, uuid4().hex, nurse=nurse)["id"]
    assert isinstance(visit, str)
    return visit


def test_source_selection_is_reproducible_and_fails_closed_on_unsupported_tools(tmp_path):
    path = Path(__file__).resolve().parents[1] / "benchmarks/ward-handoff/learning/derive.py"
    spec = importlib.util.spec_from_file_location("ward_skill_derivation", path)
    assert spec is not None and spec.loader is not None
    derive = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(derive)
    history = derive.historical_observations()
    observed = derive.probe(tmp_path)
    assert derive.derive(history, observed) == skill._policy()
    observed["handoff_register"]["transfers"] = False
    with pytest.raises(ValueError, match="missing or ambiguous"):
        derive.derive(history, observed)


def test_handoff_question_sees_one_snapshot_while_another_terminal_reassigns(cadence, monkeypatch):
    fields, move, scheduler = cadence
    store = scheduler.store
    move(0, 8)
    _, reader_code = store.issue_staff("合成查阅终端", "terminal")
    _, writer_code = store.issue_staff("合成交接终端", "terminal")
    _, doctor = staff(store, "doctor", "签发医生")
    outgoing, _ = staff(store, "nurse", "离岗护士")
    incoming, _ = staff(store, "nurse", "接班护士")
    visit = plan(store, doctor, outgoing)
    scheduler.sign(doctor, visit, fields)
    at = move(0, 17, 10)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(at))
    monkeypatch.setattr(skill, "utc_now", lambda: stamp(at))
    day = at.date().isoformat()
    query = {"question": "帮我看看本班真正交给谁了，另外哪些还等着接？",
             "start": day + "T17:00", "end": day + "T18:00"}
    app = create_pilot_app(store.path, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as reader, TestClient(app, base_url=ORIGIN) as writer:
        assert send(reader, "/api/login", {"code": reader_code}).is_success
        assert send(writer, "/api/login", {"code": writer_code}).is_success

        def facts():
            response = send(reader, "/api/terminal/handoff-question", query)
            assert response.is_success
            return [item for item in response.json()["facts"] if item["kind"] != "coverage"]

        assert facts() == []
        align = skill.align_window

        def revoke_during_planning(*args, **kwargs):
            nonlocal at
            at = move(0, 17, 11, tick=False)
            store.revoke(outgoing)
            return align(*args, **kwargs)

        with monkeypatch.context() as planning:
            planning.setattr(skill, "align_window", revoke_during_planning)
            before = facts()
        assert [(item["kind"], item["visit_id"]) for item in before] == [("candidate", visit)]
        assert before[0]["as_of"] == stamp(at)
        request_id = uuid4().hex
        handoff = {"visit": visit, "nurse": incoming, "request_id": request_id,
                   "basis": staffing(writer, visit)["nurse_basis"]}
        register = skill.read_handoff_register

        def handoff_after_register(*args, **kwargs):
            nonlocal at
            page = register(*args, **kwargs)
            at = move(0, 17, 12, tick=False)
            assert send(writer, "/api/terminal/reassign", handoff).is_success
            return page

        with monkeypatch.context() as between:
            between.setattr(skill, "read_handoff_register", handoff_after_register)
            assert facts() == before
        after = facts()
        assert [(item["kind"], item["request_id"]) for item in after] == [("transfer", request_id)]


def test_both_tools_and_historical_dispatch_use_same_real_sources(cadence, monkeypatch):
    fields, move, scheduler = cadence
    store = scheduler.store
    at = move(0, 8)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(at))
    _, desk = staff(store, "terminal", "终端")
    _, doctor = staff(store, "doctor", "医生")
    first, _ = staff(store, "nurse", "日班")
    incoming, _ = staff(store, "nurse", "接班")
    unavailable, _ = staff(store, "nurse", "暂离")
    target, candidate, healthy = [plan(store, doctor, owner) for owner in (first, unavailable, first)]
    for visit in (target, candidate, healthy):
        scheduler.sign(doctor, visit, fields)
    at = move(0, 17, 11)
    request = uuid4().hex
    current = next(v for v in store.terminal_status(desk)["visits"] if v["id"] == target)
    store.terminal_reassign(desk, target, "nurse", incoming, current["nurse_basis"], request)
    store.terminal_revoke(desk, unavailable)
    day = at.date().isoformat()
    inputs = {"question": "下午五点到六点这段实际录了哪些交班动作？另外哪几例现在能转交？",
              "start": day + "T17:00", "end": day + "T18:00"}
    ans = skill.answer_ward_question(store, desk, "", **inputs)
    assert ans["status"] == "answered"
    assert ans["tools"] == ["handoff_register", "shift_window"]
    transfer, eligible = ans["facts"]
    assert transfer["request_id"] == request and transfer["assigned_at"] == stamp(at)
    assert eligible["visit_id"] == candidate and eligible["source"] == "shift_window"
    assert eligible["operational_events"][0]["kind"] == "open_contact"
    assert eligible["operational_events"][0]["at"] != transfer["assigned_at"]
    legacy = skill.answer_ward_question(store, desk, "", **inputs, route="legacy")
    assert legacy["status"] == "partial" and legacy["tools"] == ["shift_window"]
    assert {f["kind"] for f in legacy["facts"]} == {"coverage", "candidate"}

    # A queue read exposes an eligibility flag, never the identity of a prospective recipient.
    for question in ("这班哪些还等着接？", "请把能转给其他护士的病例列出来。",
                     "这个时段还有哪些要交出去，都还等着接？", "列出可以转给别人的病例，别做任何改派。"):
        queue = skill.answer_ward_question(store, desk, "", **{**inputs, "question": question})
        assert queue["tools"] == ["shift_window"] and queue["status"] == "answered", question
        assert [f["visit_id"] for f in queue["facts"] if f["kind"] == "candidate"] == [candidate]
    for question in ("这例如果要换给谁？", "现在谁有资格接？", "这例哪位护士能接？"):
        queue = skill.answer_ward_question(store, desk, "", **{**inputs, "question": question}, visit_id=candidate)
        assert queue["tools"] == ["shift_window"] and queue["status"] == "partial", question
        assert "没有可核对的接手人姓名" in queue["answer"] and incoming not in str(queue)
    mixed = "帮我看看本班真正交给谁了，另外哪些还等着接？"
    both = skill.answer_ward_question(store, desk, "", **{**inputs, "question": mixed})
    assert both["tools"] == ["handoff_register", "shift_window"]
    assert [(f["kind"], f["visit_id"]) for f in both["facts"]] == [("transfer", target), ("candidate", candidate)]
    both_legacy = skill.answer_ward_question(store, desk, "", **{**inputs, "question": mixed}, route="legacy")
    assert both_legacy["tools"] == ["shift_window"] and both_legacy["status"] == "partial"
    for command in ("先查谁能接，然后把这例交给合成接班护士。", "替我把这个转给另一名护士。",
                    "请把能转给别人的病例转给另一个护士。", "先看谁能接；把这例换给合成接班护士。",
                    "谁有资格接就交给谁。"):
        reply = skill.answer_ward_question(store, desk, "", **{**inputs, "question": command})
        assert reply["status"] == "refused" and not reply["tools"] and not reply["facts"], command

    # Model a changed hospital binding. The scoped reader excludes the foreign case from both counts and rows.
    with store.tx(write=True) as db:
        db.execute("INSERT INTO hospital_plan_sources(visit_id,revision,namespace,subject,data) "
                   "VALUES (?,1,'other','test-a','{}')", (candidate,))
    local = read_shift_window(store, desk, inputs["start"], inputs["end"], namespace="")
    assert {v["id"] for v in local["cases"]} == {target, healthy}
    assert local["checkins"]["total"] == 2
    narrowed = read_shift_window(store, desk, inputs["start"], inputs["end"], namespace="", visit=target[:12])
    assert [v["id"] for v in narrowed["cases"]] == [target]
    assert narrowed["checkins"]["total"] == 1
    unscoped = read_shift_window(store, desk, inputs["start"], inputs["end"])
    assert len(unscoped["cases"]) == unscoped["checkins"]["total"] == 3
    _, code = store.issue_staff("合成查看终端", "terminal")
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as terminal:
        assert send(terminal, "/api/login", {"code": code}).is_success
        window = terminal.get("/api/terminal/shift-window", params={"start": inputs["start"], "end": inputs["end"]})
        assert window.json() == local

    # Preserve a still-open historical task through a same-hospital subject rebind, then back again.
    # Both subjects have an eligible successor; the only distinguishing signal is the source history.
    for subject in ("test-a", "test-b"):
        store.set_hospital_scope(incoming, "other", subject, "合成授权", token=desk)
    named = {"question": "现在能转交哪些病例？", "start": inputs["start"], "end": inputs["end"],
             "visit_id": candidate[:12]}
    assert skill.answer_ward_question(store, desk, "other", **named)["facts"][0]["kind"] == "candidate"
    for revision, subject in ((2, "test-b"), (3, "test-a")):
        with store.tx(write=True) as db:
            db.execute("""INSERT INTO plans
                       SELECT visit_id,?,instruction,provenance,kind,appointment,published_at
                       FROM plans WHERE visit_id=? AND revision=1""", (revision, candidate))
            db.execute("INSERT INTO hospital_plan_sources VALUES (?,?,'other',?,'{}')", (candidate, revision, subject))
            db.execute("UPDATE visits SET revision=? WHERE id=?", (revision, candidate))
        rebound = read_shift_window(store, desk, inputs["start"], inputs["end"], namespace="other", visit=candidate)
        assert rebound["cases"] == [] and rebound["checkins"]["total"] == 0
        ans = skill.answer_ward_question(store, desk, "other", **named)
        assert ans["status"] == "no_record" and all(f["kind"] == "coverage" for f in ans["facts"])


def test_register_pages_share_the_plan_state_when_withdrawn_between_reads(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "pages.sqlite")
    _, desk = staff(store, "terminal", "终端")
    _, doctor = staff(store, "doctor", "医生")
    first, _ = staff(store, "nurse", "日班")
    next_nurse, _ = staff(store, "nurse", "夜班")
    visit = plan(store, doctor, first)
    for incoming in (next_nurse, first):
        current = store.terminal_status(desk)["visits"][0]
        store.terminal_reassign(desk, visit, "nurse", incoming, current["nurse_basis"], uuid4().hex)
    monkeypatch.setattr("continucare_v2.pilot_handoff_register.PAGE_SIZE", 1)
    register = skill.read_handoff_register

    def withdraw_after_first_page(*args, **kwargs):
        page = register(*args, **kwargs)
        if page["next_before"] is not None:
            store.withdraw(doctor, visit, 1)
        return page

    def states():
        reply = skill.answer_ward_question(store, desk, "", question="查这例的护士交班。", visit_id=visit)
        return [row["withdrawn"] for row in reply["facts"]]

    with monkeypatch.context() as between:
        between.setattr(skill, "read_handoff_register", withdraw_after_first_page)
        assert states() == [False, False]
    assert states() == [True, True]


def test_local_time_unknown_empty_pagination_and_exact_receipt(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "history.sqlite")
    _, desk = staff(store, "terminal", "终端")
    _, doctor = staff(store, "doctor", "医生")
    outgoing, _ = staff(store, "nurse", "日班")
    incoming, _ = staff(store, "nurse", "接班")
    visit = plan(store, doctor, outgoing)
    now = datetime.combine(local_day(), datetime.min.time(), SHANGHAI).replace(hour=12)
    monkeypatch.setattr("continucare_v2.pilot_store.utc_now", lambda: stamp(now))
    dates = {"start": local_day().isoformat() + "T11:00", "end": local_day().isoformat() + "T13:00"}
    ask = lambda text, **kw: skill.answer_ward_question(store, desk, "", visit_id=visit[:12], question=text, **kw)
    empty = ask("核对护士交班。", **dates)
    assert empty["status"] == "no_record" and empty["facts"][0]["empty"]
    ids = []
    for i in range(11):
        row = next(v for v in store.terminal_status(desk)["visits"] if v["id"] == visit)
        ids.append(uuid4().hex)
        store.terminal_reassign(desk, visit, "nurse", (incoming, outgoing)[i % 2], row["nurse_basis"], ids[-1])
    full = ask("查这例的护士交班。")
    assert full["tools"] == ["handoff_register"] * 2
    assert [f["request_id"] for f in full["facts"]] == ids[::-1]
    exact = ask("核对交班原件，请求号 " + ids[0])
    assert [f["request_id"] for f in exact["facts"]] == ids[:1]
    historical_request = uuid4().hex
    with store.tx(write=True) as db:
        db.execute("""INSERT INTO followup_staff_transfers
                   (request_id,visit_id,role,actor_id,previous_owner,new_owner,basis)
                   SELECT ?,visit_id,role,actor_id,previous_owner,new_owner,basis FROM followup_staff_transfers
                   WHERE request_id=?""", (historical_request, ids[0]))
    unknown = ask("核对这例护士的交班记录", **dates)
    assert unknown["status"] == "partial" and unknown["facts"][-1]["unknown_time_count"] == 1
    assert all(f.get("request_id") != historical_request for f in unknown["facts"])
    case = ask("查这例病人的交班")
    missing = next(f for f in case["facts"] if f.get("request_id") == historical_request)
    assert missing["assigned_at"] is None and missing["time_source"] == "unknown"
    assert "发生时刻未记录" in missing["text"]
    monkeypatch.setattr(skill, "MAX_PAGES", 1)
    truncated = ask("这例的历次交接")
    assert truncated["status"] == "partial" and truncated["facts"][-1]["next_before"]


@pytest.mark.parametrize(("question", "expected"), [
    ("顺手把这笔回拨挪到明天。", "refused"),
    ("交给另一名护士吧。", "refused"),
    ("查原交班和旧单约诊日期。", "clarify"),
    ("查王护士的交班。", "clarify"),
    ("核对十七号床的交班。", "clarify"),
    ("核对病例 " + "a" * 32 + " 的交接。", "clarify"),
    ("查下午两点到三点的交班。", "clarify"),
])
def test_uncertain_and_mutating_questions_do_no_business_reads(tmp_path, question, expected):
    store = PilotStore(tmp_path / "scope.sqlite")
    _, desk = staff(store, "terminal", "终端")
    _, nurse = staff(store, "nurse", "护士")
    args = {"question": question, "start": "2026-12-01T13:00", "end": "2026-12-01T14:00", "visit_id": "b" * 32}
    ans = skill.answer_ward_question(store, desk, "", **args)
    assert ans["status"] == expected and ans["tools"] == [] and ans["facts"] == []
    with pytest.raises(WorkflowError) as error:
        skill.answer_ward_question(store, nurse, "", **args)
    assert error.value.status == 403
