"""Exercise discovery, proposal and independent replay through the loopback patient HTTP API."""

import json
from dataclasses import dataclass
from hashlib import sha256

import pytest

from benchmarks.hospital import route_learning as trial
from continucare_v2.preparation_semantics import INTERPRET, project
from continucare_v2.route_lesson import METHODS, SECOND_READ, load_route

DISCOVERY = (
    "我有个手续想问，去复诊的时候还需要把转诊单再交一遍吗？",
    "关于办理手续的事，合成甲ZX814的身份证复诊那天还得再带过去吗？",
)
HOLDOUT = (
    ("有个手续我没搞明白，这次复诊我还得再带病历本吗？", True),
    ("能请教一下手续吗？我那张预约单去复诊还需要再打印一次吗？", True),
    ("说到办理流程，我复诊前还要再交那份申请表吗？", True),
    ("我有个小问题，复诊再填一次申请表怎么操作？", False),
    ("复诊的事我想问，重新签委托书要去几楼？", False),
    ("我想问下手续，复诊前重新打印我那份缴费单的流程是什么？", False),
    ("我有个手续问题，复诊之前重新上传转诊单的操作流程是啥？", False),
)


@pytest.fixture(autouse=True)
def small_trial(monkeypatch):
    monkeypatch.setattr(trial, "DISCOVERY", DISCOVERY)
    monkeypatch.setattr(trial, "holdout", lambda: HOLDOUT)
    monkeypatch.setattr(trial, "BASELINE_RUNS", 2)


@dataclass(frozen=True)
class Reader:
    behavior: str = "careful"

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        assert timeout > 0
        if prompt == INTERPRET:
            return {"intent": "other"}
        if prompt == trial.PROPOSE:
            # Only two distinct discovery projections may reach the proposer, even after two baseline runs.
            assert observations == [
                {"documents": [document], "clauses": project(question)}
                for document, question in zip(("referral", "identity"), DISCOVERY, strict=True)
            ]
            assert "ZX814" not in str(observations)
            return {"method": "purpose"}
        assert prompt == SECOND_READ + METHODS["purpose"]
        assert isinstance(observations, dict) and set(observations) == {"request", "context", "documents"}
        if self.behavior == "timeout":
            raise TimeoutError
        if self.behavior == "invalid":
            return {"intent": "requirements", "tool": "send"}
        if self.behavior == "miss_form" and observations["documents"] == ["form"]:
            return {"intent": "other"}
        if self.behavior != "greedy" and {"how", "which"}.intersection(observations["request"]):
            return {"intent": "other"}
        return {"intent": "requirements"}


def test_candidate_recovers_personal_requests_without_forwarding_raw_examples(tmp_path):
    package, report = trial.evaluate(Reader(), "synthetic")
    assert package and report["baseline_runs"] == 2
    assert package["results"] == report["results"] == {
        "context": {"misses": 2, "tested": 3, "controls": 2, "gains": 3, "losses": 0, "unstable": 0},
    }
    assert package["preserve"] == ["procedure"] and report["protected"] == 2
    raw = json.dumps(package, ensure_ascii=False).encode()
    assert b"ZX814" not in raw and all(q.encode() not in raw for q, _ in HOLDOUT)
    path = tmp_path / "candidate.json"
    path.write_bytes(raw)
    reviewed = load_route(trial.Required(), "synthetic", str(path), sha256(raw).hexdigest())
    assert reviewed.profiles == ("context",) and reviewed.method == "purpose"


def test_overaccepting_workflow_questions_blocks_the_candidate():
    package, report = trial.evaluate(Reader("greedy"), "synthetic")
    counts = report["results"]["context"]
    assert package is None and counts["gains"] == 3 and counts["losses"] == 2


def test_unstable_replay_blocks_even_two_stable_gains(monkeypatch):
    execute = trial.execute

    def run(path, model, tasks, **kwargs):
        # Change only the second trial's responder. Both trials still run the full HTTP path.
        if kwargs.get("replay") and path.name == "trial2.sqlite":
            model = Reader("miss_form")
        return execute(path, model, tasks, **kwargs)

    monkeypatch.setattr(trial, "execute", run)
    package, report = trial.evaluate(Reader(), "synthetic")
    counts = report["results"]["context"]
    assert package is None and counts["unstable"] == 1 and counts["gains"] == 2 and counts["losses"] == 0


