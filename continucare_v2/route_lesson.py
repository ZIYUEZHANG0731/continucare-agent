"""A reviewed exception to a missed preparation route. No authority to answer or write."""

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
RETRY_INTENTS = ("requirements", "verification", "other")
# A contrast may only narrow a review and can never cause a new lookup.
BOUNDARIES = ("procedure", "how", "logistics", "which")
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

    def permits(self, documents: list[str], clauses: list[list[str]]) -> bool:
        return profile(documents, clauses) in self.profiles and not set(self.preserve).intersection(clauses[-1])

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        return self.planner.complete_json(prompt, observations, timeout=timeout)


def contract(model: str) -> str:
    source = ["route-review/2", model, INTERPRET, sorted(CONCEPTS), SECOND_READ, METHODS, PROFILES,
              RETRY_INTENTS, OPERATIONS, BOUNDARIES, BILLING.pattern]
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
        if (not isinstance(data, dict) or set(data) != {"contract", "method", "profiles", "results", "preserve"}
                or data["contract"] != contract(model) or data["method"] not in METHODS
                or not isinstance(data["preserve"], list) or not data["preserve"]
                or sorted(set(data["preserve"])) != data["preserve"] or not set(data["preserve"]) <= set(BOUNDARIES)
                or not qualified(data["profiles"], data["results"])):
            raise ValueError
        return RoutePlanner(planner, tuple(data["profiles"]), data["method"], digest, tuple(data["preserve"]))
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise ValueError("无法核验复诊意图复核策略，请检查模型、复测记录与审核摘要。") from exc
