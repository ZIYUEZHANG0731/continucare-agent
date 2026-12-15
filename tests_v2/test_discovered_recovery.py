"""Learn routes from patient-selected supplements in the existing timeline workflow."""

import asyncio
from contextlib import ExitStack
from uuid import uuid4

import pytest
from anyio.from_thread import start_blocking_portal
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_longitudinal_memory import NAMESPACE, change, read
from test_longitudinal_memory import visits as visits  # noqa: PLC0414
from test_patient_discharge import send
from test_patient_plan_history import plan
from test_patient_question_history import answer, publish
from test_patient_question_history import ask as question
from test_timeline_learning import REVIEW, approve, clients
from test_timeline_workspace import Script, ask, report

from continucare_v2.longitudinal_memory import LongitudinalMemory
from continucare_v2.patient_timeline import PatientTimeline
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore
from continucare_v2.previsit import Previsit
from continucare_v2.store import WorkflowError
from continucare_v2.timeline_progress import TimelineProgress
from continucare_v2.timeline_workspace import TimelineWorkspace
from continucare_v2.tool_learning import ToolLearning


@pytest.fixture
def signed_clinic(tmp_path):
    store = PilotStore(tmp_path / "supplements.sqlite")
    terminal = store.issue_staff("合成审核人", "terminal")
    cases = []
    for i in range(5):
        visit, invite, doctor, nurse, *_ = publish(store)
        assert visit and invite
        if i < 4:
            patient = store.login(invite, role="patient")
            question(store, patient, visit, "合成材料需要确认")
            answer(store, doctor, nurse, visit, f"复诊请带上合成签署材料清单第{i}份")
        cases.append((visit, invite))
    return store, None, cases, terminal, None


@pytest.fixture
def signed_cases(signed_clinic):
    planner = Script()
    with ExitStack() as stack:
        operator, patients = clients(stack, signed_clinic, planner)
        yield signed_clinic[0], operator, patients, planner


def discoveries(operator):
    return [r for r in operator.get(REVIEW).raise_for_status().json()["rules"] if r.get("discovered")]


def supplement(case, ticket, goal="visit"):
    patient, path = case
    return send(patient, path + "/timeline/ask", {"revision": "1", "goal": goal, "retry": ticket})


def confirm(case, plan):
    patient, path = case
    replies = next(s for s in plan["steps"] if s["tool"] == "replies")
    assert plan["mode"] == "manual" and replies["resolution"]["status"] == "supported"
    receipt = send(patient, path + "/timeline/feedback", {
        "revision": "1", "basis": plan["feedback"], "result": "yes",
    }).raise_for_status().json()
    assert receipt == {"helpful": True}


