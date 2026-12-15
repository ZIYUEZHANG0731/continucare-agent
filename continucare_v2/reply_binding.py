"""Induce a narrowly scoped subject link from labeled, synthetic resolution errors."""

import re
from collections.abc import Iterable
from itertools import product
from typing import NamedTuple

from .handoff_review import Planner
from .preparation_semantics import _TOKEN, DOCUMENTS, OPERATIONS, clauses, concepts
from .semantic_references import _mentions

COMPARE = """
材料相同只是前提。逐句比较患者要办的动作和医生实际说的动作。
waive 与 none_needed 仅免除了它们所在短句的动作，绝不等于其他动作也免除。
若要求动作与被免除的动作不同，哪怕是同一份文件，返回 unsupported。
动作编码 carry 携带、supply 提交、upload 上传、capture 拍摄、sign 签字、fill 填写、print 打印。redo 表示重复，保留它后面的具体动作。"""

_VALUES = (("waive", "bring"), ("repeat", "once"), ("form", "plain"))
_FORMS = {"digital", "physical", "original", "copy"}
_BLOCK = {"condition", "withdrawn", "other_person", "pending", "unclear", "question", "past", "not",
          "or", "also", "instead", "forward", "staff", "responsible", "by", "for_someone",
          "part", "range", "extent", "contrast", "plural", "edit", "reminder"}


class Example(NamedTuple):
    subject: str
    operation: str
    features: tuple[str, str, str]
    gain: bool


class Link(NamedTuple):
    position: int
    subject: str
    operation: str
    features: tuple[str, str, str]
    forms: list[str]


def matches(pattern: list[str], features: tuple[str, str, str]) -> bool:
    return all(a == "*" or a == b for a, b in zip(pattern, features, strict=True))


def induce(examples: Iterable[Example]) -> list[list[str]]:
    """Generalize only across observed variation. A conflicting label vetoes a generalization."""
    samples = set(examples)
    rules = []
    for signal, repeat, form in product(_VALUES[0], (*_VALUES[1], "*"), (*_VALUES[2], "*")):
        rule = [signal, repeat, form]
        group = [s for s in samples if matches(rule, s.features)]
        if (len({s.subject for s in group}) < 2 or len({s.operation for s in group}) < 2
                or not all(s.gain for s in group)):
            continue
        if all(value != "*" or len({s.features[i] for s in group}) > 1 for i, value in enumerate(rule)):
            rules.append(rule)
    # Prefer broad supported patterns. Never infer a wildcard by filling in
    # unseen combinations of repeat and format.
    kept: list[list[str]] = []
    for rule in sorted(rules, key=lambda r: (-r.count("*"), r)):
        cells = [cell for cell in product(*_VALUES) if matches(rule, cell)]
        if all(any(s.features == cell for s in samples) for cell in cells) and not any(
            all(matches(other, cell) for cell in cells) for other in kept
        ):
            kept.append(rule)
    return kept


def requested_clauses(question: list[list[str]]) -> list[list[str]]:
    """Keep past actions for the reader, but do not demand that a new named task prove them."""
    if not question or not set(question[-1]) & DOCUMENTS.keys() or not set(question[-1]) & OPERATIONS.keys():
        return question
    background = OPERATIONS.keys() | {"mine", "past", "digital", "unknown", "done", "completed_action"}
    active = []
    for part in question[:-1]:
        words = set(part)
        if words <= background and words & {"done", "completed_action"} and words & OPERATIONS.keys():
            continue
        active.append(part)
    return [*active, question[-1]]


def asks_to_repeat(question: list[list[str]]) -> bool:
    """An earlier submission can describe the document in an outcome question."""
    if any(set(part) & {"received", "approval", "accepted", "checkmark", "part", "which", "gap",
                        "range", "extent", "ready", "responsible", "instead", "condition"} for part in question):
        return False
    # A previous instruction followed by an outcome question is context.
    # Only the final clause can introduce this narrow exception.
    part = question[-1] if question else []
    if set(part) & {"past", "tell", "staff_said", "acknowledge", "lookup"}:
        return False
    return any(word in {"redo", "then"} and set(part[:i]) & {"need", "question", "none_needed"}
               and set(part[i+1:]) & OPERATIONS.keys()
               and not set(part[i+1:]) & {"modifier", "past", "done"}
               for i, word in enumerate(part))


