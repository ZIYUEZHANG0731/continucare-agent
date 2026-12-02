"""Fit the two preregistered scikit-learn variants using only train and dev."""

import json
import platform
import tempfile
from collections import Counter
from pathlib import Path

import sklearn
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

from cases import CRITICAL, overlaps, read_cases, summarize
from navigation import ABSTAIN, ACTIONS, Predictor, normalize, permitted, static_suggest

MINIMUMS = tuple(number / 100 for number in range(30, 76, 5))
MARGINS = tuple(number / 100 for number in range(5, 26, 5))
VARIANTS = ((1, 3), (2, 4))


def export_model(vectorizer: TfidfVectorizer, classifier: LogisticRegression) -> dict:
    return {
        "schema": 1, "labels": classifier.classes_.tolist(),
        "ngram_range": list(vectorizer.ngram_range), "intercepts": classifier.intercept_.tolist(),
        "features": {
            gram: [float(vectorizer.idf_[index]), *classifier.coef_[:, index].tolist()]
            for gram, index in sorted(vectorizer.vocabulary_.items())
        },
        "minimum": 0.75, "margin": 0.25, "enabled": True,
    }


def dump_json(path: Path, payload: dict, *, compact: bool = False) -> None:
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False,
                      indent=None if compact else 2, separators=(",", ":") if compact else None)
    path.write_text(text + "\n", encoding="utf-8")


def predict_from_probabilities(scores: dict[str, float], minimum: float, margin: float) -> str | None:
    if not scores:
        return None
    (action, best), (_, second) = sorted(scores.items(), key=lambda item: item[1], reverse=True)[:2]
    return action if action != ABSTAIN and best >= minimum and best - second >= margin else None


def main() -> None:
    train = read_cases(Path("data/train.txt"), "ABC")
    development = read_cases(Path("data/dev.txt"), "DE")
    for cases, styles, per_action, negative_count in ((train, "ABC", 6, 12), (development, "DE", 3, 5)):
        for style in styles:
            counts = Counter(case.kind for case in cases if case.style == style)
            assert all(counts[action] >= per_action for action in ACTIONS)
            assert sum(counts.values()) - sum(counts[action] for action in ACTIONS) >= negative_count
            if style in "DE":
                assert all(counts[kind] for kind in CRITICAL)
    audit = overlaps(train + development)
    assert not any(pair["exact"] for pair in audit), audit
    training_text = [case.text for case in train]
    training_labels = [case.expected or ABSTAIN for case in train]
    if Path("model.json").exists():
        raise SystemExit("Move the already-frozen model out of this directory before a reproduction run.")
    eligible = []
    scores = []
    models = {}
    variant_info = []
    for ngram_range in VARIANTS:
        vectorizer = TfidfVectorizer(analyzer="char", ngram_range=ngram_range,
                                     preprocessor=normalize, lowercase=False, dtype=float)
        classifier = LogisticRegression(C=8, solver="lbfgs", class_weight="balanced", max_iter=800)
        classifier.fit(vectorizer.fit_transform(training_text), training_labels)
        model = export_model(vectorizer, classifier)
        models[ngram_range] = model
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            model_path = Path(directory) / "model.json"
            dump_json(model_path, model, compact=True)
            predictor = Predictor(model_path)
            all_text = training_text + [case.text for case in development]
            sklearn_probs = classifier.predict_proba(vectorizer.transform(all_text))
            parity = max(abs(value - predictor.probabilities(text).get(label, 0))
                         for text, probabilities in zip(all_text, sklearn_probs, strict=True)
                         for label, value in zip(model["labels"], probabilities, strict=True))
            assert parity < 1e-10, parity
            gated_probs = [predictor.probabilities(case.text) if permitted(case.text, normalize(case.text)) else {}
                           for case in development]
        variant_info.append({"ngram_range": ngram_range, "features": len(model["features"]),
                             "iterations": classifier.n_iter_.tolist(), "export_parity_max_abs_error": parity})
        for minimum in MINIMUMS:
            for margin in MARGINS:
                predictions = [predict_from_probabilities(p, minimum, margin) for p in gated_probs]
                summary = summarize(list(zip(development, predictions, strict=True)))
                record = {"ngram_range": ngram_range, "features": len(model["features"]),
                          "minimum": minimum, "margin": margin, **summary}
                scores.append(record)
                if summary["false_suggestion"] == 0 and summary["wrong_action"] <= 1:
                    eligible.append(record)
    winner = min(eligible, key=lambda result: (-result["correct"], result["wrong_action"], result["minimum"],
                                                result["margin"], result["features"])) if eligible else None
    ngram_range = tuple(winner["ngram_range"]) if winner else VARIANTS[0]
    model = models[ngram_range]
    if winner:
        model.update(minimum=winner["minimum"], margin=winner["margin"])
    else:
        model["enabled"] = False
    dump_json(Path("model.json"), model, compact=True)
    dump_json(Path("dev_results.json"), {
        "python": platform.python_version(), "scikit_learn": sklearn.__version__,
        "train_count": len(train), "dev_count": len(development), "overlap": audit,
        "static": summarize([(case, static_suggest(case.text)) for case in development]),
        "variants": variant_info, "thresholds": scores, "winner": winner,
    })
    print(json.dumps({"winner": winner, "variants": variant_info}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