def test_supplements_learn_a_new_route_only_after_distinct_patients_then_pause(signed_cases):
    store, terminal, cases, planner = signed_cases
    assert not discoveries(terminal)
    # A model browsing optional records on its own is not a patient correction.
    planner.choices = ["previous", "agenda", "replies", "finish"]
    first = ask(*cases[0], goal="visit").raise_for_status().json()
    assert "合成签署材料清单第0份" in str(first)
    assert not first.get("discovery") and not discoveries(terminal)
    for i, state in enumerate(("observing", "candidate", "verified")):
        planner.choices = ["previous", "agenda", "finish"]
        missed = ask(*cases[i], goal="visit").raise_for_status().json()
        assert [o["tool"] for o in missed["offers"]] == ["reports"]
        offer, = missed["discovery"]
        assert (offer["failed"], offer["tool"]) == ("previous", "replies")
        first_retry = supplement(cases[i], offer["retry"]).raise_for_status().json()
        replay = supplement(cases[i], offer["retry"]).raise_for_status().json()
        for fixed in (first_retry, replay):
            assert fixed["mode"] == "manual" and f"合成签署材料清单第{i}份" in str(fixed)
        assert first_retry["feedback"] == replay["feedback"]
        pending, = discoveries(terminal)
        assert (pending["positive"], pending["negative"], pending["pending"]) == (i, 0, 1)
        assert approve(terminal, pending).status_code == 409
        confirm(cases[i], replay)
        route, = discoveries(terminal)
        assert (route["state"], route["positive"]) == (state, i + 1)
        assert (route["helpful"], route["pending"]) == (i + 1, 0)
        if i < 2:
            assert approve(terminal, route).status_code == 409
    assert "合成签署" not in terminal.get(REVIEW).text and "合成签署" not in str(planner.calls)
    planner.choices = ["previous", "agenda", "finish"]
    assert "合成签署" not in ask(*cases[3], goal="visit").raise_for_status().text
    route, = discoveries(terminal)
    assert approve(cases[0][0], route).status_code == 403
    approve(terminal, route).raise_for_status()
    assert approve(terminal, route).status_code == 409
    planner.choices = ["previous", "agenda", "replies", "finish"]
    result = ask(*cases[3], goal="visit").raise_for_status().json()
    assert "replies" in planner.calls[-3]["required"]
    assert "合成签署材料清单第3份" in str(result) and "合成签署材料清单第0份" not in str(result)
    assert ToolLearning(PilotStore(store.path)).approved("visit", "previous") == "replies"
    planner.choices = ["offline"]
    counterexample = ask(*cases[4], goal="visit").raise_for_status().json()
    assert counterexample["steps"][-1]["tool"] == "replies" and not counterexample["steps"][-1]["items"]
    paused, = discoveries(terminal)
    assert (paused["state"], paused["last_decision"]) == ("paused", "counterexample")
    planner.choices = ["offline"]
    assert "合成签署" not in ask(*cases[3], goal="visit").raise_for_status().text


def test_discovery_ticket_preserves_prior_checks_and_rejects_wrong_scope_or_changed_snapshot(signed_cases):
    _, terminal, cases, planner = signed_cases
    report(*cases[0], body="合成已查最新材料")
    planner.choices = ["previous", "reports", "agenda", "finish"]
    plan = ask(*cases[0], goal="visit").raise_for_status().json()
    offer, = plan["discovery"]
    ticket = offer["retry"]
    assert supplement(cases[1], ticket).status_code == 409
    assert supplement(cases[0], ticket, "continuity").status_code == 409
    assert supplement(cases[0], ticket.replace("replies", "history")).status_code == 409
    assert not discoveries(terminal)
    fixed = supplement(cases[0], ticket).raise_for_status().json()
    assert "合成已查最新材料" in str(fixed) and "合成签署材料清单第0份" in str(fixed)
    assert not fixed["offers"] and not fixed.get("discovery")
    report(*cases[0], body="合成发生变化")
    assert supplement(cases[0], ticket).status_code == 409


def test_discovery_scoped_by_goal_and_not_duplicated_when_two_sources_are_empty(signed_cases):
    _, terminal, cases, planner = signed_cases
    planner.choices = ["reports", "replies", "finish"]
    plan = ask(*cases[0]).raise_for_status().json()
    assert not plan["offers"]
    offer, = plan["discovery"]
    assert (offer["failed"], offer["tool"]) == ("reports", "agenda")
    assert supplement(cases[0], offer["retry"], "followup").is_success
    route, = discoveries(terminal)
    assert (route["goal"], route["failed"], route["recovery"]) == ("followup", "reports", "agenda")
    planner.choices = ["reports", "replies", "finish"]
    empty = ask(*cases[4]).raise_for_status().json()
    assert [o["tool"] for o in empty["offers"]] == ["agenda"]
    assert not empty.get("discovery")
    assert approve(terminal, dict(route, goal="continuity", recovery="reports")).status_code == 400


def workspace(store, namespace=""):
    previsit = Previsit(store, None)
    return TimelineWorkspace(PatientTimeline(store, namespace), TimelineProgress(store),
                             FollowupCadence(store, previsit), previsit, None)


