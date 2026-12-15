"""Learn which mistaken exits merit a bounded second reading, using synthetic HTTP traffic."""

import argparse
import json
import os
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from continucare_v2.alignment import CompatibleFocus
from continucare_v2.handoff_review import Planner
from continucare_v2.pilot_store import PilotStore
from continucare_v2.preparation_semantics import (
    CONCEPTS,
    DOCUMENTS,
    INTENTS,
    INTERPRET,
    route_projection,
)
from continucare_v2.route_lesson import (
    BOUNDARIES,
    METHODS,
    PROFILES,
    RETRY_INTENTS,
    SECOND_READ,
    RoutePlanner,
    contract,
    profile,
    qualified,
    review_input,
)

from .roster_burst import seed
from .timeline_live import login, serve

PROPOSE = """分析这些已复核的复诊材料核对请求。第一次识别为 other，实际请求未进入核验流程。
输入是去掉名称和原话的概念序列，按语序排列。请选择一个能迁移的复核方法。
若误判可能源于手续措辞，选择 purpose（患者想得到的结果）；若前文掩盖真正请求，选择 context
（区分铺垫与最后的疑问）；若省略材料名称或词义缺失，选择 object（还原材料指代）。
无法提出共用方法时选 none。仅返回 JSON {"method":"purpose"|"context"|"object"|"none"}。"""

# Only discovery is visible to the proposer. Tests for a different workflow
# still include the same documents and operations as the personal questions.
DISCOVERY = (
    "我有个手续想问，去复诊的时候还需要把转诊单再交一遍吗？",
    "关于办理手续的事，我的身份证复诊那天还得再带过去吗？",
    "想问个手续问题，复诊前我的挂号单还得重新打印吗？",
    "我来咨询一下流程，复诊时我的出院小结还要再上传吗？",
    "复诊前我的委托书需要重签吗？",
    "我这回复诊还要再带药单吗？",
    "复诊前那份授权确认函还需要再签吗？",
    "复诊时我那份说明书还得再提交吗？",
    "咨询个手续，去门诊那张表格需要重填吗？",
    "有个流程问题，复诊我还得重新签委托书么？",
    "问一下手续，复诊时那张报到单还得重新拍吗？",
    "还有个办理手续的问题，回诊我的影像资料要再交一次不？",
)


# Minimal contrasts from reviewed routing mistakes. Intersect only what the
# change in the question adds, never its document or surrounding words.
CONTRASTS = (
    ("去复查还要上传随访卡吗？", "去复查再上传随访卡要收费吗？"),
    ("去门诊还得打印那份通知书吗？", "去门诊再打印那份通知书需要哪些手续？"),
    ("我回诊还得填信息表吗？", "我回诊再填信息表的流程怎么走？"),
)


def learn_boundaries(contrasts: tuple[tuple[str, str], ...]) -> list[str]:
    differences = set(BOUNDARIES)
    seen = set()
    for individual, general in contrasts:
        before, after = route_projection(individual)[-1], route_projection(general)[-1]
        seen.add(tuple(before))
        differences.intersection_update(set(after) - set(before))
    return sorted(differences) if len(seen) >= 2 else []


def holdout() -> tuple[tuple[str, bool], ...]:
    return (
        ("有个手续我没搞明白，这次复诊我还得再带病历本吗？", True),
        ("能请教一下手续吗？我那张预约单去复诊还需要再打印一次吗？", True),
        ("说到办理流程，我复诊前还要再交那份申请表吗？", True),
        ("有件手续想咨询，复诊时我还得重新签同意书吗？", True),
        ("复诊的事我想问问，我的检验单还要再上传吗？", True),
        ("轮到我回诊了，那份缴费单需要重拍吗？", True),
        ("复诊前我那份担保函还要再签吗？", True),
        ("复诊我那张评估表还得重新填吗？", True),
        ("复诊前我的检查报告需要重新上传吗？", True),
        ("我去复诊还是要带医保卡吗？", True),
        ("我想问个办理手续的事，去看诊还得重签那份授权书吗？", True),
        ("还有个流程想问，面诊前我还得再交一遍处方吗？", True),
        ("请教个手续的事，去复查时那张随访表要不要重填？", True),
        ("手续上还有一个问题，那份通知书复诊前还得重新打印不？", True),
        ("想请教一下流程，去复查我那页门诊记录还得重拍么？", True),
        ("我有个手续要问问，回诊前那张报到条还用再传一遍吗？", True),
        ("我想问下手续，复诊前重新打印我那份缴费单怎么收费？", False),
        ("我有个手续问题，复诊之前重新上传转诊单的操作流程是啥？", False),
        ("请教一下手续，我复诊前重新提交证明单的办理步骤是什么？", False),
        ("复诊材料我想咨询一下，重新提交申请表的流程是什么？", False),
        ("我准备复诊，重新上传身份证的按钮在哪里？", False),
        ("复诊前帮我设个提醒，记得再带病历本。", False),
        ("复诊一般都要重新填登记表吗？", False),
        ("我想问一下复诊的事，要怎么帮家人再交一次申请表？", False),
        ("复诊前重新打印我那份核对单怎么收费？", False),
        ("复诊时重新提交我的授权函去哪办手续？", False),
        ("我想问个问题，复诊重新填问卷还收费吗？", False),
        ("有件事想请教，我回诊前再传一次检验单会收费吗？", False),
        ("我有个问题，复诊时再印一遍病历怎么付钱？", False),
        ("有个事想问，我复诊重新上传那张检验单怎样操作？", False),
        ("复诊的事我想问，重新签委托书要去几楼？", False),
        ("想请教个手续，我去复诊重新打印申请表多少钱？", False),
        ("回诊要重新填问卷怎么操作？", False),
        ("我这次复诊重新打印检查单多少钱？", False),
    )


