"""A single read-only follow-up for an unresolved signed-reply lookup."""

from threading import BoundedSemaphore

from .handoff_review import Planner
from .model_choice import choose
from .semantic_references import OTHER_ITEM

NEXT = """Choose a next step after two current signed replies did not answer a patient's
visit paperwork question. An earlier page exists for this same signed plan version.
Return only JSON {"action":"earlier"|"document"|"task"|"finish"}.
Read the question in order. requested lists locally resolved document identities.
- earlier: a specific item and task are clear, but the replies address other matters.
  An earlier reply may contain the missing evidence. You are choosing a lookup, not an answer.
- document: only the patient can identify the item they mean.
- task: the patient needs to distinguish which action or outcome they want checked.
- finish: stop if more history cannot help or the care team needs to clarify its instructions.
Do not use earlier replies to overturn a more recent change, contradiction or pending decision.
Never assume a task has been completed."""


def blocks_earlier(reply: list[dict]) -> bool:
    """A later unresolved instruction can also be on the supplementary page."""
    for row in reply:
        flags = set(row["signals"])
        words = set(row["concepts"])
        if flags & {"conditional", "missing_context", "unclear"} or words & {"withdrawn", "condition", "pending"}:
            return True
        if "invalid" in flags and "ack" not in flags:
            return True
        if (not row["topics"] or "paperwork" in row["topics"]) and (
            words & {"not", "none_needed"} or flags & {"bring", "waive", "missing", "complete"}
        ):
            return True
    return False


def can_expand(check: dict, evidence: dict) -> bool:
    """An older page must not supersede a current answer or resolve conflicting guidance."""
    if (check.get("status") != "unsupported" or check.get("mode") != "model"
            or evidence.get("intent") not in ("requirements", "verification")
            or evidence.get("document_match") != "disjoint"):
        return False
    return not any(blocks_earlier(reply) for reply in evidence["replies"])


def failure_cause(check: dict, evidence: dict) -> str:
    """Diagnose only the observed gap. Matching a subject does not prove a reading error."""
    if check["status"] == "supported":
        return ""
    if check["mode"] == "fallback":
        return "unavailable"
    match = evidence.get("document_match")
    if check["mode"] == "model" and check["status"] == "unsupported" and match == "disjoint":
        # A failed local name comparison inside a document family also
        # produces "disjoint". It is not independent evidence of a bad lookup.
        if any(OTHER_ITEM in row["topics"] for reply in evidence["replies"] for row in reply):
            return "uncertain"
        return "source"
    if match == "full" and (check["status"] == "unsupported" or check["reason"] == "disagreement"):
        return "reading"
    return "uncertain"


async def recommend(reader: Planner, evidence: dict, slots: BoundedSemaphore, deadline: float) -> str:
    # Use exactly the same closed representation as the semantic review. An
    # unavailable model cannot authorize an expansion or invent a clarification.
    return await choose(reader, NEXT, evidence, ("earlier", "document", "task", "finish"),
                        key="action", slots=slots, deadline=deadline, timeout=2.5) or "finish"
