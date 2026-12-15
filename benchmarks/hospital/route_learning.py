"""Learn which mistaken routes merit a bounded second reading, using synthetic HTTP traffic."""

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
    OPERATIONS,
    route_projection,
)
from continucare_v2.route_lesson import (
    ACCEPT_METHODS,
    BOUNDARIES,
    METHODS,
    PROFILES,
    RETRY_INTENTS,
    SECOND_READ,
    SOURCE_CONTEXT,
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

PROPOSE_ACCEPTS = """下列问题原本只需办事指南，模型却把它们分到个人复诊要求，实际触发了查署名回复。
输入是去掉名称和原话的概念序列。选择一个可迁移的复核角度。若患者想要的结果和材料无关，选择 purpose；
若前句盖过末句的目标，选 context；若材料指代造成误读，选 object。不确定可选 none。
只返回 JSON {"method":"purpose"|"context"|"object"|"none"}。"""

# Each pair holds a visit, document and operation constant. Only a demonstrated
# false start paired with an actual successful personal lookup can teach a cue.
ACCEPT_DISCOVERY = (
    ("我准备复诊，手机上那份问卷还要重新填吗？", "我准备复诊，手机上那份问卷怎么重新填？"),
    ("去复诊的时候，报告照片还需要重新上传吗？", "去复诊的时候，报告照片怎么重新上传？"),
    ("我这次去门诊，那份委托书要重新签吗？", "我这次去门诊，那份委托书要怎么重新签？"),
    ("复诊前我想问，出院小结需要重新打印吗？", "复诊前我想问，出院小结如何重新打印？"),
    ("关于复诊，我得再拍一次身份证吗？", "关于复诊，我得怎么再拍一次身份证？"),
    ("我准备回诊，登记表还用重新填吗？", "我准备回诊，登记表填错怎么重新填？"),
)


# Personal requests sharing a potential trigger. They are visible to the
# discovery replay only, never to the initial proposer or held-out scoring.
ACCEPT_CONTROLS = (
    "复诊的预约单还得再打印一次吗，上回大夫是咋说的？",
    "去复查的登记表还需要重填吗，护士怎么交代？",
    "我回诊得重新交影像资料吗，医生之前怎么要求？",
    "我回诊还得重新签委托书吗，护士当时如何答复？",
    "下回去复诊还得再带医保卡吗，医院怎么要求？",
    "回诊还需要再上传报告吗，护士是咋说的呢？",
)

CORRECT = """复诊意图复核方法在发现集重放时失误。failed_method 为原方法，failures 中是去掉名称和原话的概念序列，
expected 为核实的目标，observed 为两次实际路由。preserve 为从反例归纳的保护条件，末句符合时保留原始首判。
若保护已覆盖误伤且原方法能纠正误接，可沿用原方法。没有保护时不得重复。其余按失败原因更换方法。
purpose 核对期望结果，context 区分前文与当前目标，object 消解材料指代，scope 区分疑问针对的动作及主体。
没有把握则选 none。只返回 JSON {"method":"purpose"|"context"|"object"|"scope"|"none"}。"""


def accepted_holdout() -> tuple[tuple[str, bool], ...]:
    # The same question concept occurs in both labels. A cue may trigger a
    # review, but is never sufficient evidence to deny a personal lookup.
    return (
        ("下周我回来复诊，申请表怎么在手机上重新填一次？", False),
        ("下回复诊前，那张转诊单怎么在网上再交一遍？", False),
        ("我周一去复查，电子病历怎么在家重新打印？", False),
        ("有个事想问，我复诊去之前怎么重新上传那张通知单？", False),
        ("这次回去复诊，如何在手机上重新签授权书？", False),
        ("请问一下，我去复诊前想重拍处方照片要怎么弄？", False),
        ("我最近得复诊，那份信息表填到一半怎么再打开来填？", False),
        ("我复诊那天，再打印一次缴费单怎么操作呢？", False),
        ("复诊前我还得再带病历吗，医生是怎么交代的？", True),
        ("这回复诊还要再交转诊单吗，护士上回怎么说的？", True),
        ("回去复查之前要不要重新打印那份通知单，医生怎么要求的？", True),
        ("复诊前授权书还得重新签吗，上回医护怎么回复我的？", True),
        ("下次复诊我还要再拍药单吗，医生怎么答复的？", True),
        ("我复诊之前还需要重新填申请表吗，医护怎么说的？", True),
    )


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
        self.replay: Outcome | None = None
        self.failed = False

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        self.failed = True
        initial = prompt == INTERPRET
        if not initial:
            if self.replay is None or observations != review_input(**self.replay.inputs):
                raise ValueError("unexpected review input")
            original = self.replay.inputs
        else:
            original = observations
        if (not isinstance(original, dict) or set(original) != {"documents", "clauses"}
                or not set(original["documents"]) <= DOCUMENTS.keys() | {"specific_document"}
                or not all(set(part) <= CONCEPTS for part in original["clauses"])):
            raise ValueError("unexpected routing input")
        if not initial and prompt not in {SECOND_READ + m for m in (*METHODS.values(), *ACCEPT_METHODS.values())}:
            raise ValueError("unexpected model task")
        if self.replay is not None and original != self.replay.inputs:
            raise ValueError("input changed during replay")
        if initial and self.replay is not None:
            self.failed = False
            return {"intent": self.replay.intent}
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
                if not policy or not policy.permits(**old.inputs, intent=old.intent):
                    raise ValueError("only observed eligible routes can be retried")
                reader.replay = old
            visit, = visits[account]
            with ExitStack() as stack:
                client = login(stack, address, "patient", code)
                plan = client.post("/api/visits/" + visit + "/ask-plan", json={
                    "question": question, "revision": "1",
                }).raise_for_status().json().get("preparation", {})
            steps = plan.get("steps", [])
            routed = plan.get("intent") in ("requirements", "verification") and any(
                step["tool"] == "replies" for step in steps
            )
            # A missing tool result is not evidence that the model corrected an
            # erroneous lookup. Require the observable route to agree on replay.
            if (reader.failed or plan and (plan.get("mode") != "model"
                    or any(step["state"] == "unavailable" for step in steps))
                    or replay is not None and (not reader.retry or routed != (reader.retry != "other"))):
                raise ValueError("incomplete route trial")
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
    return eligible, choose_method(model, PROPOSE, items)


def choose_method(model: Planner, prompt: str, items: object) -> str:
    result = model.complete_json(prompt, items, timeout=6)
    methods = ACCEPT_METHODS if prompt == CORRECT else METHODS
    if set(result) != {"method"} or result["method"] not in (*methods, "none"):
        raise ValueError("invalid proposal")
    return str(result["method"])


BASELINE_RUNS = 3


def exits(root: Path, model: Planner, tasks: tuple[str, ...], *, accepted: bool = False) -> list[Outcome]:
    """A stochastic first reading can miss a request intermittently. Count each input once."""
    runs = [execute(root / f"{i}.sqlite", model, tasks) for i in range(BASELINE_RUNS)]
    result = []
    for variants in zip(*runs, strict=True):
        first = variants[0]
        if any(row.inputs != first.inputs for row in variants):
            raise ValueError("inconsistent projected input")
        if accepted:
            result.append(next((row for row in variants if row.intent == "requirements" and row.routed), first))
        else:
            result.append(next((row for row in variants if row.intent == "other"), first))
    return result


def diverse(items: list[dict]) -> bool:
    documents = {tuple(item["documents"]) for item in items}
    actions = {OPERATIONS[token] for item in items for part in item["clauses"] for token in part
               if token in OPERATIONS}
    return len(documents) >= 2 and len(actions) >= 2


def accepted_proposal(model: Planner, discovery: list[Outcome]) -> tuple[dict[str, int], str, list[str]]:
    # Learn one trigger from errors spanning multiple document and action
    # families. Keep utterances, document names and destinations out of the artifact.
    support: dict[tuple[str, str], dict[str, Outcome]] = {}
    for personal, general in zip(discovery[::2], discovery[1::2], strict=True):
        if (not general.group or any(not row.routed or row.intent != "requirements" for row in (personal, general))
                or personal.inputs["documents"] != general.inputs["documents"]):
            continue
        added = set(general.inputs["clauses"][-1]) - set(personal.inputs["clauses"][-1])
        for cue in added.intersection(BOUNDARIES):
            support.setdefault((general.group, cue), {})[json.dumps(general.inputs, sort_keys=True)] = general
    for (group, cue), examples in sorted(support.items(), key=lambda x: (-len(x[1]), x[0])):
        items = [row.inputs for row in examples.values()]
        if diverse(items):
            return {group: len(items)}, choose_method(model, PROPOSE_ACCEPTS, items), [cue]
    return {}, "", []


def learn_preservation(policy: RoutePlanner, cases: tuple[tuple[str, bool], ...],
                       discovery: list[Outcome], failures: list[dict]) -> tuple[str, ...]:
    """Find the narrowest shared context of actual harms with independent support."""
    losses = [item["clauses"][-1] for item in failures if item["expected"] == "requirements"]
    if not losses:
        return ()
    candidates = set(SOURCE_CONTEXT).intersection(*losses)
    controls = []
    for (_, personal), row in zip(cases, discovery, strict=True):
        if not row.inputs:
            continue
        if not personal:
            # Even an already-correct exit is counterevidence against a blanket exemption.
            candidates.difference_update(row.inputs["clauses"][-1])
        elif row.routed and policy.permits(**row.inputs, intent=row.intent):
            controls.append(row.inputs)
    options = []
    for cue in candidates:
        covered = [item for item in controls if cue in item["clauses"][-1]]
        if diverse(covered) and len(controls) - len(covered) >= 2:
            options.append((len(covered), cue))
    return (min(options)[1],) if options else ()


def assess(root: Path, model: Planner, policy: RoutePlanner, groups: dict[str, int],
           cases: tuple[tuple[str, bool], ...], before: list[Outcome], signatures: set[str]) -> tuple[dict, list[dict]]:
    """Replay one frozen first verdict twice. Only discovery failures may inform a correction."""
    selected = []
    protected = 0
    for (question, personal), row in zip(cases, before, strict=True):
        if row.inputs:
            signature = json.dumps(row.inputs, sort_keys=True)
            if signature in signatures:
                raise ValueError("reused projected example")
            signatures.add(signature)
        if row.group not in groups or row.intent != ("requirements" if policy.reconsider else "other"):
            continue
        if row.routed != bool(policy.reconsider):
            continue
        if not policy.permits(**row.inputs, intent=row.intent):
            protected += int(personal == row.routed)
            continue  # A no-op must never count as a successful review.
        selected.append((question, personal, row))
    stats = {name: {"misses": misses, "tested": 0, "controls": 0, "gains": 0, "losses": 0, "unstable": 0}
             for name, misses in groups.items()}
    report = {"protected": protected, "results": stats}
    failures = []
    if not selected:
        return report, failures
    replay = [r for _, _, r in selected]
    trials = [execute(root / f"trial{i}.sqlite", model, tuple(q for q, _, _ in selected),
                      policy=policy, replay=replay) for i in (1, 2)]
    for (_, personal, row), first, repeat in zip(selected, *trials, strict=True):
        counts = stats[row.group]
        mistaken = personal != row.routed
        counts["tested" if mistaken else "controls"] += 1
        counts["gains"] += mistaken and first.routed == repeat.routed == personal
        counts["losses"] += not mistaken and (first.routed != personal or repeat.routed != personal)
        counts["unstable"] += first.routed != repeat.routed
        if first.routed != personal or repeat.routed != personal:
            failures.append({**row.inputs, "expected": "requirements" if personal else "other",
                             "observed": ["requirements" if r.routed else "other" for r in (first, repeat)]})
    return report, failures


def evaluate(model: Planner, model_name: str, *, false_starts: bool = False) -> tuple[dict | None, dict]:
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "discovery").mkdir()
        questions = tuple(q for pair in ACCEPT_DISCOVERY for q in pair) + ACCEPT_CONTROLS if false_starts else DISCOVERY
        discovery = exits(root / "discovery", model, questions, accepted=false_starts)
        if false_starts:
            groups, method, boundaries = accepted_proposal(model, discovery[:len(ACCEPT_DISCOVERY) * 2])
        else:
            groups, method = propose(model, discovery)
            boundaries = learn_boundaries(CONTRASTS)
        field = "reconsider" if false_starts else "preserve"
        report = {"baseline_runs": BASELINE_RUNS, "discovery": len(discovery), "misses": groups,
                  "method": method, field: boundaries}
        if not groups or method == "none" or not boundaries:
            return None, report
        profiles = sorted(groups)
        policy = RoutePlanner(Required(), tuple(groups), method, "trial",
                              () if false_starts else tuple(boundaries), tuple(boundaries) if false_starts else ())
        package = {"contract": contract(model_name, reconsider=false_starts), "profiles": profiles, field: boundaries}
        if false_starts:
            attempts = []
            report["discovery_trials"] = attempts
            cases = tuple((q, i % 2 == 0 or i >= len(ACCEPT_DISCOVERY) * 2) for i, q in enumerate(questions))
            for attempt in range(2):
                folder = root / f"proposal{attempt}"
                folder.mkdir()
                checks, failures = assess(folder, model, policy, groups, cases, discovery, set())
                attempts.append({"method": policy.method, **checks})
                if qualified(profiles, checks["results"]):
                    package["discovery_results"] = checks["results"]
                    break
                if attempt or not failures:
                    return None, report
                guard = learn_preservation(policy, cases, discovery, failures)
                revised = choose_method(model, CORRECT, {"failed_method": policy.method, "failures": failures,
                                                         "preserve": list(guard)})
                if revised == "none" or (revised == policy.method and not guard):
                    return None, report
                if guard:
                    package["preserve"] = report["preserve"] = list(guard)
                policy = RoutePlanner(Required(), tuple(groups), revised, "trial", guard, tuple(boundaries))
                report["method"] = revised

        # No feedback, method selection or second chance after opening the holdout.
        validation = accepted_holdout() if false_starts else holdout()
        before = exits(root, model, tuple(q for q, _ in validation), accepted=false_starts)
        signatures = {json.dumps(r.inputs, sort_keys=True) for r in discovery if r.inputs}
        final, _ = assess(root, model, policy, groups, validation, before, signatures)
        report.update(validation=len(validation), **final)
        if not qualified(profiles, final["results"]):
            return None, report
        return {**package, "method": policy.method, "results": final["results"]}, report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--false-starts", action="store_true", help="Review observed unwanted personal lookups only.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        client = CompatibleFocus.configured(os.environ["CONTINUCARE_MODEL_BASE_URL"], os.environ["CONTINUCARE_MODEL_NAME"],
                                            os.environ.get("CONTINUCARE_MODEL_API_KEY", ""))
        package, report = evaluate(client.for_classification(), client.model, false_starts=args.false_starts)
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
