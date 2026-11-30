"""Patient-owned preparation steps and their event-derived status."""

from dataclasses import dataclass
from datetime import date
from typing import Literal, NotRequired, TypedDict

PLAN_VERSION = "visit-preparation/1"


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    instruction: str
    recipient: Literal["nurse", "doctor"]
    checklist: tuple[tuple[str, str], ...]
    support: str
    resource: str


STEPS = (
    Step(
        "bring-documents", "把复诊资料收在一起",
        "复诊时请携带出院小结和目前的用药清单。",
        "nurse", (("summary", "找到出院小结"), ("medicines", "整理目前的用药清单")),
        "先从已有的出院小结和用药记录开始。缺少材料时，可以记下缺哪份，再问护士怎么取得。",
        "visit-papers",
    ),
    Step(
        "prepare-questions", "把复诊想问的事写下来",
        "复诊前请记下自己想问的问题，可带到诊室逐项核对。",
        "doctor", (("questions", "写下最想确认的问题"),),
        "先写最想问的一句话。也可以带去复诊，当面确认对自己有影响的安排。",
        "visit",
    ),
)
STEP_BY_ID = {step.id: step for step in STEPS}


class ReplySource(TypedDict):
    id: str
    author: str
    at: str
    message: str


class CareEvent(TypedDict):
    version: int
    action: str
    actor: str
    detail: str
    occurred_at: str
    answer_author: NotRequired[str]
    reply_source: NotRequired[ReplySource]
    transfer: NotRequired[dict[str, str]]


def project(step: Step, events: list[CareEvent], today: date) -> dict[str, object]:
    checked: set[str] = set()
    status = "open"
    later = ""
    for event in events:
        action, detail = event["action"], event["detail"]
        if action == "check":
            checked.add(detail)
        elif action == "uncheck":
            checked.discard(detail)
        elif action == "later":
            later = detail
            status = "later" if detail > today.isoformat() else "open"
        elif action == "ask":
            status, later = "waiting", ""
        elif action == "answer":
            status = "returned"
        elif action == "finish":
            status, later = "done", ""
        elif action in {"resume", "withdraw"}:
            status, later = "open", ""
    return {
        "id": step.id, "title": step.title, "instruction": step.instruction,
        "source": "林宁的出院说明 · 合成示例", "plan_version": PLAN_VERSION,
        "recipient": step.recipient, "support": step.support, "resource": step.resource,
        "checklist": [{"id": key, "label": label, "checked": key in checked} for key, label in step.checklist],
        "status": status, "review_on": later,
        "version": events[-1]["version"] if events else 0, "events": events,
    }


def shared_progress(events: list[CareEvent]) -> tuple[str, list[dict[str, object]]]:
    """Only the current or previous explicitly shared exchanges cross the role boundary."""
    status = "closed"
    shared = []
    states = {"ask": "waiting", "answer": "returned", "withdraw": "closed", "finish": "done"}
    for event in events:
        action = event["action"]
        if action in {"ask", "answer", "withdraw"} or (action == "finish" and status == "returned"):
            item: dict[str, object] = {
                "action": action, "actor": event["actor"], "detail": event["detail"],
                "occurred_at": event["occurred_at"],
            }
            if "answer_author" in event:
                item["answer_author"] = event["answer_author"]
            if "reply_source" in event:
                item["reply_source"] = event["reply_source"]
            if "transfer" in event:
                item["transfer"] = event["transfer"]
            shared.append(item)
            status = states[action]
    return status, shared
