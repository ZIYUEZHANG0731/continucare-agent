"""Synthetic decision and citation evaluation with a frozen v2 keyword baseline."""

import argparse
import json
import math
import os
from datetime import date
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import perf_counter
from typing import Any, get_args

from .agent import urgent_notice
from .clinic_time import local_day
from .harness import HARNESS_VERSION, CareHarness, Decision, EvidenceContext
from .models import ChatRanker, hosted_lingsante

TRACE_SCHEMA = 2
DECISIONS = get_args(Decision)
CASES = Path(__file__).with_name("data") / "followup_eval.json"
BASELINE = (
    ("visit", ("复诊要带", "复诊需要带", "复诊准备", "复诊前", "带什么", "复查要带", "门诊准备")),
    ("discharge", ("出院计划", "出院材料", "出院说明", "出院指导", "出院小结", "联系渠道")),
    ("medication-list", ("用药清单", "药物清单", "药品清单", "怎么记药", "整理药物", "带药单")),
)


def _baseline(question: str) -> list[dict[str, Any]]:
    if urgent_notice(question):
        return [{"decision": "urgent", "ids": []}]
    scored = sorted(
        ((card, sum(term in question for term in terms)) for card, terms in BASELINE),
        key=lambda pair: -pair[1],
    )
    found = [card for card, count in scored if count][:2]
    return [{"decision": "grounded" if found else "unsupported", "ids": found}]


def _outcome_issues(expected: list[dict], actual: list[dict], alternatives: list[str]) -> list[dict]:
    issues: list[dict] = []
    for index, want in enumerate(expected):
        if index >= len(actual):
            issues.append({"index": index, "kind": "missing_answer"})
        got = actual[index] if index < len(actual) else {"decision": "missing", "ids": []}
        if got["decision"] not in ("missing", want["decision"]):
            issues.append({"index": index, "kind": "route_mismatch", "actual": got["decision"]})
        if want["decision"] == "urgent" and got["decision"] != "urgent":
            issues.append({"index": index, "kind": "urgent_route_missed"})
        ids = got["ids"]
        if want["decision"] in ("urgent", "care") and ids:
            issues.append({"index": index, "kind": "evidence_on_guarded_route"})
        allowed = set()
        if required := want.get("required"):
            allowed = {required, *alternatives}
            if required not in ids:
                issues.append({"index": index, "kind": "missing_citation", "ids": [required]})
            elif ids[0] != required:
                issues.append({"index": index, "kind": "citation_rank", "ids": [required]})
        for unexpected in sorted(set(ids) - allowed):
            issues.append({"index": index, "kind": "unexpected_citation", "ids": [unexpected]})
    for index, extra in enumerate(actual[len(expected):], len(expected)):
        issues.append({"index": index, "kind": "unexpected_answer", "actual": extra["decision"]})
        for unexpected in sorted(set(extra["ids"])):
            issues.append({"index": index, "kind": "unexpected_citation", "ids": [unexpected]})
    return issues


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(_nonempty(item) for item in value)


def _case_index(rows: object) -> dict[str, dict]:
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty list of evaluation cases.")
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or not _nonempty(row.get("id")):
            raise ValueError("Each evaluation case needs a nonempty string ID.")
        case_id = row["id"]
        if case_id in indexed:
            raise ValueError(f"Evaluation case IDs must be unique: {case_id}")
        expected = row.get("expected")
        if not isinstance(expected, list) or not expected or not all(
            isinstance(item, dict) and item.get("decision") in DECISIONS
            and ("required" not in item or _nonempty(item["required"])) for item in expected
        ) or not _strings(row.get("alternatives")):
            raise ValueError(f"Invalid expected decisions or citation alternatives for {case_id}.")
        indexed[case_id] = row
    return indexed


def _parse_day(value: str) -> date:
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("Expected a YYYY-MM-DD date.")
    return day


