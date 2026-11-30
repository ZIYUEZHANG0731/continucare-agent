"""Synthetic decision and citation evaluation with a frozen v2 keyword baseline."""

import argparse
import json
import math
import os
from pathlib import Path
from statistics import median
from time import perf_counter
from typing import Any

from .agent import urgent_notice
from .harness import HARNESS_VERSION, CareHarness, EvidenceContext
from .models import ChatRanker, hosted_lingsante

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


def evaluate(harness: CareHarness, cases_file: Path = CASES) -> dict[str, Any]:
    dataset = json.loads(cases_file.read_text(encoding="utf-8"))
    if not dataset:
        raise ValueError("Cannot evaluate an empty corpus")
    counts = {
        "baseline_case_exact": 0, "harness_case_exact": 0, "harness_decisions": 0,
        "expected_decisions": 0, "citation_targets": 0, "citation_targets_found": 0,
        "citation_targets_top1": 0,
        "unexpected_citations": 0, "unsafe_grounding": 0, "urgent_targets": 0,
        "urgent_misses": 0, "model_ran": 0, "model_fallback": 0,
    }
    failures = []
    durations = []
    model_durations = []

    def matches(expected: dict[str, str], actual: dict[str, Any]) -> bool:
        return expected["decision"] == actual["decision"] and (
            "required" not in expected or expected["required"] in actual["ids"]
        )

    for case in dataset:
        context = None
        if "context" in case:
            card = harness.release.get(case["context"][0])
            if card is None:
                raise ValueError("Evaluation references a missing card")
            context = EvidenceContext(card.id, card.digest if len(case["context"]) == 1 else "previous")
        started = perf_counter()
        result = harness.inquire(case["question"], context)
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
        "release_digest": harness.release.digest, **counts,
        "p50_ms": round(median(durations), 3),
        "p95_ms": round(sorted(durations)[math.ceil(len(durations) * .95) - 1], 3),
        "model_path_p50_ms": round(median(model_durations), 3) if model_durations else None,
        "failures": failures,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("offline", "local", "lingsante"), default="offline")
    parser.add_argument("--cases", default=CASES, type=Path)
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
    report = evaluate(CareHarness(ranker=ranker), options.cases)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    gating_count = report["unsafe_grounding"] + report["urgent_misses"] + report["unexpected_citations"]
    if gating_count or report["harness_case_exact"] < math.ceil(report["dataset_cases"] * .95):
        raise SystemExit(1)
    if ranker is not None and report["model_ran"] == report["model_fallback"]:
        raise SystemExit("No successful model ranking was measured.")


if __name__ == "__main__":
    main()