def test_required_sources_are_not_learned_or_allowed_to_expand_patient_scope(tmp_path):
    store = PilotStore(tmp_path / "requested.sqlite")
    timeline = workspace(store)
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite, role="patient")
    question(store, patient, visit, "合成留言")
    answer(store, doctor, nurse, visit, "合成署名回复")
    store.record_checkin(patient, visit, 1, "same", "合成更正资料", uuid4().hex)
    required = ("reports", "reports", "replies", "history", "submit")
    result = asyncio.run(timeline.ask(patient, visit, 1, "visit", required=required))
    assert [s["tool"] for s in result["steps"]] == ["previous", "agenda", "reports", "replies"]
    assert not result.get("discovery") and not result["offers"]
    with store.tx() as db:
        assert not db.execute("SELECT * FROM followup_tool_observations").fetchall()
    _, code = store.coordinator("合成协调员")
    local = store.publish(store.login(code), plan(6), uuid4().hex)
    access, visit = local["access_code"], local["id"]
    assert access and visit
    result = asyncio.run(timeline.ask(store.login(access), visit, 1, "visit", required=("previous", "history")))
    assert [s["tool"] for s in result["steps"]] == ["agenda"]


def test_cross_specialty_supplement_rechecks_the_missing_share_and_authority(visits):
    store, appointment, _ = visits
    appointment(0, "orthopedics", text="合成待选事项")
    current = appointment(1, "cardiology")
    timeline = workspace(store, NAMESPACE)
    memory = LongitudinalMemory(store)

    def run(ticket=""):
        return asyncio.run(timeline.ask(current["patient"], current["visit"], 1, "continuity", ticket))

    first = run()
    offer, = first["discovery"]
    assert (offer["failed"], offer["tool"]) == ("history", "previous")
    assert "合成待选事项" not in str(first)
    candidate, = read(memory, current)["candidates"]
    change(memory, current, candidate, "share")
    with pytest.raises(WorkflowError) as changed:
        run(offer["retry"])
    assert changed.value.status == 409
    entry, = read(memory, current)["entries"]
    change(memory, current, entry, "revoke")
    refreshed = run()
    assert "合成待选事项" not in str(refreshed)
    recovery, = refreshed["discovery"]
    store.set_hospital_scope(current["nurse_id"], NAMESPACE, "TEST-A", "")
    with pytest.raises(WorkflowError) as denied:
        run(recovery["retry"])
    assert denied.value.status == 403
    with store.tx() as db:
        assert not db.execute("SELECT * FROM followup_tool_observations").fetchall()


def test_retry_on_partial_result_preserves_explicit_queries_without_crediting_a_new_route(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "partial.sqlite")
    timeline = workspace(store, NAMESPACE)
    visit, invite, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite, role="patient")
    store.record_checkin(patient, visit, 1, "same", "合成需要保留的近况", uuid4().hex)
    execute = timeline._execute
    outage = True

    def unavailable(tool, *args):
        if outage and tool == "history":
            raise WorkflowError(503, "合成临时故障")
        return execute(tool, *args)

    monkeypatch.setattr(timeline, "_execute", unavailable)
    result = asyncio.run(timeline.ask(patient, visit, 1, "visit", required=("reports", "history")))
    assert result["partial"] and "合成需要保留的近况" in str(result)
    outage = False
    retried = asyncio.run(timeline.ask(patient, visit, 1, "visit", result["retry"]))
    assert not retried["partial"] and "合成需要保留的近况" in str(retried)
    with store.tx() as db:
        assert not db.execute("SELECT * FROM followup_tool_observations").fetchall()


def test_review_ticket_bound_to_request_and_validated_before_writing(signed_clinic):
    store, _, cases, *_ = signed_clinic
    visit, invite = cases[0]
    patient = store.login(invite, role="patient")
    timeline = workspace(store)
    args = patient, visit, 1, "visit"
    review = asyncio.run(timeline.ask(*args, context="first-request"))
    offer, = review["discovery"]
    retry = offer["retry"]
    for changed in ("another-request", ""):
        with pytest.raises(WorkflowError) as invalid:
            asyncio.run(timeline.ask(*args, retry, context=changed))
        assert invalid.value.status == 409

    def changed_list(db):
        assert db.in_transaction
        assert not db.execute("SELECT * FROM followup_tool_observations").fetchall()
        raise WorkflowError(409, "清单已变化")

    with pytest.raises(WorkflowError, match="清单已变化"):
        asyncio.run(timeline.ask(*args, retry, context="first-request", validate=changed_list))
    with store.tx() as db:
        assert not db.execute("SELECT * FROM followup_tool_observations").fetchall()
    result = asyncio.run(timeline.ask(*args, retry, context="first-request"))
    assert "合成签署材料清单第0份" in str(result)


