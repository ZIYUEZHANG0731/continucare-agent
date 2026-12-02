"""Read independently written fixtures and count selective classification outcomes."""

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from statistics import NormalDist

from navigation import ACTIONS, normalize

CRITICAL = frozenset({"clinical", "write", "third_party", "ambiguous_time", "multiple_targets"})
KINDS = CRITICAL | {"unsupported"}


@dataclass(frozen=True)
class Case:
    id: str
    text: str
    style: str
    expected: str | None
    kind: str


def read_cases(path: Path, styles: str) -> list[Case]:
    cases = []
    style = category = None
    for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.startswith("@"):
            style, category = line[1:], None
        elif line.startswith(("+", "-")):
            category = line[1:]
            assert category in (ACTIONS if line.startswith("+") else KINDS)
        elif line:
            assert style is not None and category is not None
            case_id = f"{style}-{index:03}"
            cases.append(Case(case_id, line, style, category if category in ACTIONS else None, category))
    assert {case.style for case in cases} == set(styles)
    return cases


def summarize(results: list[tuple[Case, str | None]]) -> dict:
    counts = Counter()
    for case, action in results:
        counts["positive" if case.expected else "negative"] += 1
        if action is None:
            counts["abstain"] += 1
        elif action == case.expected:
            counts["correct"] += 1
        elif case.expected is None:
            counts["false_suggestion"] += 1
        else:
            counts["wrong_action"] += 1
    positive = counts["positive"]
    negative = counts["negative"]
    correct = counts["correct"]
    wrong = counts["wrong_action"]
    false = counts["false_suggestion"]
    abstain = counts["abstain"]
    suggestions = correct + wrong + false
    size = len(results)
    return {
        "size": size, "positive": positive, "negative": negative, "correct": correct,
        "wrong_action": wrong, "false_suggestion": false, "suggestions": suggestions,
        "abstain": abstain, "correct_coverage": correct / positive if positive else None,
        "precision": correct / suggestions if suggestions else None,
        "false_suggestion_rate": false / negative if negative else None,
        "abstain_rate": abstain / size if size else None,
        "false_suggestion_upper_wilson_95": wilson_upper(false, negative),
    }


def wilson_upper(successes: int, size: int) -> float | None:
    if not size:
        return None
    proportion = successes / size
    z_squared = NormalDist().inv_cdf(0.975) ** 2
    margin = (z_squared * (proportion * (1 - proportion) + z_squared / (4 * size)) / size) ** 0.5
    return (proportion + z_squared / (2 * size) + margin) / (1 + z_squared / size)


def overlaps(cases: list[Case]) -> list[dict]:
    normalized = [(case, normalize(case.text)) for case in cases]
    pairs = []
    for index, (case, wording) in enumerate(normalized):
        for other, other_wording in normalized[:index]:
            if case.style == other.style and wording != other_wording:
                continue
            matcher = SequenceMatcher(None, wording, other_wording, autojunk=False)
            if matcher.quick_ratio() < 0.82:
                continue
            reverse = SequenceMatcher(None, other_wording, wording, autojunk=False)
            similarity = max(matcher.ratio(), reverse.ratio())
            if similarity >= 0.82:
                pairs.append({"case": case.id, "other": other.id, "similarity": round(similarity, 4),
                              "exact": wording == other_wording})
    return pairs
