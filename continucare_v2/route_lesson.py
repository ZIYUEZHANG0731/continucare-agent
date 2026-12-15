"""One reviewed direction for reconsidering a preparation route. No authority to answer or write."""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .handoff_review import Planner
from .preparation_semantics import BILLING, CONCEPTS, INTERPRET, OPERATIONS

METHODS = {
    "purpose": "先判断患者想得到的结果。个人材料要求可以从医护署名回复核对。即使开头提到手续，也要判断实际是在问自己的要求，还是询问通用办理步骤。",
    "context": "按语序分清铺垫和最后的疑问。关注最后真正请求的动作。结合前文确定对象，不能把开场白或对过去操作的复述当作当前请求。",
    "object": "documents 是本地核实的具体材料。specific_document 表示名称已省略，unknown 可能只是被遮去的名称或修饰语。判断患者是否在核对本人对此材料还需做什么。",
}
# For an already accepted request, test whether the requested answer
# actually requires a personal record before suppressing the lookup.
_ANSWER_TEST = """
先设想能回答末句的最短答复。必须描述个人交代或确认本人材料状态的，保留个人核对。
若答复应当给操作步骤、位置或通用办理方式，选 other。how 可能询问医护的原话或意见，
也可能询问操作方法。判断它修饰哪个动作。staff 指医护，tell 是说，staff_said 是已有答复，
request 是要求。还原前文省略的动作后再判断，不能只按出现某个概念选择。"""
ACCEPT_METHODS = {
    **{name: method + _ANSWER_TEST for name, method in METHODS.items()},
    "scope": "先确定疑问修饰的是谁的哪个动作。staff 是医护，tell、staff_said、request 分别表示说、回复或交代、要求。"
             "区分询问既往交代的内容与询问实际操作的方法。若疑问省略对象，结合前文还原，不凭单个概念判断。",
}
RETRY_INTENTS = ("requirements", "verification", "other")
# A contrast may only narrow a review and can never cause a new lookup.
BOUNDARIES = ("procedure", "how", "logistics", "which")
# Source and time of a statement, never material names or preparation actions.
SOURCE_CONTEXT = ("staff", "past", "staff_said", "tell", "request")
PROFILES = ("context", "named", "indirect")
SECOND_READ = """请给材料问题选择能够回答它的信息来源。仅返回 JSON {"intent":"requirements"|"verification"|"other"}。
request 是最后一句，context 是前文。先独立还原 request 的疑问，再用 context 补足对象和限定。
- 想知道自己此行是否还要做某事、医护如何要求，查本人的材料要求，选 requirements。
- 想核实医护是否收到、审核、退回材料，查收件状态，选 verification。
- 在问怎么做、去哪里、什么步骤或多少费用，查办事指南，选 other。提醒、代办、拒绝、通用规定以及无法判断也选 other。
mine 本人，visit 就诊，still 仍然，need 需要，then 再，redo 重新，question 疑问。
carry 带，sign 签，print 打印，fill 填，upload 上传，capture 拍，supply 交。
procedure 流程或收费，how 怎样，which 什么。区分仅在前文提及的流程和实际询问的流程。
"""


def review_input(documents: list[str], clauses: list[list[str]]) -> dict:
    return {"request": clauses[-1], "context": clauses[:-1], "documents": documents}


def profile(documents: list[str], clauses: list[list[str]]) -> str:
    """Limit eligibility, not the verdict. A task unrelated to this visit must stay out."""
    words = {w for clause in clauses for w in clause}
    if len(documents) != 1 or "visit" not in words or not words & OPERATIONS.keys():
        return ""
    if words & {"other_person", "interface", "general", "reschedule", "reminder", "set_up",
                "edit", "checkmark", "forward", "delegate", "responsible", "reissue"}:
        return ""
    if not words & {"question", "need"} or not words & {"then", "redo", "still"}:
        return ""
    if len(clauses) > 1:
        return "context"
    return "indirect" if documents == ["specific_document"] else "named"


@dataclass(frozen=True)
class RoutePlanner:
    planner: Planner
    profiles: tuple[str, ...]
    method: str
    approval: str
    preserve: tuple[str, ...]
    reconsider: tuple[str, ...] = ()

    def permits(self, documents: list[str], clauses: list[list[str]], intent: str = "other") -> bool:
        if profile(documents, clauses) not in self.profiles:
            return False
        if set(self.preserve).intersection(clauses[-1]):
            return False
        if self.reconsider:
            return intent == "requirements" and bool(set(self.reconsider).intersection(clauses[-1]))
        return intent == "other"

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        return self.planner.complete_json(prompt, observations, timeout=timeout)


def contract(model: str, *, reconsider: bool = False) -> str:
    source = ["route-review/2", model, INTERPRET, sorted(CONCEPTS), SECOND_READ, METHODS, PROFILES,
              RETRY_INTENTS, OPERATIONS, BOUNDARIES, BILLING.pattern]
    if reconsider:
        source.extend(["reconsider/2", ACCEPT_METHODS, SOURCE_CONTEXT])
    return sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()


def qualified(profiles: list[str], results: dict) -> bool:
    if (not isinstance(profiles, list) or not profiles or not all(p in PROFILES for p in profiles)
            or sorted(set(profiles)) != profiles or not isinstance(results, dict) or set(profiles) != set(results)):
        return False
    for counts in results.values():
        if (not isinstance(counts, dict) or set(counts) != {"misses", "tested", "controls", "gains", "losses", "unstable"}
                or any(type(n) is not int or n < 0 for n in counts.values())
                or not 2 <= counts["misses"] <= 12 or not 2 <= counts["gains"] <= counts["tested"] <= 12
                or not 2 <= counts["controls"] <= 12 or counts["losses"] or counts["unstable"]):
            return False
    return True


def load_route(planner: Planner, model: str, filename: str, digest: str) -> RoutePlanner:
    try:
        with Path(filename).open("rb") as stream:
            raw = stream.read(16_385)
        if len(raw) > 16_384 or sha256(raw).hexdigest() != digest:
            raise ValueError
        data = json.loads(raw)
        # A package must validate exactly one direction. An accepted-route
        # experiment can never grant the ability to reopen an exit.
        if not isinstance(data, dict):
            raise TypeError
        reconsider = "reconsider" in data
        field = "reconsider" if reconsider else "preserve"
        fields = {"contract", "method", "profiles", "results", field}
        if reconsider:
            fields.add("discovery_results")
            if "preserve" in data:
                fields.add("preserve")
                if data["preserve"] not in ([cue] for cue in SOURCE_CONTEXT):
                    raise ValueError
        terms = data.get(field)
        if (set(data) != fields
                or data["contract"] != contract(model, reconsider=reconsider)
                or data["method"] not in (ACCEPT_METHODS if reconsider else METHODS)
                or reconsider and not qualified(data["profiles"], data["discovery_results"])
                or not isinstance(terms, list) or not terms
                or sorted(set(terms)) != terms or not set(terms) <= set(BOUNDARIES)
                or not qualified(data["profiles"], data["results"])):
            raise ValueError
        return RoutePlanner(planner, tuple(data["profiles"]), data["method"], digest,
                            tuple(data.get("preserve", ())), tuple(data.get("reconsider", ())))
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise ValueError("无法核验复诊意图复核策略，请检查模型、复测记录与审核摘要。") from exc
