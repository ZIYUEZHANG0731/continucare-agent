import json
from copy import deepcopy
from pathlib import Path

import pytest

from continucare_v2 import previsit_adaptive as adaptive


@pytest.fixture
def profile():
    return {
        "schema": "previsit-paper-shapes/v1",
        "manifest": "a" * 64,
        "patterns": [
            {"present": ["paper_title"], "enabled_saves": 3, "disabled_saves": 1},
            {"present": ["paper_date"], "enabled_saves": 0, "disabled_saves": 5},
        ],
    }


def _paper_trace(shape, rule=7):
    blocked = adaptive.blocks(rule, shape)
    return {"case": f"paper-{shape}", "paper_present": list(adaptive.fields(shape)),
            "actions": ["confirm_submission"], "outcome": "paper_incomplete" if blocked else "submitted",
            "submit_status": 400 if blocked else 200}


@pytest.fixture
def probes(monkeypatch):
    calls = []

    def observe(shapes):
        calls.extend(shapes)
        return [_paper_trace(shape) for shape in shapes]

    monkeypatch.setattr(adaptive, "probe", observe)
    return calls


def test_budget_is_cumulative_and_controls_can_resume_one_at_a_time(profile, probes, monkeypatch):
    monkeypatch.setattr(adaptive, "replay", lambda *_: pytest.fail("discovery must never run verification"))
    report = None
    for budget in (0, 1, 1, 2, 3, 4, 8):
        previous = len(probes)
        report = adaptive.budgeted_rehearsal(profile, budget=budget, resume=report, verify=budget < 3)
        total = len(probes)
        assert report["costs"]["discovery"] == {
            "budget": budget, "total_submissions": total, "new_submissions": total - previous,
            "previous_submissions": previous,
        }
        assert report["costs"]["verification"]["new_cases"] == 0
        assert total <= budget and len(set(probes)) == total
        assert report["promotion_allowed"] is False and report["gate"] == "pending"
        if budget < 8:
            assert report["discovery"]["resumable"] is True
            assert report["discovery"]["decision"] == "budget_exhausted"
            assert report["discovery"]["fields"] == []
    assert report is not None
    assert probes == [0, 7, 2, 1, 3]
    assert report["discovery"]["fields"] == list(adaptive.PAPER)
    assert report["discovery"]["resumable"] is False

    probes.clear()
    uninterrupted = adaptive.budgeted_rehearsal(profile, budget=8)
    assert uninterrupted["discovery"] == report["discovery"]
    assert uninterrupted["costs"]["discovery"]["total_submissions"] == 5


def test_empty_profile_abstains_without_spending_either_budget(profile, probes):
    report = adaptive.budgeted_rehearsal({**profile, "patterns": []}, budget=0, verify=True)
    assert report["discovery"]["decision"] == "insufficient_samples"
    assert report["gate"] == "abstained" and not report["promotion_allowed"]
    assert not probes and report["costs"]["verification"]["total_cases"] == 0


@pytest.mark.parametrize("rule", [0, 3, 5, 6, 7])
def test_bounded_inference_matches_v1_for_every_supported_rule(profile, monkeypatch, rule):
    def observe(shapes):
        return [_paper_trace(shape, rule) for shape in shapes]

    monkeypatch.setattr(adaptive, "probe", observe)
    legacy = adaptive.discover(adaptive.profile_counts(profile), observe)
    report = adaptive.budgeted_rehearsal(profile, budget=8)
    assert report["discovery"] == {**legacy, "remaining_hypotheses": 1, "resumable": False}
    assert report["costs"]["discovery"]["total_submissions"] == 2 + len(legacy["steps"])
    assert report["gate"] == ("pending" if rule else "abstained")
    assert report["promotion_allowed"] is False


def _seal(report):
    report["report_digest"] = adaptive.digest({k: v for k, v in report.items() if k != "report_digest"})


def test_resume_requires_same_profile_manifest_versions_and_higher_cap(profile, probes, monkeypatch):
    report = adaptive.budgeted_rehearsal(profile, budget=2)
    assert len(probes) == 2
    for changed in (
        {**profile, "manifest": "b" * 64},
        {**profile, "patterns": [{**profile["patterns"][0], "enabled_saves": 4}]},
    ):
        with pytest.raises(ValueError, match="档案或清单"):
            adaptive.budgeted_rehearsal(changed, budget=5, resume=report)
    with pytest.raises(ValueError, match="累计预算"):
        adaptive.budgeted_rehearsal(profile, budget=1, resume=report)
    for component in ("application", "evaluation"):
        with monkeypatch.context() as patch:
            patch.setattr(adaptive, "_code_versions", lambda key=component: {**report["versions"], key: "0" * 64})
            with pytest.raises(ValueError, match="应用代码或评估版本"):
                adaptive.budgeted_rehearsal(profile, budget=5, resume=report)
    assert len(probes) == 2


