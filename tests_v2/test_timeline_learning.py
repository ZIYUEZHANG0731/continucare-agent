"""Measure retries and new task planning through authenticated pilot requests."""

from contextlib import ExitStack, contextmanager

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import pause_patient, status
from test_followup_team import team as team  # noqa: PLC0414
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, send
from test_pilot_learning import clinic as clinic  # noqa: PLC0414
from test_timeline_workspace import Script, ask, report

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore
from continucare_v2.store import WorkflowError
from continucare_v2.timeline_workspace import TimelineWorkspace

REVIEW = "/api/terminal/tool-learning"


def clients(stack, clinic, planner):
    store, _, cases, (_, key), _ = clinic
    app = create_pilot_app(store.path, origin=ORIGIN, timeline_planner=planner)

    def login(path, code):
        client = stack.enter_context(TestClient(app, base_url=ORIGIN))
        send(client, path, {"code": code}).raise_for_status()
        return client

    return login("/api/login", key), [(login("/api/invite", code), "/api/visits/" + visit) for visit, code in cases]


def test_planner_json_contract_with_format_enforcing_endpoint(clinic):
    replies = iter(["reports", "replies", "finish"])

    def provider(method, path, data, headers):
        if data["response_format"]["type"] == "json_object" and "json" not in data["messages"][0]["content"].lower():
            return 400, {"error": {"type": "invalid_request_error"}}
        return 200, {"choices": [{"message": {"content": '{"tool":"' + next(replies) + '"}'}}]}

    with stub_api(provider) as url, ExitStack() as stack:
        _, cases = clients(stack, clinic, CompatibleFocus(url, "synthetic"))
        assert ask(*cases[0]).raise_for_status().json()["mode"] == "model"


def rule(terminal, goal, recovery):
    rules = terminal.get(REVIEW).raise_for_status().json()["rules"]
    return next(r for r in rules if (r["goal"], r["recovery"]) == (goal, recovery))


def approve(terminal, candidate, operation="approve"):
    return send(terminal, REVIEW, {k: candidate[k] for k in ("goal", "failed", "recovery", "basis")} |
                {"operation": operation})


def test_learned_empty_lookup_recovery_changes_an_unseen_patients_plan(clinic):
    planner = Script()
    with ExitStack() as stack:
        terminal, cases = clients(stack, clinic, planner)
        for index, (patient, path) in enumerate(cases):
            report(patient, path, f"合成记录第{index}号")
        for patient, path in cases[:3]:
            planner.choices = ["previous", "reports", "agenda", "finish"]
            ask(patient, path, "visit").raise_for_status()
        candidate = rule(terminal, "visit", "reports")
        assert candidate["can_approve"] and candidate["positive"] == 3
        assert "合成记录" not in terminal.get(REVIEW).text
        assert cases[0][0].get(REVIEW).status_code == 403
        planner.choices = ["previous", "agenda", "finish"]
        before = ask(*cases[3], "visit").raise_for_status().json()
        assert "合成记录" not in str(before)
        approve(terminal, candidate).raise_for_status()
        planner.choices = ["previous", "agenda", "reports", "finish"]
        after = ask(*cases[3], "visit").raise_for_status().json()
        assert "reports" in planner.calls[-3]["required"]
        assert "合成记录第3号" in str(after) and "合成记录第0号" not in str(after)
        assert "合成记录" not in str(planner.calls)
        approve(terminal, rule(terminal, "visit", "reports"), "pause").raise_for_status()
        planner.choices = ["offline"]
        assert "合成记录" not in ask(*cases[4], "visit").text