def _anchor(text: str, subject: str, *, past: bool) -> bool:
    """Allow a neutral introduction or receipt around one locally verified name."""
    names = _mentions(text).get(subject, set())
    if len(names) != 1:
        return False
    name, = names
    before, found, after = text.partition(name)
    if not found:
        return False
    frame = {"mine", "addressee", "modifier", "visit", "current", "review", "tell", "done",
             "received", "completed_action"}
    # Strip only singular determiners immediately before a verified name.
    # A page number, another person or a group cannot extend the subject.
    before = re.sub(r"[这那]一?[份张本个]$", "", before)
    if past:
        # The past action must modify this exact name, not a previous instruction.
        relative = concepts(before)
        if relative[:1] == ["addressee"]:
            relative = relative[1:]
        return (not after and len(relative) == 3 and relative[0] == "past" and relative[1] in OPERATIONS
                and relative[2] == "modifier" and not _TOKEN.sub("", before))
    # A completed acknowledgement after a document is not a second directive.
    if re.fullmatch(r"我?已(?:经)?(?:看过|收好|留存|登记过|核对过)了?", after):
        after = ""
    for part in (before.removeprefix("关于"), after.removesuffix("清晰")):
        if set(concepts(part)) - frame - _FORMS or _TOKEN.sub("", part).strip("们是"):
            return False
    return True


def candidate(view: dict, items: list[dict]) -> Link | None:
    """Find one unambiguous two-clause relation. Never join separate signed messages."""
    if view.get("document_match") != "full" or len(view["requested"]) != 1:
        return None
    if view["intent"] not in ("requirements", "verification") or not asks_to_repeat(view["question"]):
        return None
    subject, = view["requested"]
    query = {w for part in requested_clauses(view["question"]) for w in part}
    # A single inferred link cannot prove another coordinated task. Its
    # verb may be missing from the closed projection.
    if query & {"approval", "accepted", "received", "other_person", "or", "instead", "which", "condition",
                "conjunction", "also", "together", "sequence", "alternative"}:
        return None
    indices = [i for i, reply in enumerate(view["replies"]) if any(subject in r["topics"] for r in reply)]
    if len(indices) != 1:
        return None
    index, = indices
    reply = view["replies"][index]
    parts = clauses(items[index]["text"])
    if len(reply) != 2 or len(parts) != 2:
        return None
    anchor, action = reply
    if anchor["topics"] != [subject] or action["topics"] or set(anchor["signals"]) - {"current", "ack", "past"}:
        return None
    words = set(action["concepts"])
    context = set(anchor["concepts"])
    # Calendar references collapse to the same code. A time-qualified
    # waiver cannot safely acquire its subject across the clause boundary.
    if any(token.lastgroup == "current" and token[0] not in {"本次", "这回", "这趟", "这次"}
           for part in parts for token in _TOKEN.finditer(part)):
        return None
    past = "past" in anchor["signals"]
    if past:
        if not words.intersection({"visit", "current"}):
            return None
        context.discard("past")
    if not _anchor(parts[0], subject, past=past):
        return None
    if context & _BLOCK or words - (OPERATIONS.keys() | {
        "none_needed", "redo", "then", "request", "need", "completed_action", "direction", "sufficient",
        "current", "visit", "addressee",
    }):
        return None
    # The projection omits single unknown words. Never give an unrecognized
    # noun, condition or qualifier the previous clause's subject.
    directive = re.sub(r"(?:来|去)?(复诊|回诊|复查|就诊)时", r"\1", parts[1])
    if not re.fullmatch(r"(?:来|去|一遍|一次)?[了呀啊啦]?", _TOKEN.sub("", directive)):
        return None
    signals = set(action["signals"]) - {"current"}
    if signals not in ({"bring"}, {"waive"}):
        return None
    signal, = signals
    if signal == "waive" and "none_needed" not in words:
        return None
    verbs = words & OPERATIONS.keys()
    if len(verbs) != 1 or verbs != query & OPERATIONS.keys():
        return None
    operation, = verbs
    forms = context & _FORMS
    if words & _FORMS or len(forms) > 1 or (query & _FORMS and query & _FORMS != forms):
        return None
    repeat = "repeat" if words & {"redo", "then"} else "once"
    return Link(index, subject, operation, (signal, repeat, "form" if forms else "plain"), sorted(forms))


