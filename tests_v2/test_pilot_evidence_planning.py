import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, Lock
from time import monotonic

import pytest
from test_clinical_rag import FOLLOWUP_QUOTE, HOSPITAL_QUOTE
from test_followup_cadence import amend
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send
from test_pilot_evidence import CORRECTION, LOCAL_QUOTE, sources
from test_pilot_evidence import evidence_case as evidence_case  # noqa: PLC0414
from test_pilot_evidence import evidence_hospital as evidence_hospital  # noqa: PLC0414

from continucare_v2.pilot_evidence import PilotEvidence
from continucare_v2.pilot_evidence_planning import EvidencePlanning, EvidenceReadPlan


class Choice:
    def __init__(self, result, hold=None):
        self.result = result
        self.inputs = []
        self.hold = hold

    def complete_json(self, prompt, observations, *, timeout):
        self.inputs.append((prompt, observations, timeout))
        if self.hold:
            entered, release = self.hold
            entered.set()
            assert release.wait(3)
        return self.result


@pytest.mark.parametrize(("sources", "requirements", "proposed", "review", "expected"), [
    (("record", "followup"), (1, 1), None, None, "record"),
    (("followup", "record"), (1, 1), None, None, "record"),
    (("record", "followup"), (1, 3), "followup", None, "followup"),
    (("record", "followup"), (1, 3), "record", None, "followup"),
    (("record", "followup"), (1, 3), None, "record", "followup"),
    (("record", "followup"), (1, 1), None, "followup", "followup"),
    (("record", "followup"), (1, 1), None, "", None),
], ids=["tie", "reversed-tie", "higher-count", "planner-lower-count", "reviewer-lower-count", "reviewer-tie", "reviewer-stop"])
def test_repair_uses_one_tool_and_respects_current_evidence_priority(sources, requirements, proposed, review, expected):
    planner = Choice({"retry": proposed}) if proposed is not None else None
    reviewer = Choice({"retry": review}) if review is not None else None
    policy = EvidencePlanning(planner=planner, reviewer=reviewer)
    plan = EvidenceReadPlan(sources, dict(zip(sources, requirements, strict=True)))
    before = {kind: {"state": "offline", "excerpts": [], "read_at": ""} for kind in sources}
    reads = dict(before)
    called = []

    def read(kind):
        called.append(kind)
        return {"state": "found", "excerpts": [], "read_at": "synthetic"}

    asyncio.run(policy.repair(plan, reads, read, lambda: None, monotonic() + 5))
    assert called == ([expected] if expected else [])
    assert {kind for kind, result in reads.items() if result != before[kind]} == set(called)
    if planner and requirements[0] != requirements[1]:
        assert not planner.inputs


@pytest.fixture
def planned_case(request, monkeypatch):
    mode = request.param
    wait = (Event(), Event()) if mode in {"race", "slow"} else None
    proposal = {
        "two-model": "record", "invalid": "record", "race": "record", "slow": "record", "stop": "record",
        "planner-record": "record", "planner-followup": "followup", "planner-invalid": "patient",
        "reviewer-override": "followup", "reviewer-veto": "followup",
    }.get(mode)
    planner = Choice({"retry": proposal}, wait) if proposal else None
    reviewer = {
        "two-model": Choice({"retry": "followup"}),
        "invalid": Choice({"retry": "patient", "text": "invented clinical note"}),
        "stop": Choice({"retry": ""}),
        "reviewer-override": Choice({"retry": "record"}),
        "reviewer-veto": Choice({"retry": ""}),
    }.get(mode)
    if mode != "fixed":
        profile = EvidencePlanning(planner=planner, reviewer=reviewer)

        def with_profile(*args, **kwargs):
            return PilotEvidence(*args, **{**kwargs, "planning": profile})

        monkeypatch.setattr("continucare_v2.pilot.PilotEvidence", with_profile)
    return request.getfixturevalue("evidence_case"), planner, reviewer, wait


def fail_first_clinical_read(case, *, only_recovers=None):
    team, _, _, calls, *_ = case
    source = team[-1]
    prior = source["clinical"]
    counts = Counter()

    def endpoint(method, path, payload, headers):
        kind = "record" if "DocumentReference" in path else "followup"
        counts[kind] += 1
        if counts[kind] == 1 or (only_recovers is not None and kind != only_recovers):
            calls.append(kind)
            return 503, {}
        return prior(method, path, payload, headers)

    source["clinical"] = endpoint
    return counts