def test_transient_failure_learns_from_scoped_retries_and_pauses_on_failure(clinic, monkeypatch):
    execute = TimelineWorkspace._execute
    failures = {}
    recovered = {"tool": "history", "state": "found", "items": [{"text": "已授权合成事项", "source": "合成原件"}]}

    def sometimes_unavailable(self, tool, token, visit, revision):
        if tool == "history":
            if failures.get(visit, 0):
                failures[visit] -= 1
                raise WorkflowError(503, "临时不可用")
            return recovered
        return execute(self, tool, token, visit, revision)

    monkeypatch.setattr(TimelineWorkspace, "_execute", sometimes_unavailable)
    with ExitStack() as stack:
        terminal, cases = clients(stack, clinic, None)

        def fail(pair, count=1):
            patient, path = pair
            failures[path.split("/")[-1]] = count
            return ask(patient, path, "continuity").raise_for_status().json()

        def retry(pair, receipt):
            patient, path = pair
            return send(patient, path + "/timeline/ask", {"revision": "1", "goal": "continuity", "retry": receipt})

        for pair in cases[:3]:
            partial = fail(pair)
            assert partial["partial"] and "已授权合成事项" not in str(partial)
            assert retry(cases[-1], partial["retry"]).status_code == 409
            assert retry(pair, "a" * 64).status_code == 409
            assert "已授权合成事项" in retry(pair, partial["retry"]).raise_for_status().text
        candidate = rule(terminal, "continuity", "history")
        assert candidate["can_approve"] and candidate["positive"] == 3
        assert fail(cases[3])["partial"]
        approve(terminal, candidate).raise_for_status()
        recovered_plan = fail(cases[3])
        assert not recovered_plan["partial"] and "已授权合成事项" in str(recovered_plan)
        assert recovered_plan["recovered"]
        assert fail(cases[4], 2)["partial"]
        assert rule(terminal, "continuity", "history")["state"] == "paused"
        assert fail(cases[3])["partial"]


@pytest.mark.parametrize("code", [403, 409])
def test_permission_or_version_changes_do_not_generate_retry_evidence(clinic, monkeypatch, code):
    with ExitStack() as stack:
        terminal, cases = clients(stack, clinic, None)
        before = terminal.get(REVIEW).raise_for_status().json()

        def denied(*_):
            raise WorkflowError(code, "已变更")

        monkeypatch.setattr(TimelineWorkspace, "_execute", denied)
        response = ask(*cases[0], "continuity")
        assert response.status_code == code and "retry" not in response.text
        assert terminal.get(REVIEW).json() == before


def test_terminal_reviews_real_lookups_and_can_disable_recovery(browser, clinic):
    store, _, _, (_, terminal_key), _ = clinic
    planner = Script()
    with ExitStack() as stack:
        _, cases = clients(stack, clinic, planner)
        for patient, path in cases[:3]:
            report(patient, path, "合成近况不进入审核")
            planner.choices = ["previous", "reports", "agenda", "finish"]
            ask(patient, path, "visit").raise_for_status()
    with (voice_browser_server(store.path, None) as origin,
          browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as ctx):
        page = ctx.new_page()
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(terminal_key)
        page.get_by_role("button", name="进入工作区", exact=True).tap()
        panel = page.locator("#terminal-tool-learning")
        panel.locator("summary").tap()
        expect(panel).to_contain_text("本轮成功 3")
        expect(panel).not_to_contain_text("合成近况不进入审核")
        panel.get_by_role("button", name="审核并启用").tap()
        expect(panel).to_contain_text("已启用恢复策略。")
        panel.scroll_into_view_if_needed()
        capture(page, "terminal-learning", full_page=False)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        panel.get_by_role("button", name="暂停策略").tap()
        expect(panel).to_contain_text("已暂停恢复策略。")


def test_cross_specialty_task_only_checks_authorized_instructions_and_agenda(clinic):
    planner = Script()
    with ExitStack() as stack:
        _, cases = clients(stack, clinic, planner)
        patient, path = cases[0]
        report(patient, path, "本次近况不属于跨科签署事项")
        planner.choices = ["history", "agenda", "reports", "finish"]
        response = ask(patient, path, "continuity").raise_for_status().json()
        assert "本次近况" not in str(response)
        assert response["mode"] == "fallback"
        assert all(set(c["available"]) <= {"previous", "agenda", "history", "finish"} for c in planner.calls)