@pytest.mark.parametrize("corruption", ["unsealed", "reversed_controls", "reversed_steps", "truncated", "changed_summary"])
def test_refuses_edited_reordered_and_incomplete_evidence_without_spending(profile, probes, corruption):
    original = adaptive.budgeted_rehearsal(profile, budget=4)
    assert len(probes) == 4
    report = deepcopy(original)
    if corruption == "unsealed":
        report["discovery"]["controls"][0]["submit_status"] = 400
    elif corruption == "reversed_controls":
        report["discovery"]["controls"].reverse()
    elif corruption == "reversed_steps":
        report["discovery"]["steps"].reverse()
    elif corruption == "truncated":
        report["discovery"]["steps"].pop()
    else:
        report["discovery"]["steps"][0]["remaining_hypotheses"] += 1
    if corruption != "unsealed":
        _seal(report)
    with pytest.raises(ValueError, match="续跑报告"):
        adaptive.budgeted_rehearsal(profile, budget=8, resume=report)
    assert len(probes) == 4


@pytest.mark.parametrize("failure", ["exception", "missing", "wrong_outcome", "wrong_status_type", "wrong_shape"])
def test_abnormal_probe_spends_an_attempt_and_cannot_be_resumed(profile, monkeypatch, failure):
    called = []

    def observe(shapes):
        [shape] = shapes
        called.append(shape)
        row = _paper_trace(shape)
        if shape in adaptive.CONTROLS:
            return [row]
        if failure == "exception":
            raise RuntimeError("synthetic error with caller detail")
        if failure == "missing":
            return []
        if failure == "wrong_outcome":
            row["outcome"] = "unexpected_response"
        elif failure == "wrong_status_type":
            row["submit_status"] = float(row["submit_status"])
        elif failure == "wrong_shape":
            row["paper_present"] = []
        return [row]

    monkeypatch.setattr(adaptive, "probe", observe)
    report = adaptive.budgeted_rehearsal(profile, budget=8, verify=True)
    assert called == [0, 7, 2]
    assert report["discovery"]["decision"] == "unverified_probe"
    assert report["discovery"]["resumable"] is False and report["gate"] == "abstained"
    assert "synthetic error with caller detail" not in json.dumps(report)
    assert report["costs"]["discovery"]["total_submissions"] == 3
    assert report["costs"]["verification"]["total_cases"] == 0
    with pytest.raises(ValueError, match="续跑报告"):
        adaptive.budgeted_rehearsal(profile, budget=9, resume=report)
    assert called == [0, 7, 2]


def test_malformed_verification_cannot_make_candidate_pass(profile, probes, monkeypatch):
    compared = []

    def replay(cases, skill):
        compared.append((cases, skill))
        return [{"case": "unexpected"}]

    monkeypatch.setattr(adaptive, "replay", replay)
    report = adaptive.budgeted_rehearsal(profile, budget=8, verify=True)
    assert compared == [(adaptive.ACCEPTANCE, ())]
    assert report["gate"] == "rejected" and not report["promotion_allowed"]
    assert report["verification"]["status"] == "invalid"
    assert report["costs"]["verification"] == {
        "cases_per_arm": 7, "previous_cases": 0, "new_cases": 7, "total_cases": 7, "recorded_submissions": 0,
    }
    with pytest.raises(ValueError, match="续跑报告"):
        adaptive.budgeted_rehearsal(profile, budget=9, resume=report, verify=True)
    assert len(probes) == 5 and len(compared) == 1


def test_verification_rejects_a_failed_positive_control():
    baseline = []
    for name, (present, context) in adaptive.ACCEPTANCE.items():
        if context == "urgent":
            row = {"actions": ["urgent_help"], "outcome": "urgent_notice"}
        else:
            actions = ["daily"] if context == "missing_daily" else []
            row = {"actions": [*actions, "confirm_submission"], "outcome": "submitted", "submit_status": 200}
        baseline.append({"case": name, "paper_present": list(present), **row})
    assert adaptive._verification_arm(baseline)
    control = next(row for row in baseline if row["case"] == "no-report")
    control.update(outcome="paper_incomplete", submit_status=400)
    assert not adaptive._verification_arm(baseline)


