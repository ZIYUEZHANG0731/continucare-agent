import json
import subprocess
import sys
from pathlib import Path

import pytest

from continucare_v2.doctor_source_learning import reviewed_source_names, source_lookup

ROOT = Path(__file__).resolve().parents[1]
ROUND = ROOT / "benchmarks" / "doctor-evidence-timeline" / "round-two"


def test_source_name_applies_only_to_a_single_explicit_lookup():
    routes = reviewed_source_names()
    assert source_lookup("请从回访登记表里找一下家庭血压的读数。", routes) == "请从院内随访问卷里找一下家庭血压的读数。"
    assert source_lookup("家庭血压，回访登记表上记的是多少？", routes) == "查院内随访问卷里关于家庭血压的数值。"
    assert source_lookup("血浆总蛋白，离院交代单上那行原话呢？", routes) == "查出院病历里关于血浆总蛋白的原文。"
    for text in ("回访登记表上脉搏和血氧饱和度是多少？", "家庭血压，帮我把回访登记表读数发给同事。", "不要查回访登记表里的家庭血压", "请从回访登记表里找一下家庭血压并给我改药。", "回访登记表里其他人的读数呢？",
                 "家庭血压的出处？", "请核对离院交代单和回访登记表里的家庭血压原文。"):
        assert source_lookup(text, routes) == text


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
