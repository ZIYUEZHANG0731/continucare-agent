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


@pytest.fixture
def local_route_feedback():
    observed = "这份回访眼下有哪些待办能协防补岗？我先看一下。"
    independent = "这例当下可以由同事协防补岗的是哪几项？"
    base = fitter.fit()
    feedback = json.dumps({"observed": observed, "source": "shift_window"}).encode()
    updated = fitter.extend_model(base, feedback, schema_version=learning.ROUTES_SCHEMA_VERSION)
    return base, updated, observed, independent


def test_local_action_transfers_across_work_question_forms(local_route_feedback):
    base, updated, observed, independent = local_route_feedback
    before = learning.WardQuestionRoutes.parse(base)
    after = learning.WardQuestionRoutes.parse(updated)
    assert learning.question_features(observed) != learning.question_features(independent)
    assert learning.local_question_features(observed) == learning.local_question_features(independent)
    for question in (
        independent,
        "这份随访现在有哪几件工作能协防补岗？",
        "这份随访目前有哪些可用来协防补岗的任务？",
    ):
        assert before.predict(question) == []
        assert after.predict(question) == ["candidates"]


@pytest.mark.parametrize("question", [
    "这份随访现在有哪些物料能协防补岗？",
    "这份随访现在能协防补岗的是哪几笔费用？",
    "这份随访目前有哪些可用来协防补岗的设备？",
    "该病例现在有哪些待办不能协防补岗？",
    "该病例之前有哪些待办能协防补岗？",
    "这份回访目前有哪些待办已经协防补岗？",
    "这例当下可以由同事协防补岗以后取消的是哪几项？",
    "这例当下可以由同事协防补岗的是哪几项？接着要落实交班。",
    "这例当下有哪几项工作能核算加班？",
])
def test_local_action_abstains_on_another_object_action_or_time(local_route_feedback, question):
    _, updated, _, _ = local_route_feedback
    assert learning.WardQuestionRoutes.parse(updated).predict(question) == []


def test_local_action_abstains_when_shared_with_contrary_feedback(local_route_feedback):
    _, updated, _, independent = local_route_feedback
    contrary = fitter.feature_example(
        "上个月登记表附了一条说明，提到由值班人员协防补岗的历史情况。",
        "transfers",
        "synthetic/local-action-conflict",
    )
    conflict = fitter.fitted_document([*updated["examples"], contrary], learning.ROUTES_SCHEMA_VERSION)
    assert learning.WardQuestionRoutes.parse(conflict).predict(independent) == []


def test_legacy_schema_and_unbound_local_features_are_rejected(local_route_feedback):
    _, updated, _, _ = local_route_feedback
    with pytest.raises(ValueError, match="invalid ward question local feature"):
        learning.WardQuestionRoutes.parse({**updated, "schema_version": learning.LEGACY_ROUTES_SCHEMA_VERSION})
    invalid = {**updated["examples"][-1], "local_features": ["f" * 16]}
    with pytest.raises(ValueError, match="invalid ward question local feature"):
        learning.WardQuestionRoutes.parse({**updated, "examples": [*updated["examples"][:-1], invalid]})