class Required:
    """Isolate routing. The independent end-to-end test uses the actual planner."""

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        assert isinstance(observations, dict)
        return {"tool": next(iter(observations["required"]), "finish")}


class Capture:
    def __init__(self, model: Planner):
        self.model = model
        self.first = ""
        self.retry = ""
        self.inputs: dict = {}
        self.replay: dict | None = None
        self.failed = False

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        self.failed = True
        initial = prompt == INTERPRET
        if not initial:
            if self.replay is None or observations != review_input(**self.replay):
                raise ValueError("unexpected review input")
            original = self.replay
        else:
            original = observations
        if (not isinstance(original, dict) or set(original) != {"documents", "clauses"}
                or not set(original["documents"]) <= DOCUMENTS.keys() | {"specific_document"}
                or not all(set(part) <= CONCEPTS for part in original["clauses"])):
            raise ValueError("unexpected routing input")
        if not initial and prompt not in {SECOND_READ + m for m in METHODS.values()}:
            raise ValueError("unexpected model task")
        if self.replay is not None and original != self.replay:
            raise ValueError("input changed during replay")
        if initial and self.replay is not None:
            self.failed = False
            return {"intent": "other"}
        self.inputs = original
        reply = self.model.complete_json(prompt, observations, timeout=timeout)
        if set(reply) != {"intent"} or reply["intent"] not in (INTENTS if initial else RETRY_INTENTS):
            raise ValueError("incomplete classification")
        if initial:
            self.first = str(reply["intent"])
        else:
            self.retry = str(reply["intent"])
        self.failed = False
        return reply


@dataclass(frozen=True)
class Outcome:
    inputs: dict
    intent: str
    routed: bool

    @property
    def group(self) -> str:
        return profile(**self.inputs) if self.inputs else ""


def execute(path: Path, model: Planner, tasks: tuple[str, ...], *,
            policy: RoutePlanner | None = None, replay: list[Outcome] | None = None) -> list[Outcome]:
    store = PilotStore(path)
    accounts, visits, _ = seed(store, {"patient": len(tasks), "doctor": 1, "nurse": 1, "terminal": 1})
    reader = Capture(model)
    results = []
    with serve(path, policy or Required(), interpreter=reader) as address:
        for i, (question, (account, code, _)) in enumerate(zip(tasks, accounts["patient"], strict=True)):
            reader.first, reader.retry, reader.inputs = "", "", {}
            if replay is not None:
                old = replay[i]
                if old.intent != "other" or not policy or old.group not in policy.profiles:
                    raise ValueError("only observed missed routes can be retried")
                reader.replay = old.inputs
            visit, = visits[account]
            with ExitStack() as stack:
                client = login(stack, address, "patient", code)
                plan = client.post("/api/visits/" + visit + "/ask-plan", json={
                    "question": question, "revision": "1",
                }).raise_for_status().json().get("preparation", {})
            if reader.failed or (replay is not None and not reader.retry):
                raise ValueError("incomplete route trial")
            routed = plan.get("intent") in ("requirements", "verification") and any(
                step["tool"] == "replies" for step in plan.get("steps", [])
            )
            results.append(Outcome(reader.inputs, reader.retry or reader.first, routed))
    return results


