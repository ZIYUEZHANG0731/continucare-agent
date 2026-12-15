"""Learn bounded examples from labeled synthetic failures; replay on different documents."""

import argparse
import asyncio
import json
import os
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic
from typing import NamedTuple

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.answer_resolution import RELATION, VERDICTS, assess
from continucare_v2.handoff_review import Planner
from continucare_v2.lesson_review import (
    WITH_EXAMPLES,
    LessonReview,
    contract,
    qualifies,
)
from continucare_v2.semantic_lessons import examples, learn


class Example(NamedTuple):
    question: str
    reply: str
    intent: str
    expected: str


# Within each row hold the request fixed. Change only the signed evidence.
# Columns: definite answer, off topic, answer not yet known or incomplete.
_FIT = (
    ("requirements", "上次传过的{}，复诊还需要我带吗？",
     "这次不用带{}。", "您上传的{}我们已经收到了。", "{}需不需要带还在核实。"),
    ("requirements", "{}我要自己填还得交吗？",
     "请填写{}并提交。", "护士已收到有关{}的留言。", "请您填写{}。"),
    ("requirements", "{}要带去还是上传？",
     "{}不用上传，带上就行。", "{}已经登记。", "{}的提交方式待定。"),
    ("requirements", "这次{}是我负责填吗？",
     "{}不用您填。", "请带来{}。", "尚未确认谁负责填{}。"),
    ("verification", "我提交的{}你们审核通过了没？",
     "{}审核已通过。", "{}上传成功。", "{}还在审核。"),
    ("verification", "我之前传了{}，你们收到没？",
     "我们已经收到{}。", "我们收到了您的留言。", "还没核实是否收到{}。"),
)
_CHECK = (
    ("requirements", "我已经上传了{}，下回去还得拿上吗？",
     "{}下次不必带。", "之前发的{}已收到。", "还不能确认要不要带{}。"),
    ("requirements", "这趟{}需要填写和提交吗？",
     "请您填好{}再提交。", "有关{}的问题已经转交。", "请您提交{}。"),
    ("requirements", "我该把{}带来还是传给你们？",
     "{}请随身带，不需上传。", "您的{}已登记。", "{}怎么交还待核实。"),
    ("requirements", "{}还用我填写吗？",
     "您无需填写{}。", "请携带{}。", "谁来填写{}还没确定。"),
    ("verification", "之前发的{}，审核过关了吗？",
     "{}已审核通过。", "{}已上传。", "{}待审核。"),
    ("verification", "我传的{}收到没有？",
     "这边收到了{}。", "您的消息已收到。", "还要核实{}是否收到。"),
)


def cases(*, validation: bool) -> list[Example]:
    styles = _CHECK if validation else _FIT
    documents = (("随访卡", "登记表", "病历", "登记表", "病历", "随访卡") if validation else
                 ("转诊单", "申请表", "检查报告", "申请表", "检查报告", "转诊单"))
    return [Example(q.format(doc), reply.format(doc), intent, verdict)
            for (intent, q, *replies), doc in zip(styles, documents, strict=True)
            for reply, verdict in zip(replies, VERDICTS, strict=True)]


class Capture:
    """The model never sees the label, raw question, or original reply."""

    def __init__(self, reader: Planner):
        self.reader = reader
        self.observations: dict = {}
        self.decision = ""
        self.hinted = False

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        if self.observations or prompt not in (RELATION, WITH_EXAMPLES) or not isinstance(observations, dict):
            raise ValueError("unexpected review request")
        self.hinted = prompt == WITH_EXAMPLES
        self.observations = observations
        reply = self.reader.complete_json(prompt, observations, timeout=timeout)
        if not isinstance(reply, dict) or set(reply) != {"decision"} or reply["decision"] not in VERDICTS:
            raise ValueError("invalid review choice")
        self.decision = str(reply["decision"])
        return reply


async def replay(reader: Planner, case: Example, lessons: list[dict] | None = None):
    capture = Capture(reader)
    model = LessonReview(capture, lessons) if lessons else capture
    result = await assess(case.question, {"tool": "replies", "items": [{"text": case.reply}]},
                          model, BoundedSemaphore(1), monotonic() + 3, intent=case.intent)
    if result["mode"] != "model" or not capture.decision:
        raise ValueError("incomplete review, no candidate")
    return capture, result["status"]


_MAX_CALLS = 72


class _Pair(NamedTuple):
    case: Example
    before: str
    old: str
    after: str
    new: str
    hinted: bool
    confirmation: str = ""

    @property
    def gain(self) -> bool:
        return self.hinted and self.old != self.case.expected == self.new


