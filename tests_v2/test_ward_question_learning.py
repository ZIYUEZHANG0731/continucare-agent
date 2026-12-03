import importlib.util
import json
import sys
from pathlib import Path

import pytest

from continucare_v2 import ward_question_learning as learning

ROOT = Path(__file__).resolve().parents[1]
BENCHMARK = ROOT / "benchmarks/ward-handoff/route-learning"
spec = importlib.util.spec_from_file_location("fit_ward_question_routes", BENCHMARK / "fit.py")
assert spec is not None and spec.loader is not None
fitter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fitter)


def test_published_feedback_rebuilds_the_shipped_model_and_uses_evidence_features():
    before = learning.WardQuestionRoutes.parse(fitter.fit(include_corrections=False))
    document = fitter.fit()
    assert learning.WardQuestionRoutes.parse(document).version != before.version

    [new_queue_phrase, *_] = fitter.read_json(BENCHMARK / "ablation-cases.json")["cases"]
    question = new_queue_phrase["question"]
    assert before.predict(question) == []
    assert learning.predict_evidence_intents(question) == []
    assert not any(
        learning.question_features(question) == frozenset(example["features"])
        for example in document["examples"]
    )


    corrected, intent = fitter.accepted_feedback("free-question-followup", "S08", correction=True)
    assert intent == "candidates" and learning.predict_evidence_intents(corrected) == ["candidates"]


def test_installed_asset_rebuilds_from_public_labels_and_approved_replay():
    base = fitter.fit()
    document = fitter.restore_promotions(base, BENCHMARK / "promotions.json")
    asset = ROOT / "continucare_v2/data/ward_question_routes.json"
    assert json.loads(asset.read_text(encoding="utf-8")) == document
    assert learning.ward_question_routes_version() == document["version"] != base["version"]
    novel = fitter.read_json(BENCHMARK / "novel-correction.json")
    assert learning.WardQuestionRoutes.parse(base).predict(novel["independent"]) == []
    assert learning.predict_evidence_intents(novel["independent"]) == ["candidates"]
    assert learning.question_features(novel["independent"]) != learning.question_features(novel["observed"])
    assert not any(
        learning.question_features(novel["independent"]) == frozenset(row["features"])
        for row in document["examples"]
    )


@pytest.mark.parametrize("case", fitter.read_json(BENCHMARK / "route-abstention.json")["cases"])
def test_case_reference_and_question_framing_do_not_identify_an_evidence_source(case):
    assert learning.predict_evidence_intents(case["question"]) == []


def test_fitting_refuses_to_overwrite_existing_output(tmp_path, monkeypatch):
    output = tmp_path / "model.json"
    output.write_bytes(b"existing model")
    monkeypatch.setattr(sys, "argv", ["fit.py", "--output", str(output)])
    with pytest.raises(FileExistsError):
        fitter.main()
    assert output.read_bytes() == b"existing model"


def test_weak_feedback_is_rejected():
    with pytest.raises(ValueError, match="verified single-source evidence"):
        fitter.accepted_feedback("source-selection-exam", "S05", correction=True)
    with pytest.raises(ValueError):
        fitter.accepted_feedback("free-question-followup", "S10", correction=True)


def test_route_model_abstains_on_conflicting_examples_and_invalid_assets(monkeypatch):
    phrase = "这份回访还有积压，空岗补位排得进吗？"
    document = fitter.fitted_document([
        fitter.feature_example(phrase, "transfers", "synthetic/test-history-conflict"),
        fitter.feature_example(phrase, "candidates", "synthetic/test-window-conflict"),
    ])
    model = learning.WardQuestionRoutes.parse(document)
    assert model.predict(phrase) == []
    assert model.predict("请告诉我今天是星期几。") == []
    assert model.predict("？" * 401) == []

    corrupt = {**document, "version": "ward-question-routes/1-invalid"}
    with pytest.raises(ValueError, match="version does not match contents"):
        learning.WardQuestionRoutes.parse(corrupt)
    monkeypatch.setattr(learning, "_load_default_model", lambda: None)
    assert learning.predict_evidence_intents(phrase) == []
    assert learning.ward_question_routes_version() is None
