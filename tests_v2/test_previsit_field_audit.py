import json
from copy import deepcopy

import pytest

from continucare_v2 import previsit_adaptive as adaptive
from continucare_v2.ortho_previsit import OrthoPrevisit
from continucare_v2.previsit_audit import field_combinations
from continucare_v2.store import WorkflowError

PROFILE = {
    "schema": "previsit-paper-shapes/v1", "manifest": "a" * 64,
    "patterns": [
        {"present": ["paper_title"], "enabled_saves": 3, "disabled_saves": 1},
        {"present": ["paper_date"], "enabled_saves": 0, "disabled_saves": 5},
    ],
}


def test_existing_version_bound_report_can_resume_verify_and_audit(tmp_path, monkeypatch, capsys):
    discovery = adaptive.budgeted_rehearsal(PROFILE, budget=6)
    input_profile, input_report = tmp_path / "profile.json", tmp_path / "discovery.json"
    checked, output = tmp_path / "verified.json", tmp_path / "audit.json"
    input_profile.write_text(json.dumps(PROFILE), encoding="utf-8")
    input_report.write_text(json.dumps(discovery), encoding="utf-8")
    before = input_report.read_bytes()

    assert adaptive.main(["--profile", str(input_profile), "--resume", str(input_report),
                          "--output", str(checked), "--verify"]) == 0
    capsys.readouterr()
    verified = json.loads(checked.read_bytes())
    assert verified["costs"]["discovery"]["new_submissions"] == 0

    requests = []
    replay = adaptive.replay

    def count_replays(cases, skill):
        requests.append((list(cases), skill))
        return replay(cases, skill)

    monkeypatch.setattr(adaptive, "replay", count_replays)
    assert field_combinations.main(["--profile", str(input_profile), "--report", str(checked),
                                    "--output", str(output)]) == 0
    actual = json.loads(output.read_bytes())
    assert json.loads(capsys.readouterr().out)["gate"] == "review_ready"
    assert actual["review_reason"] == "field_audit_and_fixed_verification_passed"
    assert actual["eligible_for_manual_review"] and not actual["promotion_allowed"]
    assert actual["discovery_report_digest"] == verified["report_digest"]
    assert actual["discovery_evidence_digest"] == adaptive.digest(discovery["discovery"])
    assert actual["versions"] == {**verified["versions"], "field_audit": field_combinations._audit_version()}
    assert actual["field_audit"]["status"] == "passed"
    assert actual["field_audit"]["observed_shapes"] == actual["field_audit"]["total_shapes"] == 8
    assert actual["field_audit"]["reused_masks"] == [0, 1, 2, 3, 7]
    assert [row["mask"] for row in actual["field_audit"]["cases"]] == list(range(8))
    assert requests == [([f"paper-{shape}"], ()) for shape in (4, 5, 6)]
    assert actual["costs"] == {
        "discovery": {"historical_submissions": 5, "new_submissions": 0},
        "field_audit": {"reused_observations": 5, "new_cases": 3, "recorded_submissions": 3},
        "fixed_verification": {"cases_per_arm": 7, "historical_cases": 14, "historical_recorded_submissions": 12,
                               "new_cases": 0, "new_submissions": 0},
    }
    assert input_report.read_bytes() == before


def _excerpt_alone(values):
    return [key for key in adaptive.PAPER if values.get(key)] == ["paper_text"]


