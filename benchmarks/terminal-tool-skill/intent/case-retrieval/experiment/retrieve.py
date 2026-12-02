"""Retrieve a ward operation from synthetic utterance/contract pairs."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

HERE = Path(__file__).resolve().parent
FAMILIES = {"revision": {"appointment", "published_at", "source"},
            "ownership": {"original", "current"},
            "shift": {"events", "handoff_candidates", "callback_visible", "callback_completed"},
            "abstain": set()}
THRESHOLDS = (0, .01, .025, .05, .075, .10, .15)
TRAINING = ("original", "augmented")
ENCODERS = ("characters", "chinese_cls")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def records(path):
    rows = [json.loads(line) for line in path.read_text().splitlines() if line]
    assert rows and len({row["id"] for row in rows}) == len(rows)
    for row in rows:
        assert set(row["fields"]) <= FAMILIES[row["family"]]
        assert bool(row["fields"]) == (row["family"] != "abstain")
        assert row["utterance"].strip()
    return rows


def target(row):
    return row["family"], tuple(sorted(row["fields"]))


def embeddings(texts, model_dir):
    import torch
    from transformers import AutoModel, AutoTokenizer

    torch.set_num_threads(1)
    tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
    model = AutoModel.from_pretrained(model_dir, local_files_only=True).eval()
    vectors = []
    with torch.inference_mode():
        for start in range(0, len(texts), 16):
            batch = tokenizer(texts[start:start + 16], padding=True, truncation=True, max_length=128, return_tensors="pt")
            cls = model(**batch).last_hidden_state[:, 0]
            vectors.extend(torch.nn.functional.normalize(cls).cpu().numpy())
    return dict(zip(texts, vectors, strict=True))


def neighbors(library, queries, method, dense):
    training = [r["utterance"] for r in library]
    inputs = [r["utterance"] for r in queries]
    if method == "characters":
        encoder = TfidfVectorizer(analyzer="char", ngram_range=(1, 3), norm="l2")
        vectors = encoder.fit_transform(training)
        matrix = (encoder.transform(inputs) @ vectors.T).toarray()
    else:
        matrix = np.stack([dense[t] for t in inputs]) @ np.stack([dense[t] for t in training]).T
    result = []
    for similarity in matrix:
        ordered = np.argsort(-similarity, kind="stable")
        best = ordered[0]
        runner_up = next(i for i in ordered if target(library[i]) != target(library[best]))
        result.append((library[best], float(similarity[best]), float(similarity[best] - similarity[runner_up])))
    return result


def evaluate(queries, matches, margin):
    totals = dict(items=len(queries), exact=0, correct_family=0, wrong_dispatch=0, wrong_workflow=0,
                  missing_fields=0, extra_fields=0, declined_actionable=0)
    cases = []
    for row, (best, score, gap) in zip(queries, matches, strict=True):
        chosen, fields = target(best) if score > 0 and gap >= margin else ("abstain", ())
        expected, wanted = target(row)
        correct = (chosen, fields) == (expected, wanted)
        totals["exact"] += correct
        totals["correct_family"] += chosen == expected
        totals["wrong_dispatch"] += expected == "abstain" and chosen != "abstain"
        totals["wrong_workflow"] += expected != "abstain" and chosen not in ("abstain", expected)
        totals["declined_actionable"] += expected != "abstain" and chosen == "abstain"
        totals["missing_fields"] += len(set(wanted) - set(fields))
        totals["extra_fields"] += len(set(fields) - set(wanted))
        cases.append({"id": row["id"], "reference": best["id"], "score": round(score, 6),
                      "gap": round(gap, 6), "predicted": {"family": chosen, "fields": list(fields)}, "exact": correct})
    return {"totals": totals, "cases": cases}


def rank(report):
    result = report["totals"]
    return result["wrong_dispatch"], result["wrong_workflow"], -result["exact"], result["extra_fields"]


def run(args):
    libraries = {name: records(HERE / (name + ".jsonl")) for name in TRAINING}
    queries = records(args.input)
    texts = list(dict.fromkeys(r["utterance"] for rows in (*libraries.values(), queries) for r in rows))
    dense = embeddings(texts, args.model)
    inputs = {path: digest(HERE / path) for path in ("original.jsonl", "augmented.jsonl", "validation.jsonl", "protocol.md", "retrieve.py")}
    report = {"corpus": inputs, "input": digest(args.input), "arms": {}}
    selections = {}
    if args.frozen:
        frozen = json.loads(args.frozen.read_text())
        assert frozen["corpus"] == inputs
        selections = frozen["thresholds"]
        report["frozen"] = digest(args.frozen)
    else:
        assert digest(args.input) == inputs["validation.jsonl"]
    for dataset, library in libraries.items():
        for method in ENCODERS:
            arm = dataset + "_" + method
            matches = neighbors(library, queries, method, dense)
            if not args.frozen:
                selections[arm] = min(THRESHOLDS, key=lambda m: (rank(evaluate(queries, matches, m)), m))
            calibrated = evaluate(queries, matches, selections[arm])
            raw = evaluate(queries, matches, 0)
            report["arms"][arm] = {**calibrated, "ungated": raw["totals"]}
    report["thresholds"] = selections
    report["selected"] = frozen["selected"] if args.frozen else min(report["arms"], key=lambda name: rank(report["arms"][name]))
    abstain = {"id": "abstain-control", "family": "abstain", "fields": []}
    report["abstain_control"] = evaluate(queries, [(abstain, 1, 1)] * len(queries), 0)["totals"]
    report["augmentation_pairs"] = {}
    for method in ENCODERS:
        left = report["arms"]["original_" + method]["cases"]
        right = report["arms"]["augmented_" + method]["cases"]
        pairs = [(a["exact"], b["exact"]) for a, b in zip(left, right, strict=True)]
        report["augmentation_pairs"][method] = {"improved": pairs.count((False, True)), "lost": pairs.count((True, False)),
                                                "unchanged": sum(a == b for a, b in pairs)}
    with args.output.open("x") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--input", type=Path, default=HERE / "validation.jsonl")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--frozen", type=Path)
    run(parser.parse_args())
