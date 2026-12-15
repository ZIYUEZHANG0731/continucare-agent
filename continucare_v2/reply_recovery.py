"""A single read-only follow-up for an unresolved signed-reply lookup."""

from threading import BoundedSemaphore

from .handoff_review import Planner
from .model_choice import choose
from .preparation_semantics import DOCUMENTS, OPERATIONS
from .reply_binding import requested_clauses
from .semantic_references import OTHER_ITEM, SAME_ITEM

NEXT = """Choose a next step after two current signed replies did not answer a patient's
visit paperwork question. An earlier page exists for this same signed plan version.
Return only JSON {"action":"earlier"|"document"|"task"|"finish"}.
Read the question in order. requested lists locally resolved document identities.
First compare the patient's intended operation with what the replies actually direct.
"full" only means the item was named. Even a definite instruction (signal "bring") can concern
a different operation. In that case choose earlier to look for the still unanswered operation,
unless the new instruction replaces or limits what is required. The original question stays in force.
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


def missing_action(check: dict, evidence: dict) -> tuple[str, str] | None:
    """Identify a different task on the right document. This can only request a lookup."""
    if (check.get("mode") != "model" or check.get("reason") not in {"no_answer", "needs_check"}
            or check.get("status") not in {"unsupported", "uncertain"}):
        return None
    return different_task(evidence)


def different_task(evidence: dict) -> tuple[str, str] | None:
    """A narrow discrepancy for model review, never a verdict."""
    if (evidence.get("intent") != "requirements" or evidence.get("document_match") != "full"
            or len(evidence["requested"]) != 1):
        return None
    subject, = evidence["requested"]
    query = {word for part in requested_clauses(evidence["question"]) for word in part}
    actions = {OPERATIONS[word] for word in query if word in OPERATIONS}
    if (subject not in DOCUMENTS and subject != SAME_ITEM) or len(actions) != 1 or query & {
        "approval", "received", "accepted", "responsible", "other_person", "by", "or", "condition", "pending",
    }:
        return None
    action, = actions
    different = False
    for reply in evidence["replies"]:
        if blocks_earlier(reply):
            return None
        for row in reply:
            words = set(row["concepts"])
            if (words & {"not", "none_needed", "instead", "only", "contrast", "sufficient", "or"}
                    or set(row["signals"]) & {"waive", "past", "invalid"}):
                return None
            if subject not in row["topics"]:
                continue
            supplied = {OPERATIONS[word] for word in words if word in OPERATIONS}
            if (not supplied or action in supplied or row["topics"] != [subject]
                    or "bring" not in row["signals"] or set(row["signals"]) & {"complete", "missing", "ack"}):
                return None
            different = True
    return (subject, action) if different else None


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