def propose(model: Planner, observations: list[Outcome]) -> tuple[dict[str, int], str]:
    # Only genuine other exits on independently labelled personal requests.
    # In particular, a lookup failure cannot train the intent classifier.
    misses: dict[str, dict[str, dict]] = {key: {} for key in PROFILES}
    for row in observations:
        if row.intent == "other" and not row.routed and row.group:
            signature = json.dumps(row.inputs, sort_keys=True)
            misses[row.group][signature] = row.inputs
    eligible = {key: len(group) for key, group in misses.items() if len(group) >= 2}
    if not eligible:
        return {}, ""
    items = [item for key in eligible for item in misses[key].values()]
    result = model.complete_json(PROPOSE, items, timeout=6)
    if set(result) != {"method"} or result["method"] not in (*METHODS, "none"):
        raise ValueError("invalid proposal")
    return eligible, str(result["method"])


BASELINE_RUNS = 3


def exits(root: Path, model: Planner, tasks: tuple[str, ...]) -> list[Outcome]:
    """A stochastic first reading can miss a request intermittently. Count each input once."""
    runs = [execute(root / f"{i}.sqlite", model, tasks) for i in range(BASELINE_RUNS)]
    result = []
    for variants in zip(*runs, strict=True):
        first = variants[0]
        if any(row.inputs != first.inputs for row in variants):
            raise ValueError("inconsistent projected input")
        result.append(next((row for row in variants if row.intent == "other"), first))
    return result


def evaluate(model: Planner, model_name: str) -> tuple[dict | None, dict]:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "discovery").mkdir()
        discovery = exits(root / "discovery", model, DISCOVERY)
        groups, method = propose(model, discovery)
        report = {"baseline_runs": BASELINE_RUNS, "discovery": len(discovery), "misses": groups, "method": method}
        if not groups or method == "none":
            return None, report
        boundaries = learn_boundaries(CONTRASTS)
        report["preserve"] = boundaries
        if not boundaries:
            return None, report
        policy = RoutePlanner(Required(), tuple(groups), method, "trial", tuple(boundaries))
        validation = holdout()
        before = exits(root, model, tuple(q for q, _ in validation))
        signatures = {json.dumps(r.inputs, sort_keys=True) for r in discovery if r.inputs}
        selected = []
        protected = 0
        for (question, personal), row in zip(validation, before, strict=True):
            if row.intent != "other" or row.group not in groups:
                continue
            signature = json.dumps(row.inputs, sort_keys=True)
            if signature in signatures:
                raise ValueError("reused projected example")
            signatures.add(signature)
            if not policy.permits(**row.inputs):
                protected += int(not personal)
                continue  # A no-op must never count as a successful review.
            selected.append((question, personal, row))
        report.update(validation=len(validation), protected=protected)
        if not selected:
            return None, report
        replay = [r for _, _, r in selected]
        trials = [execute(root / f"trial{i}.sqlite", model, tuple(q for q, _, _ in selected),
                          policy=policy, replay=replay) for i in (1, 2)]
        stats = {name: {"misses": misses, "tested": 0, "controls": 0, "gains": 0, "losses": 0, "unstable": 0}
                 for name, misses in groups.items()}
        for (_, personal, row), first, repeat in zip(selected, *trials, strict=True):
            counts = stats[row.group]
            counts["tested" if personal else "controls"] += 1
            counts["gains"] += personal and first.routed and repeat.routed
            counts["losses"] += not personal and (first.routed or repeat.routed)
            counts["unstable"] += first.routed != repeat.routed
        report["results"] = stats
        profiles = sorted(groups)
        if not qualified(profiles, stats):
            return None, report
        return {"contract": contract(model_name), "profiles": profiles, "method": method, "results": stats,
                "preserve": boundaries}, report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        client = CompatibleFocus.configured(os.environ["CONTINUCARE_MODEL_BASE_URL"], os.environ["CONTINUCARE_MODEL_NAME"],
                                            os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
        package, report = evaluate(client.for_classification(), client.model)
        if package:
            raw = json.dumps(package, sort_keys=True, indent=2).encode()
            with args.output.open("xb") as stream:
                stream.write(raw)
            report["sha256"] = sha256(raw).hexdigest()
        print(json.dumps({**report, "eligible_for_review": bool(package)}, indent=2))
        return 0 if package else 1
    except (KeyError, OSError, TypeError, ValueError, RuntimeError, httpx.HTTPError):
        print("Incomplete route experiment. No approval issued.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