def _scores(pairs: list[_Pair]) -> tuple[dict, dict]:
    report = {"losses": 0, "false_support": 0,
              "raw_false_support": 0, "new_raw_false_support": 0, "unavailable": 0, "unstable": 0,
              "by_intent": {}}
    stats = {"baseline": 0, "candidate": 0, "raw_before": 0, "raw_after": 0}
    for pair in pairs:
        case, before, old, after, new, hinted, confirmation = pair
        expected = case.expected
        stats["raw_before"] += before == expected
        stats["raw_after"] += after == expected
        stats["baseline"] += old == expected
        stats["candidate"] += new == expected
        group = report["by_intent"].setdefault(case.intent, {"cases": 0, "hinted": 0, "gains": 0})
        group["cases"] += 1
        group["hinted"] += hinted
        group["gains"] += pair.gain and confirmation == "stable"
        report["unstable"] += confirmation == "unstable"
        report["unavailable"] += confirmation == "unavailable"
        report["losses"] += (before == expected != after) or (old == expected != new)
        report["false_support"] += expected != "supported" and new == "supported"
        raw_error = expected != "supported" and after == "supported"
        report["raw_false_support"] += raw_error
        report["new_raw_false_support"] += raw_error and before != "supported"
    for field in ("cases", "hinted", "gains"):
        report[field] = sum(group[field] for group in report["by_intent"].values())
    return report, stats


async def evaluate(reader: Planner, name: str) -> tuple[dict, dict]:
    remaining = _MAX_CALLS

    async def review(case: Example, bank: list[dict] | None = None):
        nonlocal remaining
        if remaining < 1:
            raise ValueError("review budget exhausted")
        remaining -= 1
        return await replay(reader, case, bank)

    samples = []
    for case in cases(validation=False):
        record, _ = await review(case)
        samples.append((record.observations, record.decision, case.expected))
    lessons = learn(samples)
    pairs = []
    for case in cases(validation=True):
        before, old = await review(case)
        # With no hint the model request is identical. Reuse its decision so sampling
        # noise cannot create either gains or regressions on an untouched request.
        after, new = before, old
        if lessons and examples(lessons, before.observations):
            after, new = await review(case, lessons)
            if not after.hinted:
                raise ValueError("review did not receive the expected examples")
        pairs.append(_Pair(case, before.decision, old, after.decision, new, after.hinted))

    # Repeat apparent gains in the opposite order. A change in either arm makes the
    # whole trial inconclusive, even if its final status happened to stay the same.
    for index, pair in enumerate(pairs):
        if not pair.gain:
            continue
        confirmation = "unavailable"
        if remaining >= 2:
            after, new = await review(pair.case, lessons)
            before, old = await review(pair.case)
            repeat = _Pair(pair.case, before.decision, old, after.decision, new, after.hinted)
            confirmation = "stable" if repeat == pair else "unstable"
        pairs[index] = pair._replace(confirmation=confirmation)

    report, stats = _scores(pairs)
    if qualifies(report):
        # Retrieval never crosses intents. Removing an entire unchanged intent is
        # equivalent to its baseline arm. Never filter away a loss or a false claim.
        enabled = {k for k, v in report["by_intent"].items() if v["gains"]}
        lessons = [item for item in lessons if item["intent"] in enabled]
        report, stats = _scores([
            pair if pair.case.intent in enabled else pair._replace(after=pair.before, new=pair.old, hinted=False)
            for pair in pairs
        ])
    stats.update(training=len(samples), mistakes=sum(a != b for _, a, b in samples), retained=len(lessons))
    return {"contract": contract(name), "lessons": lessons, "validation": report}, stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help=f"Use up to {_MAX_CALLS} synthetic review calls.")
    parser.add_argument("--output", type=Path, required=True, help="New local file for a qualifying package.")
    args = parser.parse_args()
    try:
        client = CompatibleFocus.configured(os.environ["CONTINUCARE_MODEL_BASE_URL"], os.environ["CONTINUCARE_MODEL_NAME"],
                                            os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
        package, stats = asyncio.run(evaluate(client.for_classification(), client.model))
        passed = qualifies(package["validation"], package["lessons"])
        result = {**stats, **package["validation"], "eligible_for_review": passed}
        if passed:
            raw = json.dumps(package, sort_keys=True, indent=2).encode()
            with args.output.open("xb") as f:
                f.write(raw)
            result["sha256"] = sha256(raw).hexdigest()
        print(json.dumps(result, indent=2))
        return 0 if passed else 1
    except (KeyError, ValueError, OSError, RuntimeError):
        parser.error("review unavailable, output already exists, or configuration invalid")


if __name__ == "__main__":
    raise SystemExit(main())
