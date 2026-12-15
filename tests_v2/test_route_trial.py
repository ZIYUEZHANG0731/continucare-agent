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