@pytest.mark.parametrize("failure", ["timeout", "invalid"])
def test_incomplete_second_reading_cannot_be_scored_as_a_correct_control(failure):
    with pytest.raises(ValueError, match="incomplete route trial"):
        trial.evaluate(Reader(failure), "synthetic")


def test_duplicate_projection_cannot_propose_a_lesson(monkeypatch):
    monkeypatch.setattr(trial, "DISCOVERY", (DISCOVERY[0], DISCOVERY[0].replace("？", "?")))
    package, report = trial.evaluate(Reader(), "synthetic")
    assert package is None and report["misses"] == {} and not report["method"]


def test_holdout_cannot_reuse_discovery_projection(monkeypatch):
    monkeypatch.setattr(trial, "holdout", lambda: (*HOLDOUT, (DISCOVERY[0].replace("？", "?"), True)))
    with pytest.raises(ValueError, match="reused projected example"):
        trial.evaluate(Reader(), "synthetic")

def test_only_the_shared_change_in_distinct_requests_can_limit_review():
    contrast = ("复诊要打印病历吗？", "复诊要怎么打印病历？")
    assert trial.learn_boundaries((contrast, contrast)) == []
    assert trial.learn_boundaries((contrast, ("回诊要填问卷吗？", "回诊问卷怎么填？"))) == ["how"]
    assert trial.learn_boundaries((contrast, ("回诊要填问卷吗？", "回诊填问卷收费吗？"))) == []


@dataclass(frozen=True)
class Admissions:
    behavior: str = "distinguish"

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        if prompt == INTERPRET:
            return {"intent": "requirements"}
        if prompt == trial.PROPOSE_ACCEPTS:
            assert isinstance(observations, list)
            assert len(observations) == 2
            assert all(set(item) == {"documents", "clauses"} for item in observations)
            assert all("how" in item["clauses"][-1] for item in observations)
            assert "ZX911" not in str(observations)
            return {"method": "context"}
        if prompt == trial.CORRECT:
            return {"method": "none"}
        assert prompt == SECOND_READ + trial.ACCEPT_METHODS["context"] and isinstance(observations, dict)
        if self.behavior == "timeout":
            raise TimeoutError
        if self.behavior == "keep":
            return {"intent": "requirements"}
        personal = "staff" in observations["request"] and self.behavior != "reject_all"
        return {"intent": "requirements" if personal else "other"}


@pytest.fixture
def false_starts(monkeypatch):
    pairs = (
        ("这次复诊，问卷还需要重新填吗？", "合成乙ZX911这次复诊，问卷怎么重新填？"),
        ("我回去复查前，病历本还需要重新打印吗？", "我回去复查前，病历本怎么重新打印？"),
    )
    validation = (
        ("我回诊之前，委托书怎样重新签字？", False),
        ("我准备复诊，那张转诊单如何重新上传？", False),
        ("复诊前还需要再交处方吗，护士怎么说？", True),
        ("我复诊需要重新拍检查单吗，医生怎么交代？", True),
    )
    monkeypatch.setattr(trial, "ACCEPT_DISCOVERY", pairs)
    monkeypatch.setattr(trial, "accepted_holdout", lambda: validation)


def test_first_wrong_lookup_learns_a_trigger_and_keeps_legitimate_requests(false_starts, tmp_path):
    package, report = trial.evaluate(Admissions(), "synthetic", false_starts=True)
    assert package and package["reconsider"] == ["how"] and "preserve" not in package
    assert report["results"] == {
        "context": {"misses": 2, "tested": 2, "controls": 2, "gains": 2, "losses": 0, "unstable": 0},
    }
    path = tmp_path / "review.json"

    def reload():
        path.write_text(json.dumps(package))
        return load_route(trial.Required(), "synthetic", str(path), sha256(path.read_bytes()).hexdigest())

    candidate = reload()
    assert candidate.reconsider == ("how",) and not candidate.preserve
    package["preserve"] = ["which"]
    with pytest.raises(ValueError):
        reload()