def test_manual_supplement_bound_to_missing_source_and_current_snapshot(clinic):
    with ExitStack() as stack:
        terminal, cases = clients(stack, clinic, None)
        for patient, path in cases[:3]:
            report(patient, path)
            plan = ask(patient, path, "visit").raise_for_status().json()
            assert "合成记录已散步" not in str(plan)
            offer, = plan["offers"]
            assert (offer["failed"], offer["tool"]) == ("previous", "reports")
            args = {"goal": "visit", "revision": "1", "retry": offer["retry"]}
            url = path + "/timeline/ask"
            assert send(patient, url, dict(args, goal="followup")).status_code == 409
            assert send(patient, url, dict(args, retry="f" * 64)).status_code == 409
            for _ in range(2):
                corrected = send(patient, url, args).raise_for_status().json()
                assert corrected["mode"] == "manual" and "合成记录已散步" in str(corrected)
            report(patient, path, "合成新近况")
            assert send(patient, url, args).status_code == 409
        candidate = rule(terminal, "visit", "reports")
        assert candidate["positive"] == 3 and candidate["can_approve"]
        approve(terminal, candidate).raise_for_status()
        patient, path = cases[-1]
        report(patient, path, "新病例三月回访")
        learned = ask(patient, path, "visit").raise_for_status().json()
        assert "新病例三月回访" in str(learned)
        assert not learned["offers"]


@pytest.mark.parametrize("change", ["withdrawn", "unavailable"])
def test_final_memory_check_follows_slow_agenda_and_discards_stale_content(clinic, monkeypatch, change):
    execute = TimelineWorkspace._execute
    checked = 0

    def read(self, tool, *args):
        nonlocal checked
        if tool == "agenda":
            checked += 1
        if tool == "history":
            if checked == 2:
                if change == "unavailable":
                    raise WorkflowError(503, "历史记录无法复核")
                return {"tool": tool, "state": "empty", "items": []}
            return {"tool": tool, "state": "found", "items": [{"text": "待复核的合成原文"}]}
        return execute(self, tool, *args)

    monkeypatch.setattr(TimelineWorkspace, "_execute", read)
    with ExitStack() as stack:
        terminal, cases = clients(stack, clinic, None)
        before = terminal.get(REVIEW).json()
        result = ask(*cases[0], "continuity")
        assert "待复核的合成原文" not in result.text
        if change == "withdrawn":
            assert result.status_code == 409
        else:
            plan = result.raise_for_status().json()
            assert plan["partial"] and plan["retry"]
            assert any(s["tool"] == "agenda" and s["items"] for s in plan["steps"])
        assert terminal.get(REVIEW).json() == before


def test_patient_can_recover_a_missed_lookup_from_the_mobile_timeline(clinic, browser):
    store, _, _, _, _ = clinic
    with ExitStack() as stack:
        _, cases = clients(stack, clinic, None)
        report(*cases[0], "合成近况由患者补查取回")
    invite = clinic[2][0][1]
    with (voice_browser_server(store.path, None) as origin,
          browser.new_context(viewport={"width": 360, "height": 760}, has_touch=True) as ctx):
        page = ctx.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        panel = page.locator("#patient-timeline")
        panel.locator("summary").tap()
        panel.get_by_role("button", name="整理复诊要点").tap()
        answer = panel.locator(".timeline-brief")
        expect(answer).not_to_contain_text("合成近况由患者补查取回")
        answer.get_by_role("button", name="补查近期近况").tap()
        expect(answer).to_contain_text("已按你的选择补查")
        expect(answer).to_contain_text("合成近况由患者补查取回")
        expect(answer.get_by_role("button", name="补查近期近况")).to_have_count(0)
        capture(page, "patient-corrected-lookup", full_page=False)


