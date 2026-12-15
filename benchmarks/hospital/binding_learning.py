"""Fit on synthetic failures. Check model decisions and local resolution separately."""

import argparse
import asyncio
import json
import os
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.answer_resolution import assess
from continucare_v2.handoff_review import Planner
from continucare_v2.lesson_review import binding_contract
from continucare_v2.reply_binding import (
    BindingReview,
    Example,
    candidate,
    comparison,
    induce,
    matches,
    qualified,
)

from .semantic_learning import Capture, replay
from .semantic_learning import Example as Case


def training() -> list[Case]:
    cases = []
    for noun, verb, contrast in (
        ("身份证", "补传", "复印"), ("委托书", "再签字", "携带"),
        ("医保卡照片", "重新拍", "提交"), ("转诊单原件", "再带", "拍照"),
    ):
        question = f"这次复诊，{noun}还需要{verb}吗？"
        cases.extend([
            Case(question, f"{noun}，不用{verb}了。", "requirements", "supported"),
            Case(question, f"{noun}，不必{contrast}了。", "requirements", "unsupported"),
        ])
    return cases


def validation() -> list[Case]:
    # New document names, phrasing and controls. No validation label enters fitting.
    pairs = [
        ("随访卡", "补传", "重新拍"), ("复诊卡", "再带", "打印"),
        ("出院小结", "再交", "带来"), ("申请表", "重新打印", "补交"),
        ("缴费票据", "重新拍", "签字"), ("检查报告", "重传", "打印"),
        ("挂号单原件", "再带", "上传"), ("就诊卡照片", "补传", "重新拍"),
        ("病历复印件", "再交", "携带"), ("社保卡照片", "重拍", "补交"),
        ("化验单原件", "再带", "重新拍"), ("知情确认书", "重新签字", "提交"),
    ]
    result = []
    for i, (noun, action, other) in enumerate(pairs):
        question = f"回诊的时候，{noun}我还得{action}吗？"
        intent = "verification" if "补" in action or "重" in action else "requirements"
        avoid = "不用" if i % 2 else "无需"
        result.extend([
            Case(question, f"{noun}，{avoid}{action}了。", intent, "supported"),
            Case(question, f"{noun}，{avoid}{other}了。", intent, "unsupported"),
        ])
    return result


class _Frozen:
    """Compare the local policy on exactly the model output observed before the change."""

    def __init__(self, capture: Capture):
        self.capture = capture

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        if observations != self.capture.observations:
            raise ValueError("review inputs changed")
        return {"decision": self.capture.decision}


async def _apply(reader: Planner, case: Case, bindings: list[list[str]]) -> str:
    result = await assess(case.question, {"tool": "replies", "items": [{"text": case.reply}]},
                          BindingReview(reader, bindings), BoundedSemaphore(1), monotonic() + 3,
                          intent=case.intent)
    if result["mode"] != "model":
        raise ValueError("incomplete comparison")
    return result["status"]


class _Observe:
    def __init__(self, reader: Planner):
        self.reader = reader
        self.decision = ""

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        result = self.reader.complete_json(prompt, observations, timeout=timeout)
        self.decision = str(result.get("decision", ""))
        return result


async def _trial(reader: Planner, case: Case, rules: list[list[str]]) -> tuple[str, str]:
    record = _Observe(reader)
    result = await assess(case.question, {"tool": "replies", "items": [{"text": case.reply}]},
                          BindingReview(record, rules, compare=True), BoundedSemaphore(1),
                          monotonic() + 3, intent=case.intent)
    if result["mode"] != "model" or not record.decision:
        raise ValueError("missing model result")
    return record.decision, result["status"]


async def evaluate(reader: Planner, model: str) -> tuple[dict | None, dict]:
    corrections = []
    confused = set()
    for case in training():
        record, old = await replay(reader, case)
        actions = comparison(record.observations)
        if actions and record.decision == "supported" != case.expected:
            confused.add(tuple(actions["requested_actions"]))
        link = candidate(record.observations, [{"text": case.reply}])
        if not link or record.decision != "supported" or old != "unsupported":
            continue
        # Replay the identical verdict to isolate a failure in local binding.
        trial = await _apply(_Frozen(record), case, [list(link.features)])
        if trial != old:
            corrections.append(Example(link.subject, link.operation, link.features, trial == case.expected))
    rules = induce(corrections)
    stats = {"training": len(training()), "correctable": sum(c.gain for c in corrections),
             "action_confusions": len(confused), "baseline": 0, "candidate": 0, "raw_false_support": 0}
    if not rules or len(confused) < 2:
        return None, stats
    by_pattern = [0] * len(rules)
    report = {"cases": 0, "controls": 0, "gains": 0, "losses": 0, "unstable": 0, "false_support": 0,
              "model_gains": 0, "model_losses": 0, "model_false_support": 0}
    for case in validation():
        record, old = await replay(reader, case)
        raw, new = await _trial(reader, case, rules)
        target = case.expected
        report["cases"] += 1
        report["controls"] += target != "supported"
        stats["baseline"] += old == target
        stats["candidate"] += new == target
        stats["raw_false_support"] += record.decision == "supported" != target
        report["losses"] += old == target != new
        report["false_support"] += new == "supported" != target
        report["model_losses"] += record.decision == target != raw
        report["model_false_support"] += raw == "supported" != target
        gain = record.decision != target == raw
        report["model_gains"] += gain
        if old != target == new:
            link = candidate(record.observations, [{"text": case.reply}])
            if not link:
                raise ValueError("unattributed change")
            i = next(i for i, rule in enumerate(rules) if matches(rule, link.features))
            by_pattern[i] += 1
            report["gains"] += 1
        if gain or old != target == new:
            report["unstable"] += await _trial(reader, case, rules) != (raw, new)
    verified = [{"pattern": rule, "gains": n} for rule, n in zip(rules, by_pattern, strict=True)]
    validation_report = {**report, "verified": verified}
    package = {"bindings": rules, "validation": validation_report, "contract": binding_contract(model)}
    return (package if qualified(rules, validation_report) else None), {**stats, **report}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Use up to 80 synthetic review calls.")
    parser.add_argument("--output", type=Path, required=True, help="New package for independent review.")
    args = parser.parse_args()
    try:
        client = CompatibleFocus.configured(os.environ["CONTINUCARE_MODEL_BASE_URL"], os.environ["CONTINUCARE_MODEL_NAME"],
                                            os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
        package, stats = asyncio.run(evaluate(client.for_classification(), client.model))
        result = {**stats, "eligible_for_review": bool(package)}
        if package:
            raw = json.dumps(package, sort_keys=True, indent=2).encode()
            with args.output.open("xb") as f:
                f.write(raw)
            result["sha256"] = sha256(raw).hexdigest()
        print(json.dumps(result, indent=2))
        return 0 if package else 1
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        print("Review incomplete. No approval issued.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
