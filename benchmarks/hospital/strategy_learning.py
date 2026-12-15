"""Diagnose synthetic review errors, then challenge proposed procedures on unseen paperwork."""

import argparse
import asyncio
import json
import os
from hashlib import sha256
from pathlib import Path

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.handoff_review import Planner
from continucare_v2.lesson_review import StrategyReview, qualifies, strategy_contract
from continucare_v2.review_strategy import prompt_for, propose

from .semantic_learning import Capture, Example, _Pair, _scores, replay
from .strategy_cases import cases

_LIMIT = 2
# At most 18 discovery, two proposals, 18 shared controls, 36 modified reads and
# two reverse-order reads per potential gain. Never retry an unavailable arm.
_MAX_CALLS = 18 + _LIMIT + 18 + _LIMIT * 18 * 3


async def _trial(reader: Planner, strategy: dict, baseline: list[tuple[Example, Capture, str]],
                 cache: dict[tuple[Example, str], _Pair], drift: set[Example]) -> list[_Pair]:
    reviewer = StrategyReview(reader, strategy, ["requirements", "verification"])
    pairs = []
    for case, before, old in baseline:
        suffix = prompt_for(strategy, before.observations)
        if not suffix:
            pairs.append(_Pair(case, before.decision, old, before.decision, old, False))
            continue
        # Two procedures can have different scopes yet ask exactly the same
        # questions on this input. Never draw twice until one happens to win.
        if (case, suffix) in cache:
            pairs.append(cache[case, suffix])
            continue
        after, new = await replay(reviewer, case)
        pair = _Pair(case, before.decision, old, after.decision, new, True)
        if pair.gain:
            second, repeated = await replay(reviewer, case)
            first, control = await replay(reader, case)
            if (first.decision, control) != (before.decision, old):
                drift.add(case)
            stable = (second.decision, repeated) == (after.decision, new)
            pair = pair._replace(confirmation="stable" if stable else "unstable")
        cache[case, suffix] = pair
        pairs.append(pair)
    return pairs


def _grade(strategy: dict, pairs: list[_Pair], drift: set[Example]):
    # Grade after all repeats. An unstable shared baseline invalidates even an
    # earlier apparent win when a later procedure exposed the drift.
    pairs = [p._replace(confirmation="unstable") if p.case in drift else p for p in pairs]
    report, scores = _scores(pairs)
    if not qualifies(report):
        return None, {**scores, **report}
    # Never prune a regression. Only after the entire trial passes, disable
    # unchanged intents and report the exact procedure the operator would load.
    intents = sorted(key for key, group in report["by_intent"].items() if group["gains"])
    released = [p if p.case.intent in intents else p._replace(after=p.before, new=p.old, hinted=False) for p in pairs]
    validation, results = _scores(released)
    return {"strategy": strategy, "intents": intents, "validation": validation}, {**results, **validation}


async def evaluate(reader: Planner, name: str) -> tuple[dict | None, dict]:
    samples = []
    fit = cases(validation=False)
    protected = 0
    for case in fit:
        record, status = await replay(reader, case)
        # Count mistakes already contained by the resolver. Do not reward a
        # procedure for relearning a distinction that already works locally.
        if record.decision != case.expected == status:
            protected += 1
            continue
        samples.append((record.observations, record.decision, case.expected))

    # Freeze all candidates BEFORE the first validation call. Validation failures
    # are not passed back to the proposer or recycled into the discovery set.
    candidates = []
    for _ in range(_LIMIT):
        policy = await asyncio.to_thread(propose, reader, samples, avoid=candidates)
        if not policy:
            break
        candidates.append(policy)
    trials = []
    stats = {"training": len(fit), "mistakes": sum(a != b for _, a, b in samples) + protected,
             "already_resolved": protected, "trials": trials}
    if not candidates:
        return None, stats

    baseline = []
    for case in cases(validation=True):
        record, old = await replay(reader, case)
        baseline.append((case, record, old))
    cache: dict[tuple[Example, str], _Pair] = {}
    drift: set[Example] = set()
    paired = [await _trial(reader, policy, baseline, cache, drift) for policy in candidates]
    selected = None
    for strategy, pairs in zip(candidates, paired, strict=True):
        package, report = _grade(strategy, pairs, drift)
        trials.append({"strategy": strategy, **report, "passed": bool(package)})
        if package and (not selected or report["gains"] > selected["validation"]["gains"]):
            selected = {**package, "contract": strategy_contract(name)}
    return selected, stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help=f"Up to {_MAX_CALLS} synthetic calls.")
    parser.add_argument("--output", type=Path, required=True, help="New local file for a qualifying procedure.")
    args = parser.parse_args()
    try:
        client = CompatibleFocus.configured(os.environ["CONTINUCARE_MODEL_BASE_URL"], os.environ["CONTINUCARE_MODEL_NAME"],
                                            os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
        package, stats = asyncio.run(evaluate(client.for_classification(), client.model))
        if package:
            raw = json.dumps(package, sort_keys=True, indent=2).encode()
            with args.output.open("xb") as f:
                f.write(raw)
            stats["sha256"] = sha256(raw).hexdigest()
        print(json.dumps({**stats, "eligible_for_review": bool(package)}, indent=2))
        return 0 if package else 1
    except (KeyError, ValueError, OSError, RuntimeError):
        parser.error("review unavailable, output already exists, or configuration invalid")


if __name__ == "__main__":
    raise SystemExit(main())