def test_memory_withdrawn_while_waiting_for_learning_write_is_not_delivered(clinic, monkeypatch):
    execute, transaction = TimelineWorkspace._execute, PilotStore.tx
    available = True
    failing = True
    revoke_on_write = False

    @contextmanager
    def delayed(self, **kwargs):
        nonlocal available
        if kwargs.get("write") and revoke_on_write:
            available = False
        with transaction(self, **kwargs) as db:
            yield db

    def query(self, tool, *args):
        if tool != "history":
            return execute(self, tool, *args)
        if failing:
            raise WorkflowError(503, "合成暂时故障")
        items = [{"text": "不应返回的已撤回事项"}] if available else []
        return {"tool": tool, "state": "found" if items else "empty", "items": items}

    monkeypatch.setattr(PilotStore, "tx", delayed)
    monkeypatch.setattr(TimelineWorkspace, "_execute", query)
    with ExitStack() as stack:
        terminal, cases = clients(stack, clinic, None)
        patient, path = cases[0]
        ticket = ask(patient, path, "continuity").raise_for_status().json()["retry"]
        failing = False
        revoke_on_write = True
        result = send(patient, path + "/timeline/ask", {"goal": "continuity", "revision": "1", "retry": ticket})
        assert not available and result.status_code == 409
        assert "不应返回的已撤回事项" not in result.text
        assert rule(terminal, "continuity", "history")["positive"] == 0


def test_pause_while_waiting_for_learning_write_discards_outdated_agenda(cadence, team, monkeypatch):
    patient, _, doctor, terminal, path, *_ = team
    fields, move, _ = cadence
    send(doctor, path + "/cadence", fields).raise_for_status()
    patient.get(path).raise_for_status()
    move(0, 10)
    schedule = status(patient, path)["schedule"]
    offer, = ask(patient, path).raise_for_status().json()["offers"]
    assert offer["tool"] == "agenda"
    transaction = PilotStore.tx
    paused = False

    @contextmanager
    def delayed(self, **kwargs):
        nonlocal paused
        if kwargs.get("write") and not paused:
            paused = True
            pause_patient(patient, path, schedule, fields["starts"]).raise_for_status()
        with transaction(self, **kwargs) as db:
            yield db

    monkeypatch.setattr(PilotStore, "tx", delayed)
    result = send(patient, path + "/timeline/ask", {"goal": "followup", "revision": "1", "retry": offer["retry"]})
    assert paused and result.status_code == 409
    assert "可以先完成今天的随访签到" not in result.text
    assert rule(terminal, "followup", "agenda")["positive"] == 0


def test_patient_quick_review_asks_once_only_after_explicit_request(clinic, browser):
    store, _, cases, _, _ = clinic
    _, invite = cases[0]
    with (voice_browser_server(store.path, None) as origin,
          browser.new_context(viewport={"width": 320, "height": 740}, has_touch=True) as ctx):
        page = ctx.new_page()
        requests = []
        page.on("request", lambda req: requests.append(req) if req.url.endswith("/timeline/ask") else None)
        page.goto(origin + "/preparation#invite=" + invite)
        timeline = page.locator("#patient-timeline")
        quick = page.get_by_role("button", name="一键整理复诊要点", exact=True)
        expect(quick).to_be_visible(timeout=2000)
        timeline.locator("summary").tap()
        expect(timeline.get_by_role("button", name="整理复诊要点")).to_be_visible()
        expect(quick).to_be_hidden()
        timeline.locator("summary").tap()
        assert not requests
        quick.tap()
        expect(timeline.locator(".timeline-brief")).to_be_visible()
        assert [req.post_data_json["goal"] for req in requests] == ["visit"]
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        timeline.locator("summary").tap()
        expect(quick).to_be_visible()
        timeline.locator("summary").tap()
        expect(timeline.get_by_role("button", name="整理复诊要点")).to_be_enabled()
        expect(timeline.locator(".timeline-brief")).to_be_hidden()
        assert len(requests) == 1