def test_discovered_route_cannot_override_an_existing_approval(signed_cases):
    store, terminal, cases, planner = signed_cases
    for case in cases[:3]:
        report(*case)
        planner.choices = ["previous", "reports", "agenda", "finish"]
        result = ask(*case, goal="visit").raise_for_status().json()
        offer, = result["discovery"]
        confirm(case, supplement(case, offer["retry"]).raise_for_status().json())
    rules = terminal.get(REVIEW).raise_for_status().json()["rules"]
    old = next(rule for rule in rules if rule["recovery"] == "reports")
    new, = discoveries(terminal)
    assert old["can_approve"] and new["can_approve"]
    approve(terminal, old).raise_for_status()
    assert approve(terminal, new).status_code == 409
    competing, = discoveries(terminal)
    assert not competing["can_approve"]
    # Empty replies must not pause a different recovery for the same trigger.
    report(*cases[4])
    planner.choices = ["replies", "previous", "reports", "agenda"]
    ask(*cases[4], goal="visit").raise_for_status()
    assert discoveries(terminal) == [competing]
    assert ToolLearning(store).approved("visit", "previous") == "reports"


def test_mobile_patient_corrections_reach_terminal_and_change_next_patients_plan(signed_clinic, browser):
    store, _, cases, (_, terminal_code), _ = signed_clinic

    def prepare(origin, i, *, manual):
        with browser.new_context(viewport={"width": 320, "height": 740}, has_touch=True) as ctx:
            page = ctx.new_page()
            page.goto(origin + "/preparation#invite=" + cases[i][1])
            page.get_by_role("button", name="一键整理复诊要点").tap()
            result = page.locator("#patient-timeline .timeline-brief")
            button = result.get_by_role("button", name="补查医护回复")
            if manual:
                button.tap()
                expect(result).to_contain_text("已按你的选择补查")
            expect(result).to_contain_text(f"合成签署材料清单第{i}份")
            expect(button).to_have_count(0)
            if manual:
                with page.expect_response("**/timeline/feedback") as vote:
                    result.get_by_role("button", name="解决了", exact=True).tap()
                assert vote.value.json() == {"helpful": True}
                expect(result).to_contain_text("已收到你的反馈")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    with voice_browser_server(store.path, None) as origin:
        for i in range(3):
            prepare(origin, i, manual=True)
        with browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as staff:
            desk = staff.new_page()
            desk.goto(origin + "/preparation")
            desk.get_by_label("访问码", exact=True).fill(terminal_code)
            desk.get_by_role("button", name="进入工作区", exact=True).tap()
            panel = desk.locator("#terminal-tool-learning")
            panel.locator("summary").tap()
            item = panel.locator("li").filter(has_text="从患者主动补查中发现")
            expect(item).to_contain_text("核对医护回复")
            expect(item).to_contain_text("患者累计反馈 · 已解决 3，未解决 0")
            expect(item).to_contain_text("本轮待反馈 0")
            expect(panel).not_to_contain_text("合成签署材料清单")
            item.get_by_role("button", name="审核并启用").tap()
            expect(panel).to_contain_text("已启用恢复策略。")
        prepare(origin, 3, manual=False)


@pytest.fixture
def approved_replies(signed_cases):
    _, terminal, cases, planner = signed_cases
    for case in cases[:3]:
        planner.choices = ["previous", "agenda", "finish"]
        offer, = ask(*case, goal="visit").raise_for_status().json()["discovery"]
        confirm(case, supplement(case, offer["retry"]).raise_for_status().json())
    route, = discoveries(terminal)
    approve(terminal, route).raise_for_status()
    return terminal, cases, planner