def linked(replies: list[list[dict]], link: Link) -> list[list[dict]]:
    """Local hypothesis only. Neither model observations nor originals are rewritten."""
    result = replies.copy()
    anchor, action = replies[link.position]
    result[link.position] = [anchor, {**action, "topics": [link.subject],
                                  "concepts": [*action["concepts"], *link.forms]}]
    return result


def comparison(view: dict) -> dict:
    """Extract existing action codes without adding any text or suggesting a verdict."""
    if (view.get("document_match") != "full" or len(view["requested"]) != 1
            or not asks_to_repeat(view["question"])):
        return {}
    subject, = view["requested"]
    if not any(len(reply) == 2 and reply[0]["topics"] == [subject] and not reply[1]["topics"]
               and "waive" in reply[1]["signals"] for reply in view["replies"]):
        return {}
    return action_codes(view)


def action_codes(view: dict) -> dict:
    """Project the operations for each original without joining distinct replies."""
    return {
        "requested_actions": [w for part in requested_clauses(view["question"]) for w in part if w in OPERATIONS],
        "reply_actions": [[w for row in reply if {"waive", "bring"}.intersection(row["signals"])
                           for w in row["concepts"] if w in OPERATIONS] for reply in view["replies"]],
    }


class BindingReview:
    """Attach a verified local policy to a reader. It cannot supply a verdict."""

    def __init__(self, reader: Planner, bindings: list[list[str]], *, compare: bool = False):
        self.compare = compare
        if not isinstance(bindings, list) or not 1 <= len(bindings) <= 8:
            raise ValueError("invalid binding rules")
        self.bindings = []
        for pattern in bindings:
            if (not isinstance(pattern, list) or len(pattern) != 3 or pattern in self.bindings
                    or pattern[0] not in _VALUES[0]
                    or any(not isinstance(v, str) or (v != "*" and v not in allowed)
                           for v, allowed in zip(pattern, _VALUES, strict=True))):
                raise ValueError("invalid binding rule")
            self.bindings.append(pattern.copy())
        self.approval = ""
        self.reader = reader

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        return self.reader.complete_json(prompt, observations, timeout=timeout)


def qualified(bindings: list[list[str]], result: dict) -> bool:
    """Require repeatable gains in both the model and the patient-facing answer."""
    fields = {"cases", "controls", "losses", "false_support", "unstable", "gains",
              "model_gains", "model_losses", "model_false_support"}
    if (not isinstance(result, dict) or result.keys() != fields | {"verified"}
            or any(type(result[k]) is not int or result[k] < 0 for k in fields)):
        return False
    verified = result["verified"]
    if not isinstance(verified, list) or not verified or len(verified) != len(bindings):
        return False
    for entry, pattern in zip(verified, bindings, strict=True):
        if (not isinstance(entry, dict) or set(entry) != {"pattern", "gains"}
                or entry["pattern"] != pattern or type(entry["gains"]) is not int or entry["gains"] < 2):
            return False
    return (sum(entry["gains"] for entry in verified) == result["gains"]
            and result["cases"] == 24 and result["controls"] == 12
            and 2 <= result["gains"] <= 12 and 2 <= result["model_gains"] <= 24
            and not any(result[k] for k in ("unstable", "losses", "false_support",
                                             "model_losses", "model_false_support")))