@pytest.mark.parametrize("planned_case, only_recovers, retried, suggested", [
    ("fixed", "followup", None, None),
    ("local", "followup", "record", None),
    ("two-model", "followup", "followup", "record"),
    ("invalid", "followup", "record", "record"),
    ("stop", "followup", None, "record"),
    ("planner-record", "record", "record", None),
    ("planner-followup", "followup", "followup", None),
    ("planner-invalid", "record", "record", None),
    ("reviewer-override", "record", "record", "followup"),
    ("reviewer-veto", "followup", None, "followup"),
], indirect=["planned_case"])
def test_fixed_and_adaptive_evidence_paths_preserve_partial_results(planned_case, only_recovers, retried, suggested):
    case, planner, reviewer, _ = planned_case
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = case
    counts = fail_first_clinical_read(case, only_recovers=only_recovers)
    result = send(doctor, path + "/evidence", fields)
    assert result.is_success, result.text
    lane = sources(result.json())
    assert lane["patient"]["citations"][0]["text"] == LOCAL_QUOTE
    assert lane["knowledge"]["citations"] and lane["knowledge"]["state"] == "available"
    for kind, quote in (("record", HOSPITAL_QUOTE), ("followup", FOLLOWUP_QUOTE)):
        if kind == retried == only_recovers:
            assert lane[kind]["citations"][0]["text"] == quote
        else:
            assert lane[kind] == {"kind": kind, "state": "offline", "citations": []}
    assert counts == {kind: 1 + (kind == retried) for kind in ("record", "followup")}
    assert len(calls) == sum(counts.values())
    assert "trace" not in result.json() and "plan" not in result.json()
    assert "invented clinical note" not in result.text
    if planner:
        assert len(planner.inputs) == 1
        seen = str(planner.inputs + (reviewer.inputs if reviewer else []))
        assert all(value not in seen for value in (LOCAL_QUOTE, path, "TEST-A", "糖化血红蛋白"))
    if reviewer:
        assert len(reviewer.inputs) == 1 and reviewer.inputs[0][1]["suggested"] == suggested


@pytest.mark.parametrize("planned_case", ["local", "two-model"], indirect=True)
def test_single_offline_source_is_recovered_without_waiting_for_models(planned_case):
    case, planner, reviewer, _ = planned_case
    team, fields, _, calls, *_ = case
    _, _, doctor, _, path, *_ = team
    source = team[-1]
    prior = source["clinical"]

    def endpoint(method, path, payload, headers):
        if "DocumentReference" in path and "record" not in calls:
            calls.append("record")
            return 503, {}
        return prior(method, path, payload, headers)

    source["clinical"] = endpoint
    result = send(doctor, path + "/evidence", fields)
    assert result.is_success
    lane = sources(result.json())
    assert lane["record"]["citations"] and lane["followup"]["citations"]
    assert sorted(calls) == ["followup", "record", "record"]
    assert (not planner or not planner.inputs) and (not reviewer or not reviewer.inputs)


@pytest.mark.parametrize("planned_case", ["race"], indirect=True)
def test_continuation_cannot_read_again_after_work_changed_while_planning(planned_case, monkeypatch):
    case, _, _, wait = planned_case
    (patient, _, doctor, _, path, *_), fields, _, calls, *_ = case
    entered, release = wait
    monkeypatch.setattr("continucare_v2.pilot_evidence_planning.MODEL_SECONDS", 3)
    fail_first_clinical_read(case)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(send, doctor, path + "/evidence", fields)
        try:
            assert entered.wait(2)
            assert amend(patient, path, fields["item"], "same", CORRECTION).is_success
        finally:
            release.set()
        response = pending.result(timeout=4)
    assert response.status_code == 409
    assert LOCAL_QUOTE not in response.text and CORRECTION not in response.text
    assert sorted(calls) == ["followup", "record"]


