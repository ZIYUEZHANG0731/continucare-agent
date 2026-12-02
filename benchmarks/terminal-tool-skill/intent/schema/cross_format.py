"""Run paired structured/plain decoding on the same new held-out utterances."""
import argparse
import importlib.util
import json
from pathlib import Path


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("plain", "typed", "plain-artifact", "typed-artifact", "cases", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--server", required=True)
    a = p.parse_args()
    plain = load(a.plain, "intent_plain")
    typed = load(a.typed, "intent_typed")
    if typed.digest(a.cases) != typed.HOLDOUT_SHA:
        raise ValueError("Unexpected held-out set")
    rows = typed.read_cases(a.cases)
    models = {"plain": plain.LocalModel(a.server), "typed": typed.LocalModel(a.server)}
    frozen = {"plain": json.loads(a.plain_artifact.read_text()), "typed": json.loads(a.typed_artifact.read_text())}
    arms = [(mode, name) for name in ("seed", "expert", "reflected") for mode in models]
    results = []
    for order, inputs in (("forward", rows), ("reverse", rows[::-1])):
        for n, row in enumerate(inputs):
            offset = (n + int(order == "reverse")) % len(arms)
            for mode, name in arms[offset:] + arms[:offset]:
                model = models[mode]
                pred = model.predict(row["utterance"], frozen[mode][name])
                results.append({"order": order, "decoding": mode, "arm": name, "id": row["id"],
                                "prediction": pred, "exact": typed.grade(row, pred) == 1,
                                "false_dispatch": row["family"] == "abstain" and pred is not None and pred["family"] != "abstain"})
    typed.write_result(a.output, {"holdout_sha256": typed.digest(a.cases),
                                 "candidate_sha256": {m: typed.digest(path) for m, path in
                                                       (("plain", a.plain_artifact), ("typed", a.typed_artifact))},
                                 "calls": {m: dict(model.counts) for m, model in models.items()},
                                 "outcomes": results})


if __name__ == "__main__":
    main()