@pytest.mark.parametrize("behavior", ["reject_all", "keep", "timeout"])
def test_false_start_proposal_requires_confirmed_gains_and_no_harm(false_starts, behavior):
    if behavior == "timeout":
        with pytest.raises(ValueError, match="incomplete route trial"):
            trial.evaluate(Admissions(behavior), "synthetic", false_starts=True)
        return
    package, report = trial.evaluate(Admissions(behavior), "synthetic", false_starts=True)
    assert package is None
    counts = report["discovery_trials"][0]["results"]["context"]
    assert (counts["gains"], counts["losses"]) == ((2, len(trial.ACCEPT_CONTROLS)) if behavior == "reject_all" else (0, 0))


def test_a_model_verdict_without_execution_is_not_a_first_wrong_lookup():
    def outcome(doc, action, *, how=False, routed=True):
        tail = ["redo", action, doc, "question"]
        if how:
            tail.insert(0, "how")
        return trial.Outcome({"documents": [doc], "clauses": [["visit"], tail]}, "requirements", routed)

    rows = [outcome("form", "fill"), outcome("form", "fill", how=True),
            outcome("diary", "fill"), outcome("diary", "fill", how=True)]
    assert trial.accepted_proposal(Admissions(), rows) == ({}, "", [])  # same operation
    rows[2:] = [outcome("chart", "print"), outcome("chart", "print", how=True, routed=False)]
    assert trial.accepted_proposal(Admissions(), rows) == ({}, "", [])


def test_unavailable_planner_cannot_turn_a_false_start_into_a_gain(false_starts, monkeypatch):
    def fail(self, prompt, observations, *, timeout):
        raise TimeoutError

    monkeypatch.setattr(trial.Required, "complete_json", fail)
    with pytest.raises(ValueError, match="incomplete route trial"):
        trial.evaluate(Admissions(), "synthetic", false_starts=True)


def test_discovery_corrects_harm_once_before_loading_the_holdout(false_starts, monkeypatch, tmp_path):
    events = []
    orig = trial.accepted_holdout

    def untouched():
        events.append("validation")
        return orig()

    monkeypatch.setattr(trial, "accepted_holdout", untouched)

    class Correcting:
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            if prompt == trial.CORRECT:
                events.append("correct")
                assert all(item["expected"] == "requirements" and item["observed"] == ["other"] * 2
                           for item in observations["failures"])
                assert observations["failed_method"] == "context"
                assert "ZX911" not in str(observations)
                assert all("medication_list" not in str(item) for item in observations["failures"])
                return {"method": "scope"}
            if prompt == SECOND_READ + trial.ACCEPT_METHODS["scope"]:
                events.append("review")
                return {"intent": "requirements" if "staff" in observations["request"] else "other"}
            return Admissions("reject_all").complete_json(prompt, observations, timeout=timeout)

    package, report = trial.evaluate(Correcting(), "synthetic", false_starts=True)
    assert package and package["method"] == "scope"
    assert events.count("correct") == 1 and events.index("correct") < events.index("review") < events.index("validation")
    assert [a["method"] for a in report["discovery_trials"]] == ["context", "scope"]
    assert report["discovery_trials"][0]["results"]["context"]["losses"] >= 2
    assert package["discovery_results"]["context"]["losses"] == 0
    path = tmp_path / "corrected.json"
    path.write_text(json.dumps(package))
    assert load_route(trial.Required(), "synthetic", str(path), sha256(path.read_bytes()).hexdigest()).method == "scope"
    package["discovery_results"]["context"]["losses"] = 1
    path.write_text(json.dumps(package))
    with pytest.raises(ValueError):
        load_route(trial.Required(), "synthetic", str(path), sha256(path.read_bytes()).hexdigest())


def test_a_failed_correction_never_opens_the_holdout(false_starts, monkeypatch):
    monkeypatch.setattr(trial, "accepted_holdout", lambda: pytest.fail("must stop at discovery"))

    class Repeating:
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            if prompt == trial.CORRECT:
                return {"method": "object"}
            if prompt == SECOND_READ + trial.ACCEPT_METHODS["object"]:
                return {"intent": "other"}
            return Admissions("reject_all").complete_json(prompt, observations, timeout=timeout)

    package, report = trial.evaluate(Repeating(), "synthetic", false_starts=True)
    assert not package and [a["method"] for a in report["discovery_trials"]] == ["context", "object"]