@pytest.mark.parametrize("planned_case", ["two-model"], indirect=True)
def test_complete_evidence_uses_the_direct_parallel_path(planned_case):
    case, planner, reviewer, _ = planned_case
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = case
    result = send(doctor, path + "/evidence", fields)
    assert result.is_success
    assert sources(result.json())["record"]["citations"]
    assert len(calls) == 2 and not planner.inputs and not reviewer.inputs


@pytest.mark.parametrize("planned_case", ["slow"], indirect=True)
def test_slow_planner_does_not_hold_the_case_open_or_prevent_local_repair(planned_case, monkeypatch):
    case, _, _, wait = planned_case
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = case
    entered, release = wait
    monkeypatch.setattr("continucare_v2.pilot_evidence_planning.MODEL_SECONDS", 0.2)
    fail_first_clinical_read(case)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(send, doctor, path + "/evidence", fields)
        try:
            assert entered.wait(2)
            reply = pending.result(timeout=2)
        finally:
            release.set()
    assert reply.is_success
    assert sources(reply.json())["record"]["state"] == "available"
    assert sorted(calls) == ["followup", "record", "record"]


def test_cli_can_configure_two_separate_model_providers_for_the_same_pilot(monkeypatch):
    import sys

    from continucare_v2 import __main__ as launcher

    captured = {}

    def app(*_args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setenv("CONTINUCARE_EVIDENCE_PLANNER_API_KEY", "synthetic-planner")
    monkeypatch.setenv("CONTINUCARE_EVIDENCE_REVIEWER_API_KEY", "synthetic-reviewer")
    monkeypatch.setattr(launcher, "create_pilot_app", app)
    monkeypatch.setattr(launcher.uvicorn, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sys, "argv", [
        "continucare", "--pilot", "--pilot-clinical-evidence", "--pilot-evidence-planning",
        "--his-base-url", "http://127.0.0.1:8765",
        "--evidence-planner-base-url", "http://127.0.0.1:8790/v1", "--evidence-planner-model", "synthetic-plan-model",
        "--evidence-reviewer-base-url", "https://reviewer.example.invalid/v1", "--evidence-reviewer-model", "synthetic-review-model",
    ])
    launcher.main()
    profile = captured["evidence_planning"]
    assert profile.planner.model == "synthetic-plan-model"
    assert profile.reviewer.model == "synthetic-review-model"
    assert profile.planner.base != profile.reviewer.base and profile.planner.key != profile.reviewer.key


@pytest.mark.parametrize(("planned_case", "question"), [
    ("local", ""), ("fixed", ""), ("fixed", "请核对病历中的糖化血红蛋白。"),
], indirect=["planned_case"], ids=["adaptive", "fixed-parallel", "fixed-single"])
def test_evidence_returns_verified_sources_even_if_a_hospital_read_remains_hung(planned_case, monkeypatch, question):
    case, _, _, _ = planned_case
    (_, _, doctor, _, path, *_), fields, _, calls, state, entered, release = case
    monkeypatch.setattr("continucare_v2.pilot_evidence.PLAN_SECONDS", 0.6)
    state["hold"] = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(send, doctor, path + "/evidence", {**fields, "question": question})
        try:
            assert entered.wait(2)
            reply = pending.result(timeout=2)
        finally:
            release.set()
    assert reply.is_success
    result = sources(reply.json())
    assert result["record"] == {"kind": "record", "state": "offline", "citations": []}
    assert result["patient"]["citations"] and result["knowledge"]["citations"]
    if question:
        assert "followup" not in result and calls == ["record"]
    else:
        assert result["followup"]["citations"] and sorted(calls) == ["followup", "record"]


@pytest.mark.parametrize("planned_case", ["local"], indirect=True)
def test_locked_final_evidence_audit_returns_a_retry_without_releasing_unverified_evidence(planned_case, cadence, monkeypatch):
    case, _, _, _ = planned_case
    (_, _, doctor, _, path, *_), fields, _, _, state, entered, release = case
    _, _, scheduler = cadence
    monkeypatch.setattr("continucare_v2.pilot_evidence.PLAN_SECONDS", 0.65)
    state["hold"] = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(send, doctor, path + "/evidence", fields)
        try:
            assert entered.wait(2)
            with scheduler.store.tx(write=True):
                release.set()
                reply = pending.result(timeout=1.5)
                assert reply.status_code == 503
                assert "请重试" in reply.json()["error"] and LOCAL_QUOTE not in reply.text
        finally:
            release.set()
    state["hold"] = False
    assert send(doctor, path + "/evidence", fields).is_success


@pytest.mark.parametrize("planned_case", ["two-model"], indirect=True)
def test_unavailable_hospital_configuration_never_dispatches_optional_models(planned_case, monkeypatch):
    case, planner, reviewer, _ = planned_case
    (_, _, doctor, _, path, *_), fields, _, calls, *_ = case
    original = PilotEvidence._snapshot

    def source_changed(self, *args):
        scope = original(self, *args)
        return replace(scope, binding={**scope.binding, "namespace": "previous-hospital"})

    monkeypatch.setattr(PilotEvidence, "_snapshot", source_changed)
    response = send(doctor, path + "/evidence", fields)
    assert response.is_success
    lanes = sources(response.json())
    assert all(lanes[key]["state"] == "offline" for key in ("record", "followup"))
    assert not calls and not planner.inputs and not reviewer.inputs


def test_busy_repair_keeps_the_observed_hospital_failure(monkeypatch):
    planning = EvidencePlanning()
    available = {"state": "live", "excerpts": [], "read_at": ""}
    offline = {"state": "offline", "excerpts": [], "read_at": ""}
    reads = {"record": offline, "followup": available}
    plan = EvidenceReadPlan(("record", "followup"), {"record": 1, "followup": 1})

    async def capacity_ran_out(_read, kind, _verify, _deadline):
        assert kind == "record"
        return {"state": "busy", "excerpts": [], "read_at": ""}

    monkeypatch.setattr(planning, "read_source", capacity_ran_out)
    receipt = asyncio.run(planning.repair(plan, reads, lambda _: {}, lambda: None, monotonic() + 1))
    assert receipt == ("repair:record:busy",)
    assert reads == {"record": offline, "followup": available}


@pytest.mark.parametrize(("blocked", "healthy"), [("record", "followup"), ("followup", "record")])
def test_healthy_evidence_source_remains_available_when_its_peer_saturates(blocked, healthy):
    planning = EvidencePlanning()
    release = Event()
    lock = Lock()
    entered = 0

    def read(kind):
        nonlocal entered
        if kind == blocked and not release.is_set():
            with lock:
                entered += 1
            assert release.wait(5)
        return {"state": "live", "excerpts": [], "read_at": kind}

    async def exercise():
        deadline = monotonic() + 5
        tasks = [
            asyncio.create_task(planning.read_source(read, blocked, lambda: None, deadline))
            for _ in range(8)
        ]
        try:
            async with asyncio.timeout(3):
                while True:
                    with lock:
                        started = entered
                    if started + sum(task.done() for task in tasks) == len(tasks):
                        break
                    await asyncio.sleep(.005)
            observed = [
                await planning.read_source(read, healthy, lambda: None, deadline)
                for _ in range(4)
            ]
        finally:
            release.set()
            original = await asyncio.gather(*tasks)
        assert [result["read_at"] for result in observed] == [healthy] * 4
        assert Counter(result["state"] for result in original) == {"live": 6, "busy": 2}
        assert (await planning.read_source(read, blocked, lambda: None, monotonic() + 1))["state"] == "live"

    asyncio.run(exercise())


def test_late_dual_outage_uses_remaining_time_on_the_evidence_read():
    planner = Choice({"retry": "followup"})
    reviewer = Choice({"retry": ""})
    planning = EvidencePlanning(planner=planner, reviewer=reviewer)
    offline = {"state": "offline", "excerpts": [], "read_at": ""}
    live = {"state": "live", "excerpts": [], "read_at": "synthetic"}
    reads = {"record": offline, "followup": offline}
    plan = EvidenceReadPlan(("record", "followup"), {"record": 2, "followup": 1})
    calls = []

    def read(kind):
        calls.append(kind)
        return live

    receipt = asyncio.run(planning.repair(plan, reads, read, lambda: None, monotonic() + 0.8))
    assert receipt[-1] == "repair:record:live"
    assert calls == ["record"] and reads == {"record": live, "followup": offline}
    assert not planner.inputs and not reviewer.inputs