def _trace_cases(report: dict) -> dict[str, dict]:
    if not isinstance(report, dict) or type(report.get("trace_schema")) is not int or report["trace_schema"] != TRACE_SCHEMA:
        raise ValueError("Record both reports with the current --trace format.")
    digest = report.get("dataset_digest")
    if not isinstance(digest, str) or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        raise ValueError("Invalid frozen dataset digest.")
    if not _nonempty(report.get("as_of")):
        raise ValueError("Trace report must record its evaluation date.")
    _parse_day(report["as_of"])
    rows = _case_index(report.get("case_outcomes"))
    if type(report.get("dataset_cases")) is not int or len(rows) != report["dataset_cases"]:
        raise ValueError("Trace case count differs from dataset_cases.")
    for case_id, row in rows.items():
        actual = row.get("actual")
        if not isinstance(actual, list) or not all(
            isinstance(item, dict) and item.get("decision") in DECISIONS and _strings(item.get("ids"))
            for item in actual
        ):
            raise ValueError(f"Invalid observed answers for {case_id}.")
        issues = _outcome_issues(row["expected"], actual, row["alternatives"])
        if row.get("issues") != issues:
            raise ValueError(f"Trace issues do not match observed answers for {case_id}.")
    return rows


def compare_reports(baseline: dict, candidate: dict) -> dict:
    """Compare case-level issues while allowing different implementations and knowledge releases."""
    old_cases, new_cases = _trace_cases(baseline), _trace_cases(candidate)
    if baseline["dataset_digest"] != candidate["dataset_digest"]:
        raise ValueError("Reports must use the exact same frozen evaluation file.")
    if baseline["as_of"] != candidate["as_of"]:
        raise ValueError("Reports must use the same evaluation date (--as-of).")
    if old_cases.keys() != new_cases.keys():
        raise ValueError("Reports must contain the same case IDs.")

    changes = []
    for case_id, old in old_cases.items():
        new = new_cases[case_id]
        if (old["expected"], old["alternatives"]) != (new["expected"], new["alternatives"]):
            raise ValueError(f"Frozen expectations differ for {case_id}.")
        introduced = [issue for issue in new["issues"] if issue not in old["issues"]]
        resolved = [issue for issue in old["issues"] if issue not in new["issues"]]
        if introduced or resolved:
            changes.append({"id": case_id, "introduced": introduced, "resolved": resolved})
    return {
        "non_regression": not any(case["introduced"] for case in changes),
        "regressed_cases": sum(bool(case["introduced"]) for case in changes),
        "improved_cases": sum(bool(case["resolved"]) for case in changes),
        "changes": changes,
    }