def test_real_api_can_contradict_inference_after_fixed_verification_passes(monkeypatch, tmp_path):
    validate = OrthoPrevisit._paper_valid

    def allow_excerpt_only(values, *, complete):
        validate(values, complete=complete and not _excerpt_alone(values))

    monkeypatch.setattr(OrthoPrevisit, "_paper_valid", staticmethod(allow_excerpt_only))
    discovered = adaptive.budgeted_rehearsal(PROFILE, budget=6, verify=True)
    assert discovered["gate"] == "passed"
    assert discovered["verification"]["candidate_passed"] == 7
    profile_file, report_file, output = (tmp_path / name for name in ("profile.json", "discovery.json", "audit.json"))
    profile_file.write_text(json.dumps(PROFILE), encoding="utf-8")
    report_file.write_text(json.dumps(discovered), encoding="utf-8")
    assert field_combinations.main(["--profile", str(profile_file), "--report", str(report_file),
                                    "--output", str(output)]) == 1
    result = json.loads(output.read_bytes())
    assert result["fixed_verification"]["status"] == "passed"
    assert result["gate"] == "ineligible" and not result["eligible_for_manual_review"] and not result["promotion_allowed"]
    shape = result["field_audit"]["cases"][4]
    assert result["field_audit"]["status"] == "failed"
    assert result["field_audit"]["counterexample_masks"] == [4]
    assert shape == {
        "mask": 4, "fields": ["paper_text"], "source": "audit", "expected": "paper_incomplete",
        "actual": "submitted", "result": "counterexample",
        "trace": {"case": "paper-4", "paper_present": ["paper_text"], "actions": ["confirm_submission"],
                  "submit_status": 200, "outcome": "submitted"},
    }
    assert result["costs"]["field_audit"]["new_cases"] == 3


@pytest.mark.parametrize("http_status", [400, 503])
def test_actual_unrelated_rejection_is_not_confirmation(monkeypatch, http_status):
    discovered = adaptive.budgeted_rehearsal(PROFILE, budget=6)
    validate = OrthoPrevisit._paper_valid

    def synthetic_failure(values, *, complete):
        if complete and _excerpt_alone(values):
            raise WorkflowError(http_status, "合成未知故障，不能当作原纸面校验。")
        validate(values, complete=complete)

    monkeypatch.setattr(OrthoPrevisit, "_paper_valid", staticmethod(synthetic_failure))
    result = field_combinations.audit(PROFILE, discovered)
    assert not result["eligible_for_manual_review"] and result["gate"] == "ineligible"
    assert result["field_audit"]["status"] == "inconclusive"
    assert result["field_audit"]["counterexample_masks"] == []
    assert result["field_audit"]["unresolved_masks"] == [4]
    assert result["field_audit"]["cases"][4]["failure"] == {
        "kind": "unexpected_result", "submit_status": http_status, "outcome": "unexpected_response",
    }
    assert result["field_audit"]["observed_shapes"] == 7
    assert result["costs"]["field_audit"]["new_cases"] == 3
    assert "合成未知故障" not in json.dumps(result, ensure_ascii=False)


def test_consistent_shapes_wait_for_separate_fixed_verification():
    discovery = adaptive.budgeted_rehearsal(PROFILE, budget=6)
    result = field_combinations.audit(PROFILE, discovery)
    assert result["field_audit"]["status"] == "passed"
    assert result["fixed_verification"] == {"status": "not_run"}
    assert result["gate"] == "pending_fixed_verification"
    assert not result["eligible_for_manual_review"] and not result["promotion_allowed"]


@pytest.mark.parametrize("kind", ["empty", "budget"])
def test_insufficient_evidence_is_ineligible_and_runs_no_extra_probe(monkeypatch, kind):
    profile = {**PROFILE, "patterns": []} if kind == "empty" else PROFILE
    discovery = adaptive.budgeted_rehearsal(profile, budget=1)
    monkeypatch.setattr(adaptive, "probe", lambda *_: pytest.fail("Must not probe with incomplete discovery"))
    result = field_combinations.audit(profile, discovery)
    assert result["gate"] == "ineligible" and result["field_audit"]["status"] == "insufficient_evidence"
    assert not result["eligible_for_manual_review"] and not result["promotion_allowed"]
    assert result["costs"]["discovery"]["new_submissions"] == result["costs"]["field_audit"]["new_cases"] == 0
    assert result["field_audit"]["reason"] == ("insufficient_samples" if kind == "empty" else "budget_exhausted")


def test_zero_rule_can_be_checked_but_has_no_candidate(monkeypatch):
    def allow_all(shapes):
        return [{"case": f"paper-{shape}", "paper_present": list(adaptive.fields(shape)),
                 "actions": ["confirm_submission"], "outcome": "submitted", "submit_status": 200} for shape in shapes]

    monkeypatch.setattr(adaptive, "probe", allow_all)
    discovery = adaptive.budgeted_rehearsal(PROFILE, budget=6)
    result = field_combinations.audit(PROFILE, discovery)
    assert result["discovery"] == {"decision": "no_dependency", "fields": []}
    assert result["field_audit"]["status"] == "passed"
    assert result["gate"] == "ineligible" and result["review_reason"] == "no_candidate"