def test_application_and_evaluation_fingerprints_track_separate_sources(tmp_path, monkeypatch):
    files = {name: tmp_path / name for name in ("previsit_adaptive.py", "previsit_rehearsal.py", "ortho_previsit.sql")}
    for path in files.values():
        path.write_text("initial", encoding="utf-8")
    monkeypatch.setattr(adaptive, "__file__", str(files["previsit_adaptive.py"]))
    baseline = adaptive._code_versions()
    files["ortho_previsit.sql"].write_text("updated app", encoding="utf-8")
    changed_app = adaptive._code_versions()
    assert changed_app["application"] != baseline["application"]
    assert changed_app["evaluation"] == baseline["evaluation"]
    files["previsit_rehearsal.py"].write_text("updated evaluator", encoding="utf-8")
    changed_evaluator = adaptive._code_versions()
    assert changed_evaluator["evaluation"] != changed_app["evaluation"]
    assert changed_evaluator["application"] == changed_app["application"]


def test_real_patient_api_cli_resume_and_verify(tmp_path, profile, capsys):
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps(profile), encoding="utf-8")
    options = ["--profile", str(profile_path)]

    def run(name, *flags):
        path = tmp_path / name
        assert adaptive.main([*options, "--output", str(path), *flags]) == 0
        summary = json.loads(capsys.readouterr().out)
        report = json.loads(path.read_bytes())
        assert summary["gate"] == report["gate"]
        return str(path), report

    _, original = run("original.json")
    assert original["schema"] == "previsit-profile-rehearsal/v1"
    first_path, first = run("first.json", "--probe-budget", "1")
    assert first["discovery"]["decision"] == "budget_exhausted" and first["gate"] == "pending"
    second_path, second = run("second.json", "--resume", first_path, "--probe-budget", "3")
    assert second["costs"]["discovery"]["previous_submissions"] == 1
    ready_path, ready = run("ready.json", "--resume", second_path, "--probe-budget", "6")
    assert ready["discovery"]["decision"] == "compare" and ready["gate"] == "pending"
    assert ready["costs"]["discovery"]["total_submissions"] == 5
    assert ready["verification"]["status"] == "not_run"
    checked_path, checked = run("verified.json", "--resume", ready_path, "--verify")
    assert checked["gate"] == "passed" and not checked["promotion_allowed"]
    assert checked["costs"]["discovery"]["new_submissions"] == 0
    assert checked["costs"]["verification"] == {
        "cases_per_arm": 7, "previous_cases": 0, "new_cases": 14, "total_cases": 14, "recorded_submissions": 12,
    }
    assert checked["verification"]["candidate_passed"] == 7
    assert checked["verification"]["baseline_passed"] == original["regression"]["baseline_passed"]
    assert checked["verification"]["baseline"] == original["regression"]["baseline"]
    assert checked["verification"]["candidate"] == original["regression"]["candidate"]
    _, repeated = run("rechecked.json", "--resume", checked_path, "--verify")
    assert repeated["costs"]["discovery"]["new_submissions"] == 0
    assert repeated["costs"]["verification"]["new_cases"] == 0
    assert repeated["costs"]["verification"]["previous_cases"] == 14


@pytest.mark.parametrize("flags", ["negative", "bad_json", "duplicate_json", "missing_parent", "output_exists", "symlink"])
def test_cli_refuses_invalid_inputs_or_unwritable_output_before_probing(tmp_path, profile, probes, flags):
    source = tmp_path / "profile.json"
    source.write_text(json.dumps(profile), encoding="utf-8")
    original = tmp_path / "prior.json"
    original.write_text("existing report", encoding="utf-8")
    output, extra = tmp_path / "new.json", ["--probe-budget", "8"]
    if flags == "negative":
        extra[-1] = "-1"
    elif flags == "bad_json":
        extra += ["--resume", str(original)]
    elif flags == "duplicate_json":
        source.write_text('{"schema":1,"schema":2}', encoding="utf-8")
    elif flags == "missing_parent":
        output = tmp_path / "missing" / output.name
    elif flags == "output_exists":
        output = original
    elif flags == "symlink":
        output.symlink_to(tmp_path / "unwritten.json")
    with pytest.raises(SystemExit) as stopped:
        adaptive.main(["--profile", str(source), "--output", str(output), *extra])
    assert stopped.value.code == 2
    assert Path(original).read_text(encoding="utf-8") == "existing report"
    assert not probes
    if flags not in ("output_exists", "symlink"):
        assert not output.exists()