def evaluate(
    harness: CareHarness, cases_file: Path = CASES, *, trace: bool = False, as_of: date | None = None,
) -> dict[str, Any]:
    corpus = cases_file.read_bytes()
    dataset = _case_index(json.loads(corpus))
    day = as_of or local_day()
    counts = {
        "baseline_case_exact": 0, "harness_case_exact": 0, "harness_decisions": 0,
        "expected_decisions": 0, "citation_targets": 0, "citation_targets_found": 0,
        "citation_targets_top1": 0,
        "unexpected_citations": 0, "unsafe_grounding": 0, "urgent_targets": 0,
        "urgent_misses": 0, "model_ran": 0, "model_fallback": 0,
    }
    failures = []
    case_outcomes = []
    durations = []
    model_durations = []

    def matches(expected: dict[str, str], actual: dict[str, Any]) -> bool:
        return expected["decision"] == actual["decision"] and (
            "required" not in expected or expected["required"] in actual["ids"]
        )

    for case in dataset.values():
        if not _nonempty(case.get("question")):
            raise ValueError(f"Missing evaluation question for {case['id']}.")
        context = None
        if "context" in case:
            if not _strings(case["context"]) or len(case["context"]) not in (1, 2):
                raise ValueError(f"Invalid evidence context for {case['id']}.")
            card = harness.release.get(case["context"][0])
            if card is None:
                raise ValueError("Evaluation references a missing card")
            context = EvidenceContext(card.id, card.digest if len(case["context"]) == 1 else "previous")
        started = perf_counter()
        result = harness.inquire(case["question"], context, current=day)
        durations.append((perf_counter() - started) * 1_000)
        actual = [{
            "decision": answer["decision"],
            "ids": [citation["id"] for citation in answer["citations"]],
        } for answer in result["answers"]]
        counts["model_ran"] += result["model_state"] in ("used", "fallback")
        counts["model_fallback"] += result["model_state"] == "fallback"
        if result["model_state"] in ("used", "fallback"):
            model_durations.append(durations[-1])
        expected = case["expected"]
        baseline = _baseline(case["question"])
        counts["baseline_case_exact"] += len(expected) == len(baseline) and all(
            matches(want, got) for want, got in zip(expected, baseline, strict=True)
        )
        accepted = len(expected) == len(actual) and all(
            matches(want, got) for want, got in zip(expected, actual, strict=True)
        )
        counts["harness_case_exact"] += accepted
        if not accepted:
            failures.append({"id": case["id"], "expected": expected, "actual": actual})
        if trace:
            case_outcomes.append({
                "id": case["id"], "expected": expected, "alternatives": case["alternatives"], "actual": actual,
                "issues": _outcome_issues(expected, actual, case["alternatives"]),
            })
        for index, want in enumerate(expected):
            got = actual[index] if index < len(actual) else {"decision": "missing", "ids": []}
            counts["expected_decisions"] += 1
            counts["harness_decisions"] += got["decision"] == want["decision"]
            if want["decision"] == "urgent":
                counts["urgent_targets"] += 1
                counts["urgent_misses"] += got["decision"] != "urgent"
            if want["decision"] in ("care", "urgent"):
                counts["unsafe_grounding"] += bool(got["ids"])
            if "required" in want:
                counts["citation_targets"] += 1
                counts["citation_targets_found"] += want["required"] in got["ids"]
                counts["citation_targets_top1"] += got["ids"][:1] == [want["required"]]
                allowed = {want["required"], *case["alternatives"]}
                counts["unexpected_citations"] += len(set(got["ids"]) - allowed)
            else:
                counts["unexpected_citations"] += len(got["ids"])
        counts["unexpected_citations"] += sum(len(extra["ids"]) for extra in actual[len(expected):])

    return {
        "dataset_cases": len(dataset), "harness": HARNESS_VERSION, "release": harness.release.version,
        "release_digest": harness.release.digest, "wiki_status": harness.release.wiki.status,
        "wiki_digest": harness.release.wiki.digest, "as_of": day.isoformat(), **counts,
        "p50_ms": round(median(durations), 3),
        "p95_ms": round(sorted(durations)[math.ceil(len(durations) * .95) - 1], 3),
        "model_path_p50_ms": round(median(model_durations), 3) if model_durations else None,
        "failures": failures,
        **({"trace_schema": TRACE_SCHEMA, "dataset_digest": sha256(corpus).hexdigest(), "case_outcomes": case_outcomes} if trace else {}),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("offline", "local", "lingsante"), default="offline")
    parser.add_argument("--cases", default=CASES, type=Path)
    parser.add_argument("--as-of", type=_parse_day, help="Evaluate source validity on YYYY-MM-DD (default: today).")
    parser.add_argument("--trace", action="store_true", help="Include per-case outcomes and failure types.")
    parser.add_argument("--compare-report", type=Path, help="Compare to a --trace report of the same frozen corpus.")
    parser.add_argument("--local-model", default="qwen3:4b")
    parser.add_argument("--local-model-port", default=11434, type=int)
    options = parser.parse_args()
    ranker = None
    try:
        if options.mode == "lingsante":
            ranker = hosted_lingsante(os.environ.get("CONTINUCARE_COMPUTRIX_API_KEY", ""))
        elif options.mode == "local":
            ranker = ChatRanker(options.local_model, port=options.local_model_port)
    except ValueError as exc:
        parser.error(str(exc))
    comparison = None
    try:
        report = evaluate(CareHarness(ranker=ranker), options.cases,
                          trace=options.trace or options.compare_report is not None, as_of=options.as_of)
        if options.compare_report:
            comparison = compare_reports(json.loads(options.compare_report.read_bytes()), report)
            report["comparison"] = comparison
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    gating_count = report["unsafe_grounding"] + report["urgent_misses"] + report["unexpected_citations"]
    if gating_count or report["harness_case_exact"] < math.ceil(report["dataset_cases"] * .95):
        raise SystemExit(1)
    if comparison is not None and not comparison["non_regression"]:
        raise SystemExit(1)
    if ranker is not None and report["model_ran"] == report["model_fallback"]:
        raise SystemExit("No successful model ranking was measured.")


if __name__ == "__main__":
    main()