def test_malformed_observation_and_probe_failure_stay_out_of_evidence(monkeypatch):
    discovery = adaptive.budgeted_rehearsal(PROFILE, budget=6)
    probe = adaptive.probe

    def fails_some_shapes(shapes):
        if shapes == [4]:
            raise RuntimeError("synthetic raw exception")
        if shapes == [5]:
            return [{"case": "another-case", "submit_status": 400, "private_field": "synthetic invalid trace"}]
        return probe(shapes)

    monkeypatch.setattr(adaptive, "probe", fails_some_shapes)
    result = field_combinations.audit(PROFILE, discovery)
    assert result["gate"] == "ineligible"
    assert result["field_audit"]["unresolved_masks"] == [4, 5]
    assert result["field_audit"]["cases"][4]["failure"] == {"kind": "replay_failed"}
    assert result["field_audit"]["cases"][5]["failure"] == {"kind": "unexpected_trace"}
    assert result["field_audit"]["cases"][6]["result"] == "matched"
    assert result["costs"]["field_audit"]["recorded_submissions"] == 1
    assert "synthetic raw exception" not in json.dumps(result) and "synthetic invalid trace" not in json.dumps(result)


def test_changed_versions_profile_and_resealed_trace_fail_before_replay(monkeypatch):
    initial = adaptive.budgeted_rehearsal(PROFILE, budget=6)
    monkeypatch.setattr(adaptive, "probe", lambda *_: pytest.fail("Untrusted reports must not run probes"))
    for key in ("application", "evaluation"):
        with monkeypatch.context() as patch:
            patch.setattr(adaptive, "_code_versions", lambda key=key: {**initial["versions"], key: "0" * 64})
            with pytest.raises(ValueError, match="应用代码或评估版本"):
                field_combinations.audit(PROFILE, initial)
    with pytest.raises(ValueError, match="档案或清单"):
        field_combinations.audit({**PROFILE, "manifest": "b" * 64}, initial)
    changed = deepcopy(initial)
    changed["discovery"]["steps"].reverse()
    changed["report_digest"] = adaptive.digest({key: value for key, value in changed.items() if key != "report_digest"})
    with pytest.raises(ValueError, match="续跑报告"):
        field_combinations.audit(PROFILE, changed)


def test_a_complete_pair_rule_keeps_separate_pending_and_rejected_fixed_gates(monkeypatch, tmp_path):
    validate = OrthoPrevisit._paper_valid

    def require_title_and_date(values, *, complete):
        validate(values, complete=False)
        if complete and bool(values.get("paper_title")) != bool(values.get("paper_date")):
            raise WorkflowError(400, "纸面资料需要标题与日期。")

    monkeypatch.setattr(OrthoPrevisit, "_paper_valid", staticmethod(require_title_and_date))
    discovered = adaptive.budgeted_rehearsal(PROFILE, budget=6)
    pending = field_combinations.audit(PROFILE, discovered)
    assert pending["field_audit"]["status"] == "passed"
    assert (pending["gate"], pending["review_reason"]) == ("pending_fixed_verification", "fixed_verification_not_run")
    assert not pending["eligible_for_manual_review"]

    rejected = adaptive.budgeted_rehearsal(PROFILE, budget=6, resume=discovered, verify=True)
    input_profile, input_report, output = (tmp_path / name for name in ("profile.json", "report.json", "audit.json"))
    input_profile.write_text(json.dumps(PROFILE), encoding="utf-8")
    input_report.write_text(json.dumps(rejected), encoding="utf-8")
    assert field_combinations.main(["--profile", str(input_profile), "--report", str(input_report),
                                    "--output", str(output)]) == 1
    audited = json.loads(output.read_bytes())
    assert audited["field_audit"]["status"] == "passed" and audited["fixed_verification"]["status"] == "rejected"
    assert (audited["gate"], audited["review_reason"]) == ("ineligible", "fixed_verification_rejected")
    assert not audited["eligible_for_manual_review"] and not audited["promotion_allowed"]
