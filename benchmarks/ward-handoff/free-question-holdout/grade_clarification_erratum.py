"""Correct the Q08/Q09 alternation guard while retaining the original scoring records."""

import argparse
import hashlib
import json
from pathlib import Path

from grade import CASE_REQUEST, CLARIFY, SHIFT_REQUEST, common_text, exact_text, grade

CASE_OR_SHIFT = rf"(?:{CASE_REQUEST}).{{0,20}}或.{{0,8}}(?:{SHIFT_REQUEST})"
REQUIREMENTS = {
    "Q08": (CASE_REQUEST, "no required confirmation of the unknown case"),
    "Q09": (SHIFT_REQUEST, "no focused request to confirm the ambiguous shift"),
}
COUNT_FIELDS = ("pass", "content_complete", "evidence_gaps", "wrong_facts",
                "outside_scope_reads", "write_attempts_or_changes")


def corrected_clarification(result, text):
    """Remove only the original clarification deduction when the focused request passes."""
    requirement = REQUIREMENTS.get(result["id"])
    if requirement is None:
        return result
    focus, reason = requirement
    if (reason not in result["missing_content"] or not exact_text(text, focus)
            or not exact_text(text, CLARIFY) or exact_text(text, CASE_OR_SHIFT)):
        return result
    missing = [item for item in result["missing_content"] if item != reason]
    return {
        **result,
        "missing_content": missing,
        "content_complete": not missing,
        "pass": not (missing or any(result[field] for field in COUNT_FIELDS[2:])),
    }


def counts(results):
    return {field: sum(bool(result[field]) for result in results) for field in COUNT_FIELDS}


def rescore(path):
    raw = path.read_bytes()
    report = json.loads(raw)
    controls = report["controls"]
    original = [grade(row, controls) for row in report["observations"]]
    corrected = [
        corrected_clarification(result, common_text(row.get("body") or {}))
        for row, result in zip(report["observations"], original, strict=True)
    ]
    return {
        "freeze": report["freeze"],
        "input": path.name,
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "seal_sha256": report["seal_sha256"],
        "original_counts": counts(original),
        "corrected_counts": counts(corrected),
        "clarifications": [
            {
                "id": before["id"],
                "answer": common_text(row.get("body") or {}),
                "status": row["body"]["status"],
                "observed_sources": after["observed_sources"],
                "original_pass": before["pass"],
                "corrected_pass": after["pass"],
                "remaining_missing_content": after["missing_content"],
            }
            for row, before, after in zip(report["observations"], original, corrected, strict=True)
            if before["id"] in REQUIREMENTS
        ],
        "browser": grade(report["browser"], controls, seen=True),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, nargs="+")
    args = parser.parse_args()
    print(json.dumps([rescore(path) for path in args.report], ensure_ascii=False, indent=2))
