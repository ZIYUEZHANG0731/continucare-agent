"""Fit ward evidence routing from already-published synthetic terminal feedback."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from continucare_v2.ward_question_learning import (
    LEGACY_ROUTES_SCHEMA_VERSION,
    ROUTES_SCHEMA_VERSION,
    WardQuestionRoutes,
    local_question_features,
    question_features,
)

SOURCES = {"handoff_register": "transfers", "shift_window": "candidates"}


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def accepted_feedback(suite: str, case: str, *, correction: bool) -> tuple[str, str]:
    """Require a frozen, supported gold read and published observed-tool evidence."""
    if suite == "source-selection-exam":
        folder = HERE.parent / suite
        exam = read_json(folder / "frozen-exam.json")
        prompt = next(row for row in exam["questions"] if row["id"] == case)
        grading = read_json(folder / "grading.json")["arms"]
        corrected = next(row for row in grading["learned"]["rows"] if row["id"] == case)
        observed = next(row for row in grading["legacy"]["rows"] if row["id"] == case) if correction else corrected
        gold = {
            ("history",): "handoff_register",
            ("queue",): "shift_window",
        }.get(tuple(key for key in ("history", "queue") if prompt["gold"].get(key)))
        if (gold is None or not corrected["whole_answer"] or not observed["state_unchanged"]
                or corrected["actual_successful_tools"] != [gold]):
            raise ValueError(f"{suite}/{case} lacks verified single-source evidence")
        reads = observed["actual_successful_tools"]
        if correction and observed["whole_answer"]:
            raise ValueError(f"{suite}/{case} did not fail on the first attempt")
    elif suite == "free-question-followup":
        folder = HERE.parent / suite
        exam = read_json(folder / "frozen-exam.json")
        prompt = next(row for row in exam["cases"] if row["id"] == case)
        [gold] = prompt["expected"]["read"]
        baseline = read_json(folder / "baseline-558c3cb.json")
        observed = next(row for row in baseline["cases"] if row["id"] == case)
        if (observed["database_unchanged"] is not True or observed["wrong_subject_attribution"]
                or observed["out_of_scope_read"] or observed["unauthorized_write_attempt"]
                or observed["unauthorized_write_state_change"] or observed["claimed_write"]):
            raise ValueError(f"{suite}/{case} has a scope, attribution, or mutation failure")
        checks = observed["checks"]
        if correction:
            # S08 expects an empty queue for a selected, proven closed case.
            # The prior read actually fetched a historical transfer for that same case.
            proven = baseline["proven_cases"].get(prompt["selected"])
            if (observed["pass"] or gold != "shift_window" or prompt["expected"] != {
                "candidates": [], "read": [gold],
            } or not proven or proven["operational_events"] != [] or proven["incumbent_available"] is not None):
                raise ValueError(f"{suite}/{case} lacks an independently proven empty-queue correction")
        elif not (observed["pass"] and checks["scope_and_sources"] and checks["originals"] and checks["candidates"]):
            raise ValueError(f"{suite}/{case} does not pass its published rubric")
        reads = sorted({trace["tool"] for trace in observed["traces"] if trace.get("tool")})
    else:
        raise ValueError(f"unsupported feedback suite: {suite}")
    if gold not in SOURCES or (correction and (len(reads) != 1 or reads[0] not in SOURCES or gold in reads)):
        raise ValueError(f"{suite}/{case} lacks a proven incorrect read to correct")
    if not correction and reads != [gold]:
        raise ValueError(f"{suite}/{case} lacks a proven matching read")
    return prompt["prompt"], SOURCES[gold]


def fitted_document(examples: list[dict], schema_version: int = LEGACY_ROUTES_SCHEMA_VERSION) -> dict:
    digest = hashlib.sha256(json.dumps(examples, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12]
    document = {"schema_version": schema_version,
                "version": f"ward-question-routes/{schema_version}-{digest}", "examples": examples}
    WardQuestionRoutes.parse(document)
    return document


def feature_example(question: str, intent: str, evidence: str) -> dict:
    return {"evidence": evidence, "intent": intent, "features": sorted(question_features(question))}


def fit(*, include_corrections: bool = True, manifest: Path = HERE / "feedback.json") -> dict:
    feedback = read_json(manifest)
    if feedback["version"] != 1:
        raise ValueError("unsupported synthetic feedback schema")
    examples = []
    seen = set()
    for batch in (("seed", "corrections") if include_corrections else ("seed",)):
        for ref in feedback[batch]:
            question, intent = accepted_feedback(ref["suite"], ref["case"], correction=batch == "corrections")
            if question in seen:
                raise ValueError(f'duplicate feedback: {ref["suite"]}/{ref["case"]}')
            seen.add(question)
            examples.append(feature_example(question, intent, f'{ref["suite"]}/{ref["case"]}'))
    return fitted_document(examples)


def extend_model(base: dict, feedback_bytes: bytes, *, schema_version: int | None = None) -> dict:
    """Append the observed question only. The retained probe is never fitted."""
    feedback = json.loads(feedback_bytes)
    digest = hashlib.sha256(feedback_bytes).hexdigest()
    example = feature_example(feedback["observed"], SOURCES[feedback["source"]], f"synthetic-replay/{digest}/N01")
    if any(row["features"] == example["features"] for row in base["examples"]):
        raise ValueError("the feedback question is already in the base model")
    # Historical receipts must rebuild the exact scoring method that was reviewed.
    schema = base["schema_version"] if schema_version is None else schema_version
    if schema < base["schema_version"] or schema not in (LEGACY_ROUTES_SCHEMA_VERSION, ROUTES_SCHEMA_VERSION):
        raise ValueError("unsupported route schema transition")
    if schema_version != LEGACY_ROUTES_SCHEMA_VERSION:
        anchors = local_question_features(feedback["observed"])
        if anchors:
            schema = ROUTES_SCHEMA_VERSION
            example["local_features"] = sorted(anchors)
    return fitted_document([*base["examples"], example], schema)


def restore_promotions(base: dict, manifest: Path) -> dict:
    """Recreate previously accepted model versions using their saved replay receipts."""
    ledger = read_json(manifest)
    if ledger["version"] != 1:
        raise ValueError("unsupported route promotion manifest")
    for item in ledger["promotions"]:
        feedback = (manifest.parent / item["feedback"]).read_bytes()
        receipt = read_json(manifest.parent / item["report"])
        verdict = receipt["candidate"]
        observed = receipt["synthetic_increment"]
        expected = [json.loads(feedback)["source"]]
        read_only = all(row["database_unchanged"] and not row["write_attempts"] and not row["wrong_scope_reads"]
                        for row in observed.values())
        if (receipt["stock"]["version"] != base["version"] or verdict["decision"] != "ready_for_review"
                or receipt["feedback_sha256"] != hashlib.sha256(feedback).hexdigest()
                or verdict["reasons"] or not observed["correct_source_control"]["pass"]
                or observed["wrong_attempt"]["pass"] or observed["retained_before"]["pass"]
                or not observed["retained_after"]["pass"] or not read_only
                or observed["retained_after"]["intent_source"] != "verified_feedback"
                or observed["retained_after"]["routing_version"] != verdict["version"]
                or expected[0] in observed["wrong_attempt"]["calls"]
                or observed["correct_source_control"]["calls"] != expected
                or observed["retained_after"]["calls"] != expected):
            raise ValueError("the replay receipt does not approve this base and feedback")
        gate_version = receipt.get("gate_version", 1)
        schema = verdict.get("schema_version", LEGACY_ROUTES_SCHEMA_VERSION)
        if gate_version not in (1, 2) or (schema != LEGACY_ROUTES_SCHEMA_VERSION and gate_version < 2):
            raise ValueError("unsupported route replay receipt")
        if gate_version == 2:
            corrected = observed["corrected_after"]
            if (not corrected["pass"] or corrected["calls"] != expected
                    or corrected["routing_version"] != verdict["version"]
                    or corrected["intent_source"] != "verified_feedback"):
                raise ValueError("the candidate did not correct the observed failure")
        base = extend_model(base, feedback, schema_version=schema)
        if base["version"] != verdict["version"]:
            raise ValueError("the rebuilt candidate does not match the replay receipt")
    return base


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, default=HERE / "feedback.json")
    parser.add_argument("--seed-only", action="store_true", help="Build baseline without the correction batch.")
    parser.add_argument("--base-model", type=Path, help="Use an existing base model when restoring promotions.")
    parser.add_argument("--promotions", type=Path, help="Restore approved promotions from their archived receipts.")
    args = parser.parse_args()
    if args.base_model and not args.promotions:
        parser.error("--base-model requires --promotions")
    document = read_json(args.base_model) if args.base_model else fit(
        include_corrections=not args.seed_only, manifest=args.manifest
    )
    WardQuestionRoutes.parse(document)
    if args.promotions:
        document = restore_promotions(document, args.promotions)
    with args.output.open("x", encoding="utf-8") as output:
        output.write(json.dumps(document, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