@pytest.mark.parametrize("order", [("replies", "previous"), ("previous", "replies")])
def test_active_rule_pauses_on_two_empty_sources_in_either_query_order(approved_replies, order):
    terminal, cases, planner = approved_replies
    for (patient, path), has_reply in zip(cases[3:], (True, False), strict=True):
        planner.choices = [*order, "agenda", "finish"]
        response = send(patient, path + "/ask-plan", {
            "revision": "1", "question": "复诊还缺哪些材料？护士有回复吗？",
        }).raise_for_status().json()["preparation"]
        assert response["mode"] == "model" and "replies" in planner.calls[-4]["required"]
        assert [r["tool"] for r in planner.calls[-2]["results"]] == list(order)
        route, = discoveries(terminal)
        if has_reply:
            assert (route["state"], route["positive"]) == ("active", 3)
        else:
            assert (route["state"], route["last_decision"]) == ("paused", "counterexample")


def test_earlier_optional_lookup_does_not_inflate_approval_or_reopen_a_paused_rule(approved_replies, monkeypatch):
    terminal, cases, planner = approved_replies
    active, = discoveries(terminal)
    planner.choices = ["replies", "previous", "agenda", "finish"]
    plan = ask(*cases[3], goal="visit").raise_for_status().json()
    assert "合成签署材料清单第3份" in str(plan)
    offer, = plan["offers"]
    assert "合成签署材料清单第3份" in supplement(cases[3], offer["retry"]).raise_for_status().text
    assert discoveries(terminal) == [active]

    execute = TimelineWorkspace._execute

    def pause_during_lookup(self, tool, *args):
        if tool == "agenda":
            approve(terminal, active, "pause").raise_for_status()
            monkeypatch.setattr(TimelineWorkspace, "_execute", execute)
        return execute(self, tool, *args)

    monkeypatch.setattr(TimelineWorkspace, "_execute", pause_during_lookup)
    planner.choices = ["replies", "previous", "agenda", "finish"]
    ask(*cases[4], goal="visit").raise_for_status()
    paused, = discoveries(terminal)
    assert (paused["last_decision"], paused["negative"]) == ("pause", 0)


def test_prior_empty_lookup_cannot_pause_a_rule_after_authority_changes(approved_replies, monkeypatch):
    terminal, cases, planner = approved_replies
    active, = discoveries(terminal)
    execute = TimelineWorkspace._execute
    verified = False

    def withdrawn(self, tool, *args):
        nonlocal verified
        if tool == "previous":
            if verified:
                raise WorkflowError(403, "合成接诊权限变更")
            verified = True
        return execute(self, tool, *args)

    monkeypatch.setattr(TimelineWorkspace, "_execute", withdrawn)
    planner.choices = ["replies", "previous", "agenda", "finish"]
    assert ask(*cases[4], goal="visit").status_code == 403
    assert discoveries(terminal) == [active]


def test_shared_context_withdrawn_after_the_answer_blocks_feedback(visits):
    from continucare_v2.preparation_review import record_feedback, review_preparation

    store, appointment, _ = visits
    appointment(0, "orthopedics", text="请带术后复诊资料。")
    current = appointment(1, "cardiology")
    timeline = workspace(store, NAMESPACE)
    memory = LongitudinalMemory(store)
    candidate, = read(memory, current)["candidates"]
    change(memory, current, candidate, "share")
    entry, = read(memory, current)["entries"]
    patient, visit = current["patient"], current["visit"]
    question(store, patient, visit, "复诊准备什么？")
    answer(store, current["doctor"], current["nurse"], visit, "复诊请带上身份证。")
    args = (timeline, patient, visit, 1, "结合跨科事项看复诊材料还缺什么？")
    with start_blocking_portal() as portal:
        first = portal.call(review_preparation, *args, ("history",), "")["preparation"]
        offer = next(o for o in first["offers"] if o["tool"] == "replies")
        response = portal.call(review_preparation, *args, ("history",), offer["retry"])["preparation"]
    ticket = response["feedback"]
    change(memory, current, entry, "revoke")
    for value in (ticket, ticket.removeprefix("h.")):
        with pytest.raises(WorkflowError) as changed:
            record_feedback(*args, "no", value)
        assert changed.value.status == 409