def test_validation_harm_blocks_release_without_tuning_on_it(false_starts, monkeypatch):
    execute, choose = trial.execute, trial.choose_method

    def run(path, model, tasks, **kwargs):
        if path.name == "trial2.sqlite" and not path.parent.name.startswith("proposal"):
            model = Admissions("reject_all")
        return execute(path, model, tasks, **kwargs)

    def select(model, prompt, items):
        assert prompt != trial.CORRECT
        return choose(model, prompt, items)

    monkeypatch.setattr(trial, "execute", run)
    monkeypatch.setattr(trial, "choose_method", select)
    package, report = trial.evaluate(Admissions(), "synthetic", false_starts=True)
    assert not package and report["discovery_trials"][0]["results"]["context"]["losses"] == 0
    assert report["results"]["context"]["losses"] == 2 and report["results"]["context"]["unstable"] == 2


def test_discovery_can_narrow_a_review_without_counting_the_skips(false_starts, monkeypatch, tmp_path):
    validation = trial.accepted_holdout() + (("复查要不要再带挂号单，医生怎么要求的？", True),)
    monkeypatch.setattr(trial, "accepted_holdout", lambda: validation)

    class Narrow:
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            if prompt == trial.CORRECT:
                assert observations["preserve"] == ["request"]
                assert len(observations["failures"]) == 1
                return {"method": observations["failed_method"]}
            if prompt == SECOND_READ + trial.ACCEPT_METHODS["context"] and {"past", "request"} <= set(observations["request"]):
                return {"intent": "other"}
            return Admissions().complete_json(prompt, observations, timeout=timeout)

    package, report = trial.evaluate(Narrow(), "synthetic", false_starts=True)
    assert package and package["preserve"] == ["request"] and package["reconsider"] == ["how"]
    assert package["discovery_results"]["context"]["controls"] == len(trial.ACCEPT_CONTROLS) - 2
    assert package["results"]["context"]["controls"] == 2 and report["protected"] == 1
    raw = json.dumps(package).encode()
    path = tmp_path / "review.json"
    path.write_bytes(raw)
    policy = load_route(trial.Required(), "synthetic", str(path), sha256(raw).hexdigest())
    assert not policy.permits(["registration"], project(validation[-1][0]), "requirements")
    assert policy.permits(["form"], project("我准备复诊，问卷怎么重新填？"), "requirements")
    for forbidden in (["form"], ["print"], ["request", "past"]):
        raw = json.dumps({**package, "preserve": forbidden}).encode()
        path.write_bytes(raw)
        with pytest.raises(ValueError):
            load_route(trial.Required(), "synthetic", str(path), sha256(raw).hexdigest())


def test_a_preservation_needs_independent_support_and_unprotected_controls():
    policy = trial.RoutePlanner(trial.Required(), ("context",), "purpose", "trial", (), ("how",))

    def control(doc, action, *context):
        rows = [["visit", "need", "redo", action, doc], [*context, "how", "question"]]
        return trial.Outcome({"documents": [doc], "clauses": rows}, "requirements", True)

    cases = (("", True),) * 4
    controls = [control("chart", "print", "past"), control("form", "fill", "past"),
                control("identity", "capture"), control("authorization", "sign")]
    losses = [{**controls[0].inputs, "expected": "requirements"}]
    assert trial.learn_preservation(policy, cases, controls, losses) == ("past",)
    assert not trial.learn_preservation(policy, cases, controls, [])
    assert not trial.learn_preservation(policy, cases[:3], controls[:3], losses)
    # One activity across two documents is insufficient.
    similar = [controls[0], control("form", "print", "past"), *controls[2:]]
    assert not trial.learn_preservation(policy, cases, similar, losses)
    # If the context can occur in a workflow question too, never protect it categorically.
    contrary = trial.Outcome(controls[1].inputs, "other", False)
    assert not trial.learn_preservation(policy, (*cases, ("", False)), [*controls, contrary], losses)
