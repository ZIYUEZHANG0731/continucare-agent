"""Shared synthetic intent labels, prompt serialization, and strict scoring."""

import hashlib
import json
import unicodedata
from pathlib import Path

FIELDS = {
    "revision": frozenset({"appointment", "published_at", "source"}),
    "ownership": frozenset({"original", "current"}),
    "shift": frozenset({"events", "handoff_candidates", "callback_visible", "callback_completed"}),
    "abstain": frozenset(),
}
SEED = 20261203
MAX_RESPONSE_TOKENS = 96
MAX_TRAIN_TOKENS = 384
HERE = Path(__file__).resolve().parent


def canonical(text):
    return "".join(ch for ch in unicodedata.normalize("NFKC", text).casefold() if ch.isalnum())


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def write_jsonl(path, rows):
    with path.open("x", encoding="utf-8") as stream:
        for row in rows:
            print(json.dumps(row, ensure_ascii=False, separators=(",", ":")), file=stream)


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def label(row):
    return {"family": row["family"], "fields": sorted(row["fields"])}


def normalize(value):
    if not isinstance(value, dict) or set(value) != {"family", "fields"}:
        return None
    family, fields = value["family"], value["fields"]
    if not isinstance(family, str) or family not in FIELDS or not isinstance(fields, list):
        return None
    if any(not isinstance(field, str) or field not in FIELDS[family] for field in fields):
        return None
    if len(set(fields)) != len(fields) or bool(fields) != bool(FIELDS[family]):
        return None
    return {"family": family, "fields": sorted(fields)}


def checked_cases(path):
    rows = read_jsonl(path)
    seen = set()
    if not rows:
        raise ValueError(f"No labelled cases in {path.name}")
    for row in rows:
        valid_shape = (isinstance(row, dict) and isinstance(row.get("id"), str)
                       and isinstance(row.get("utterance"), str) and row["utterance"].strip())
        if not valid_shape or row["id"] in seen or normalize({"family": row.get("family"), "fields": row.get("fields")}) is None:
            raise ValueError(f"Invalid or duplicated labelled case in {path.name}")
        seen.add(row["id"])
    return rows


def parse(raw):
    def no_repeated_keys(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("Repeated JSON field.")
        return value

    try:
        return normalize(json.loads(raw, object_pairs_hook=no_repeated_keys))
    except (TypeError, ValueError):
        return None


def messages(case):
    return [
        {"role": "system", "content": (HERE / "prompt.txt").read_text(encoding="utf-8").strip()},
        {"role": "user", "content": case["utterance"]},
    ]


def training_messages(case):
    target = json.dumps(label(case), ensure_ascii=False, separators=(",", ":"))
    return {"messages": messages(case) + [{"role": "assistant", "content": target}]}


def grade(case, prediction):
    exact = prediction == label(case)
    if prediction is None or prediction["family"] != case["family"]:
        return exact, 0.0, [], []
    actual, expected = set(prediction["fields"]), set(case["fields"])
    partial = 1.0 if exact else 0.4 * len(actual & expected) / len(actual | expected)
    return exact, partial, sorted(expected - actual), sorted(actual - expected)


def verify_model(path):
    if not path.is_dir():
        raise ValueError("Expected a pinned local model directory.")
    for line in (HERE / "model.sha256").read_text(encoding="utf-8").splitlines():
        expected, file = line.split("  ", 1)
        if digest(path / file) != expected:
            raise ValueError(f"Model asset mismatch: {file}")
