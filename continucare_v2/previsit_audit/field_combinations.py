"""Check inferred paper-field dependencies across every shape via the synthetic patient API."""

import argparse
import json
import os
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from .. import previsit_adaptive as adaptive
from ..previsit_rehearsal import PAPER, digest

SCHEMA = "previsit-field-audit/v1"
SUBMISSION_KEYS = {"case", "paper_present", "actions", "submit_status", "outcome"}
KNOWN_FAILURES = ("receipt_mismatch", "unexpected_response", "missing_notice", "urgent_notice",
                  "unusable_prompt", "turn_limit")


def _audit_version() -> str:
    return sha256(Path(__file__).read_bytes()).hexdigest()


def _new_observation(shape: int) -> tuple[dict | None, dict]:
    try:
        traces = adaptive.probe([shape])
    except Exception:  # noqa: BLE001 — leave synthetic failures ineligible without retaining raw exception text
        return None, {"kind": "replay_failed"}
    if not isinstance(traces, list) or len(traces) != 1:
        return None, {"kind": "unexpected_trace"}
    row = traces[0]
    if (not isinstance(row, dict) or row.get("case") != f"paper-{shape}"
            or row.get("paper_present") != list(adaptive.fields(shape))):
        return None, {"kind": "unexpected_trace"}

    status = row.get("submit_status")
    if row.keys() == SUBMISSION_KEYS and type(status) is int and adaptive.observation(row, shape) is not None:
        return row, {}

    failure: dict[str, str | int] = {"kind": "unexpected_result"}
    if type(status) is int and 100 <= status <= 599:
        failure["submit_status"] = status
    if row.get("outcome") in KNOWN_FAILURES:
        failure["outcome"] = row["outcome"]
    return None, failure


def _compare_shape(shape: int, rule: int, history: dict[int, dict]) -> dict:
    expected = "paper_incomplete" if adaptive.blocks(rule, shape) else "submitted"
    prior = history.get(shape)
    trace, failure = (prior, {}) if prior is not None else _new_observation(shape)
    actual = trace["outcome"] if trace is not None else None
    row = {"mask": shape, "fields": list(adaptive.fields(shape)), "source": "discovery" if prior is not None else "audit",
           "expected": expected, "actual": actual}
    if failure:
        row.update(result="unexpected", failure=failure)
    else:
        row.update(result="matched" if actual == expected else "counterexample", trace=trace)
    return row


def _field_audit(discovery: dict, history: dict[int, dict]) -> dict:
    complete = discovery["decision"] in ("compare", "no_dependency")
    rows = []
    if complete:
        rule = sum(1 << bit for bit, field in enumerate(PAPER) if field in discovery["fields"])
        rows = [_compare_shape(shape, rule, history) for shape in range(adaptive.MAX_PROBES)]

    counterexamples = [row["mask"] for row in rows if row["result"] == "counterexample"]
    unresolved = [row["mask"] for row in rows if row["result"] == "unexpected"]
    if not complete:
        status, reason = "insufficient_evidence", discovery["decision"]
    elif counterexamples:
        status, reason = "failed", "counterexample"
    elif unresolved:
        status, reason = "inconclusive", "unexpected_result"
    else:
        status, reason = "passed", "all_shapes_match"
    return {"status": status, "reason": reason, "total_shapes": adaptive.MAX_PROBES,
            "observed_shapes": len(rows) - len(unresolved) if complete else len(history),
            "reused_masks": sorted(history), "counterexample_masks": counterexamples,
            "unresolved_masks": unresolved if complete else sorted(set(range(adaptive.MAX_PROBES)) - history.keys()),
            "cases": rows}


def _review_gate(discovery: dict, field_audit: dict, verification: dict) -> tuple[str, str]:
    if field_audit["status"] != "passed":
        return "ineligible", field_audit["reason"]
    if discovery["decision"] == "no_dependency":
        return "ineligible", "no_candidate"
    if verification["status"] == "passed":
        return "review_ready", "field_audit_and_fixed_verification_passed"
    if verification["status"] == "not_run":
        return "pending_fixed_verification", "fixed_verification_not_run"
    return "ineligible", "fixed_verification_rejected"


def audit(profile: dict, report: dict) -> dict:
    """Validate an existing discovery without replay, then check each unobserved shape."""
    counts = adaptive.profile_counts(profile)
    versions, audit_version = adaptive._code_versions(), _audit_version()
    context = {"schema": adaptive.BUDGET_REPORT, "profile_digest": digest(profile),
               "profile_manifest": profile["manifest"], "versions": versions, "local_saves": sum(counts.values())}
    _, history, verification = adaptive._resume_evidence(report, context, counts)
    discovery = report["discovery"]
    historical = {int(row["case"].removeprefix("paper-")): row for row in history}
    field_audit = _field_audit(discovery, historical)
    gate, reason = _review_gate(discovery, field_audit, verification)

    new_rows = [row for row in field_audit["cases"] if row["source"] == "audit"]
    recorded = sum("submit_status" in (row["failure"] if row["result"] == "unexpected" else row["trace"])
                   for row in new_rows)
    original_fixed_cost = report["costs"]["verification"]
    fixed = {key: verification[key] for key in ("status", "acceptance_digest", "baseline_passed", "candidate_passed", "total")
             if key in verification}

    if adaptive._code_versions() != versions or _audit_version() != audit_version:
        raise ValueError("审查期间的应用、评估或字段审查实现已变化。请重新开始。")

    result = {
        "schema": SCHEMA, "profile_digest": context["profile_digest"], "profile_manifest": context["profile_manifest"],
        "versions": {**versions, "field_audit": audit_version},
        "discovery_report_digest": report["report_digest"], "discovery_evidence_digest": digest(discovery),
        "discovery": {"decision": discovery["decision"], "fields": discovery["fields"]},
        "field_audit": field_audit, "fixed_verification": fixed, "gate": gate, "review_reason": reason,
        "eligible_for_manual_review": gate == "review_ready", "promotion_allowed": False,
        "costs": {
            "discovery": {"historical_submissions": len(history), "new_submissions": 0},
            "field_audit": {"reused_observations": len(history), "new_cases": len(new_rows), "recorded_submissions": recorded},
            "fixed_verification": {"cases_per_arm": original_fixed_cost["cases_per_arm"],
                                   "historical_cases": original_fixed_cost["total_cases"],
                                   "historical_recorded_submissions": original_fixed_cost["recorded_submissions"],
                                   "new_cases": 0, "new_submissions": 0},
        },
    }
    return {**result, "report_digest": digest(result)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path, help="原发现使用的匿名字段组合文件。")
    parser.add_argument("--report", required=True, type=Path, help="第 2 版预算发现报告，可包含既有固定对照。")
    parser.add_argument("--output", required=True, type=Path, help="新建文件，保存独立字段审查报告。")
    args = parser.parse_args(argv)
    try:
        if os.path.lexists(args.output):
            raise FileExistsError("输出文件已存在。")
        with NamedTemporaryFile("w", encoding="utf-8", dir=args.output.parent) as stream:
            result = audit(adaptive._read_json(args.profile), adaptive._read_json(args.report))
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.link(stream.name, args.output)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps({"gate": result["gate"], "field_audit": result["field_audit"]["status"],
                      "review_reason": result["review_reason"], "fixed_verification": result["fixed_verification"]["status"],
                      "eligible_for_manual_review": result["eligible_for_manual_review"],
                      "promotion_allowed": result["promotion_allowed"], "costs": result["costs"]}, ensure_ascii=False))
    return int(result["gate"] == "ineligible")


if __name__ == "__main__":
    raise SystemExit(main())
