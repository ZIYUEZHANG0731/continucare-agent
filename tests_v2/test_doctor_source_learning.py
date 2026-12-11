import json
import subprocess
import sys
from pathlib import Path

import pytest

from continucare_v2.doctor_source_learning import (
    RULES_FILE,
    Readback,
    parse_rules,
    reviewed_source_names,
    source_lookup,
)

ROOT = Path(__file__).resolve().parents[1]
ROUND = ROOT / "benchmarks" / "doctor-evidence-timeline" / "round-two"
SHAPES = ROUND.parent / "round-three"


def test_source_name_applies_only_to_a_single_explicit_lookup():
    routes = reviewed_source_names()
    assert source_lookup("请从回访登记表里找一下家庭血压的读数。", routes, {}) == Readback("家庭血压", "followup", True)
    assert source_lookup("家庭血压，回访登记表上记的是多少？", routes, {}) == Readback("家庭血压", "followup", True)
    assert source_lookup("血浆总蛋白，离院交代单上那行原话呢？", routes, {}) == Readback("血浆总蛋白", "record", False)
    for text in ("回访登记表上脉搏和血氧饱和度是多少？", "家庭血压，帮我把回访登记表读数发给同事。", "不要查回访登记表里的家庭血压", "请从回访登记表里找一下家庭血压并给我改药。", "回访登记表里其他人的读数呢？",
                 "家庭血压的出处？", "请核对离院交代单和回访登记表里的家庭血压原文。"):
        assert source_lookup(text, routes, {}) is None


@pytest.mark.parametrize("failure", ["conflict", "regression", "existing-route"])
def test_failed_training_or_transfer_never_overwrites_installed_names(tmp_path, failure):
    suite = json.loads((ROUND / "source-corrections.json").read_text())
    if failure == "conflict":
        example = suite["corrections"][0]
        example[1] = example[1].replace("出院病历", "院内随访问卷")
    elif failure == "existing-route":
        for pair in suite["corrections"][:2]:
            pair[0] = pair[0].replace("离院交代单", "随访记录")
    else:
        # An unrelated, unlearned document is required to retrieve a chart. The gate must fail.
        suite["controls"].append(["请查离院说明册里的家庭血压原文", "家庭血压", "record"])
    manifest, release, report = (tmp_path / name for name in ("suite.json", "names.json", "report.json"))
    original = '{"names": {"离科记录单": "record"}, "version": 1}\n'
    release.write_text(original)
    manifest.write_text(json.dumps(suite, ensure_ascii=False))
    outcome = subprocess.run([sys.executable, "-B", str(ROUND / "learn_sources.py"), "--suite", str(manifest),
                              "--report", str(report), "--output", str(release)], check=False, capture_output=True, text=True)
    assert outcome.returncode and release.read_text() == original
    if failure == "conflict":
        assert "Conflicting source corrections" in outcome.stderr
    elif failure == "existing-route":
        assert "Preserve an existing hospital route" in outcome.stderr
    assert json.loads(report.read_text())["accepted"] is False


def test_report_cannot_overwrite_a_source_asset(tmp_path):
    path = tmp_path / "reviewed.json"
    original = '{"names": {}, "version": 1}'
    path.write_text(original)
    outcome = subprocess.run([sys.executable, "-B", str(ROUND / "learn_sources.py"), "--report", str(path)],
                             check=False, capture_output=True, text=True)
    assert outcome.returncode and "different kind of file" in outcome.stderr
    assert path.read_text() == original


@pytest.mark.parametrize("bad", [
    ["unknown", "clinician", "record"], ["phone", "form", "write"], ["phone", "form"],
])
def test_reject_unreviewable_rule_or_duplicate(bad):
    with pytest.raises(ValueError):
        parse_rules({"version": 1, "rules": [bad]})
    with pytest.raises(ValueError):
        parse_rules({"version": 1, "rules": [["phone", "form", "record"], ["phone", "form", "followup"]]})


def fit_shapes(tmp_path, feedback):
    suite = tmp_path / "feedback.json"
    output = tmp_path / "candidate.json"
    suite.write_text(json.dumps(feedback, ensure_ascii=False))
    result = subprocess.run([sys.executable, "-B", str(SHAPES / "learn.py"),
                             "--suite", str(suite), "--output", str(output)], check=False, capture_output=True, text=True)
    return result, output


def test_replay_through_doctor_endpoint_reproduces_only_reviewed_cue_pairs(tmp_path):
    result, output = fit_shapes(tmp_path, json.loads((SHAPES / "feedback.json").read_text()))
    assert result.returncode == 0, result.stderr
    assert output.read_bytes() == RULES_FILE.read_bytes()
    report = json.loads(result.stdout)
    assert [entry["rule"] for entry in report["review"]] == json.loads(output.read_text())["rules"]
    for entry in report["review"]:
        assert len(entry["corrections"]) == 2
        assert len(entry["transfer"]) == 1
        for evidence in entry["corrections"] + entry["transfer"]:
            assert len(evidence["references"]) == 1
            assert evidence["references"][0].startswith("v1:")
    assert "请查" not in result.stdout
    groups = report["groups"]
    assert groups["transfer"]["before"] == 0
    assert groups["transfer"]["after"] == groups["transfer"]["total"] > 0
    assert groups["controls"]["after"] == groups["controls"]["total"]


def test_new_pair_learned_only_in_candidate_without_code_changes(tmp_path):
    suite = json.loads((SHAPES / "feedback.json").read_text())
    suite["corrections"].extend([
        ["请查回访小结里的呼气峰流速数值。", "呼气峰流速", "followup"],
        ["血清肌酐，回电那份摘要里写了多少？", "血清肌酐", "followup"],
    ])
    suite["transfer"].append(["找一下回拨总结里的血氧饱和度读数。", "血氧饱和度", "followup"])
    result, output = fit_shapes(tmp_path, suite)
    assert result.returncode == 0, result.stderr
    learned = ["callback", "summary", "followup"]
    assert learned in json.loads(output.read_text())["rules"]
    assert learned not in json.loads(RULES_FILE.read_text())["rules"]


@pytest.mark.parametrize("failure", ["conflict", "no-transfer", "same-topic", "unverified", "wrong-read", "regression"])
def test_candidate_rejected_before_output(tmp_path, failure):
    suite = json.loads((SHAPES / "feedback.json").read_text())
    if failure == "conflict":
        suite["corrections"][0][2] = "followup"
    elif failure == "no-transfer":
        suite["transfer"].pop()
    elif failure == "same-topic":
        suite["transfer"][0] = ["查离院医师记录里的指脉氧。", "指脉氧", "record"]
        suite["readings"]["指脉氧"] = suite["readings"]["血氧饱和度"]
    elif failure == "unverified":
        suite["corrections"][0][1] = "家庭血压"
    elif failure == "wrong-read":
        suite["corrections"].append(["请查出院小结里的血氧饱和度。", "血氧饱和度", "record"])
    else:
        suite["controls"].append(["请查医生出院当天写的家庭血压。", "家庭血压", None])
    result, output = fit_shapes(tmp_path, suite)
    assert result.returncode != 0 and not output.exists()
    if failure == "wrong-read":
        assert "Cannot replace an existing hospital read" in result.stderr
    elif failure == "regression":
        assert json.loads(result.stdout)["accepted"] is False
    else:
        assert "Candidate refused" in result.stderr
