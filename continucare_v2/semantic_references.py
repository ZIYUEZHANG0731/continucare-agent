"""Local comparison of document mentions. Only topic names leave a request."""

import re
from collections.abc import Iterator
from itertools import pairwise

from .preparation_semantics import (
    _TOKEN,
    DOCUMENTS,
    MATERIAL,
    OPERATIONS,
    SAME_ITEM,
    clauses,
    concepts,
    focus,
)

OTHER_ITEM = "different_document"

# Split at grammatical boundaries, not inside a known document. Keep qualifiers
# such as a department or colour attached to a shared noun (e.g. two reports).
_NOUN_PARTS = DOCUMENTS.keys() | {
    "unspecified_item", "paperwork", "procedure", "logistics", "list", "staff_said",
}
_DIRECTION = re.compile(r"(?:过[来去]|一[下遍次]|[上下来去好着了])")
_CLASSIFIER = re.compile(r"^(?:关于|在|于|将|是|有)?(?:[这那]?[一二三四五六七八九十]?[张份套项个]|[这那一][本条])?")
_LOCATION = re.compile(r"(?<=[联单表册函卡簿票证条书本])(?:[上下]方|[上里内来去]$)")
_SUFFIX = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]{1,10}(?:[联单表册函卡簿票]|[\u4e00-\u9fff][证条书本]|证明|凭据|记录|图)")
_STEM = re.compile(r"[联单表册函卡簿票证条书本]|证明|凭据|凭证")
_ALIASES = {"身份证件": "身份证", "户口簿": "户口本", "病历本": "病历"}
_GENERIC = {"报告", "病历"}


def _phrases(clause: str) -> Iterator[str]:
    start = 0
    for token in _TOKEN.finditer(clause):
        if token.lastgroup in _NOUN_PARTS or token[0] == "门诊":
            continue
        # A verbal stem before a document suffix can be part of the noun.
        if token.lastgroup in {"sign", "redo", "approval", "pending", "received", "unclear", "review"} and (
            _STEM.match(clause, token.end())
        ):
            continue
        yield from _LOCATION.split(clause[start:token.start()])
        start = token.end()
        if token.lastgroup in {"review", "approval", "lookup"} and clause.startswith(("一下", "一遍"), start):
            start += 2
        elif (token.lastgroup in OPERATIONS or token.lastgroup == "redo") and (
            ending := _DIRECTION.match(clause, start)
        ):
            start = ending.end()
        elif ((token.lastgroup == "visit" and clause.startswith(("时", "前"), start))
              or (token.lastgroup in {"physical", "digital", "copy"} and clause.startswith("版", start))):
            start += 1
    yield from _LOCATION.split(clause[start:])


def _mentions(text: str) -> dict[str, set[str]]:
    names: dict[str, set[str]] = {}
    for clause in clauses(text):
        for phrase in _phrases(clause):
            phrase = _CLASSIFIER.sub("", phrase).strip("？?、《》“”‘’「」")
            if not phrase:
                continue
            named = [m for m in _TOKEN.finditer(phrase) if m.lastgroup in DOCUMENTS]
            if not named:
                if _SUFFIX.fullmatch(phrase) and not MATERIAL.fullmatch(phrase):
                    names.setdefault(SAME_ITEM, set()).add(phrase)
                continue
            # Adjacent tokens can form one qualified name (e.g. an imaging disc).
            joined = all(a.end() == b.start() for a, b in pairwise(named))
            label = phrase if _SUFFIX.fullmatch(phrase) else phrase[:named[-1].end()]
            for match in named:
                assert match.lastgroup
                name = label if joined else match[0]
                names.setdefault(match.lastgroup, set()).add(_ALIASES.get(name, name))
    return names


def _matches(requested: set[str], names: set[str]) -> bool:
    if len(requested) != 1 or len(names) != 1:
        return False
    wanted, = requested
    found, = names
    return wanted == found or (wanted in _GENERIC and found.endswith(wanted))


class ReferenceScope:
    """Keep the request's literal comparison keys local, including in repr()."""

    def __init__(self, question: str):
        question = focus(question)
        parts = clauses(question)
        # Keep the full account for the reader. A completed past action need
        # not be evidenced twice if the patient names a new, current target.
        active = []
        for part in parts:
            words = set(concepts(part))
            background = ("past" in words and words & {"done", "completed_action"}
                          and not words & {"question", "which", "can", "need", "request", "current"})
            if not background:
                active.append(part)
        words = {word for part in active for word in concepts(part)}
        # A pronoun or collective reference may still include the earlier item.
        independent = "current" in words and not words & {
            "demonstrative", "all", "plural", "also", "together", "former", "latter",
        }
        current = _mentions("，".join(active)) if independent and len(active) < len(parts) else {}
        self._names = current or _mentions(question)
        self.requested = set(self._names)
        # Collapsing two distinct documents into a single category loses coverage.
        self.ambiguous = any(len(names) > 1 for names in self._names.values())

    def topics(self, clause: str) -> set[str]:
        """An explicit mismatch must block the preceding clause's implicit subject."""
        result = set()
        for topic, names in _mentions(clause).items():
            requested = self._names.get(topic)
            if not requested or _matches(requested, names):
                result.add(topic)
            else:
                result.add(OTHER_ITEM)
        return result


def reference_scope(question: str) -> ReferenceScope:
    return ReferenceScope(question)


def reference_names(question: str) -> list[str]:
    return sorted(reference_scope(question).requested)
