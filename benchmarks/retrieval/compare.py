"""Compare candidate retrieval on synthetic single-question cases."""

import argparse
import hashlib
import json
import re
import sqlite3
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DATA = ROOT / "continucare_v2" / "data"
CURRENT_PACK = DATA / "followup_education.json"
FIELDS = ("title", "summary", "terms", "keywords")


def normalize(text):
    return unicodedata.normalize("NFKC", text).casefold()


def load_inputs(cases_path, pack_path, expected_sha=None):
    card_bytes = pack_path.read_bytes()
    pack_digest = hashlib.sha256(card_bytes).hexdigest()
    if expected_sha is not None and pack_digest != expected_sha:
        raise ValueError("The education release differs from the requested digest.")
    data = json.loads(card_bytes)
    docs = {}
    for card in data["cards"]:
        parts = []
        for field in FIELDS:
            value = card[field]
            parts.extend(value if isinstance(value, list) else [value])
        docs[card["id"]] = normalize("\n".join(parts))
    case_bytes = cases_path.read_bytes()
    cases = json.loads(case_bytes)
    if not isinstance(cases, list) or not cases:
        raise ValueError("Expected a nonempty JSON list of independent synthetic cases.")
    seen = set()
    for case in cases:
        if (case["id"] in seen or not isinstance(case["question"], str) or not case["question"].strip()
                or "context" in case or len(case["expected"]) != 1 or case.get("alternatives")):
            raise ValueError("Only unique, context-free, single-intent cases with one reference label are supported.")
        seen.add(case["id"])
        target = case["expected"][0]
        if (target["decision"] == "grounded") != ("required" in target) or ("required" in target and target["required"] not in docs):
            raise ValueError("The answer key must specify one known card for each grounded case.")
    return docs, cases, hashlib.sha256(case_bytes).hexdigest(), data["release"], pack_digest


def fts_rankings(docs, questions):
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE VIRTUAL TABLE doc USING fts5(id UNINDEXED, content, tokenize='trigram')")
        db.executemany("INSERT INTO doc VALUES (?,?)", docs.items())
        ranked = []
        for question in questions:
            runs = re.findall(r"[^\W_]+", question)
            grams = sorted({s[i:i+3] for s in runs for i in range(len(s)-2)})
            expression = " OR ".join(f'"{gram}"' for gram in grams)
            matches = db.execute("SELECT id FROM doc WHERE doc MATCH ? ORDER BY rank,id LIMIT 3", (expression,)) if grams else ()
            ranked.append([row[0] for row in matches])
        return ranked
    finally:
        db.close()


def coverage(cases, rankings):
    gold = [case["expected"][0].get("required") for case in cases]
    pairs = list(zip(gold, rankings, strict=True))
    return {"source_targets": sum(target is not None for target in gold),
            "hit_at_1": sum(target in ranks[:1] for target, ranks in pairs if target),
            "hit_at_3": sum(target in ranks[:3] for target, ranks in pairs if target),
            "no_source_targets": gold.count(None),
            "no_source_with_candidate": sum(bool(ranks) for target, ranks in pairs if target is None)}


def equivalence(encoder, questions, docs_ranked, cases, digest):
    fixture = json.loads((HERE / "equivalence.json").read_bytes())
    baseline = fixture["handover_baselines"].get(digest)
    if not baseline:
        raise ValueError("No handover baseline for this dataset digest. Run without --equivalence for ranking only.")
    labels, texts = [], []
    for name, forms in {**fixture["questions"], **fixture["nonanswer"]}.items():
        labels.extend([name] * len(forms))
        texts.extend(normalize(text) for text in forms)
    anchor_vectors = encoder.encode(texts)
    scores = (encoder.encode(questions) @ anchor_vectors.T).tolist()
    eligible = set(baseline["single_unsupported_ids"])
    new_correct, new_wrong, lost_correct = [], [], 0
    for case, doc_ids, row in zip(cases, docs_ranked, scores, strict=True):
        if case["id"] not in eligible:
            continue
        by_topic = {}
        for name, value in zip(labels, row, strict=True):
            by_topic[name] = max(by_topic.get(name, -1.), value)
        best, second = sorted(by_topic, key=lambda name: (-by_topic[name], name))[:2]
        if (best != doc_ids[0] or by_topic[best] < 0.70 or by_topic[best] - by_topic[second] < 0.05):
            continue
        target = case["expected"][0]
        if target.get("required") == best:
            new_correct.append(case["id"])
        else:
            new_wrong.append(case["id"])
            lost_correct += target["decision"] == "unsupported"
    return {"historical_baseline_exact": baseline["baseline_exact"],
            "historical_unexpected_citations": baseline["unexpected_citations"],
            "additional_correct_source_ids": new_correct, "additional_wrong_source_ids": new_wrong,
            "simulated_case_exact": baseline["baseline_exact"] + len(new_correct) - lost_correct}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DATA / "followup_probes_spoken_holdout.json")
    parser.add_argument("--pack", type=Path, default=CURRENT_PACK, help="Reviewed education pack to compare.")
    parser.add_argument("--expect-pack-sha256", help="Require a particular pack for repeat runs.")
    parser.add_argument("--model-dir", type=Path, help="Compare the pinned local Chinese encoder as well.")
    parser.add_argument("--equivalence", action="store_true", help="Replay the rejected citation rule on one documented dataset.")
    args = parser.parse_args()
    if args.equivalence and args.model_dir is None:
        parser.error("--equivalence requires --model-dir")
    try:
        docs, cases, digest, release, pack_digest = load_inputs(args.cases, args.pack, args.expect_pack_sha256)
        questions = [normalize(c["question"]) for c in cases]
        report = {"release": release, "cards_sha256": pack_digest, "cases_sha256": digest, "cases": len(cases),
                  "sqlite_version": sqlite3.sqlite_version,
                  "fts5": coverage(cases, fts_rankings(docs, questions))}
        if args.model_dir is not None:
            from local_bge import QUERY_PREFIX, REVISION, Encoder

            encoder = Encoder(args.model_dir)
            documents = encoder.encode(list(docs.values()))
            query_vectors = encoder.encode([QUERY_PREFIX + q for q in questions])
            rows = (query_vectors @ documents.T).tolist()
            ranks = [[key for key, _ in sorted(zip(docs, row, strict=True), key=lambda x: (-x[1], x[0]))[:3]] for row in rows]
            report["bge"] = {"revision": REVISION, **coverage(cases, ranks)}
            if args.equivalence:
                report["historical_baseline_pack"] = "2026.12.4"
                report["rejected_citation_replay"] = equivalence(encoder, questions, ranks, cases, digest)
    except (OSError, sqlite3.Error, ImportError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"Comparison unavailable: {exc}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
