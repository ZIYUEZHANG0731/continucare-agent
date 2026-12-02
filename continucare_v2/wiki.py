"""Read the reviewed Markdown topic index for one patient-education release."""

import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .knowledge import Release

WIKI = Path(__file__).with_name("data") / "followup_wiki.md"
HEADER = "| 资料与原文 | 卡片 ID | 原文定位 | 主题说法 | 想了解什么 |"
SEPARATOR = "|---|---|---|---|---|"


@dataclass(frozen=True)
class Topic:
    card_id: str
    group: str
    terms: tuple[str, ...]
    requests: tuple[str, ...]


@dataclass(frozen=True)
class TopicIndex:
    status: str
    digest: str = ""
    topics: tuple[Topic, ...] = ()


NO_WIKI = TopicIndex("not_configured")


def _phrases(cell: str) -> tuple[str, ...]:
    if cell == "—":
        return ()
    phrases = tuple(cell.casefold().split("、"))
    if len(set(phrases)) != len(phrases) or not all(re.fullmatch(r"[\w\u3400-\u9fff]{2,30}", p) for p in phrases):
        raise ValueError("Invalid Wiki phrase")
    return phrases


def read_index(path: Path, release: 'Release') -> TopicIndex:
    try:
        raw = path.read_bytes()
    except OSError:
        return TopicIndex("unavailable")
    digest = sha256(raw).hexdigest()
    try:
        lines = raw.decode("utf-8").splitlines()
        bindings = [line for line in lines if line.startswith("资料版本 ")]
        if bindings != [f"资料版本 `{release.version}` · SHA-256 `{release.digest}`"]:
            return TopicIndex("release_mismatch", digest)
        topics: dict[str, Topic] = {}
        group = ""
        for row in lines:
            if row.startswith("## "):
                group = row[3:].strip()
                continue
            if not row.startswith("|") or row in (HEADER, SEPARATOR):
                continue
            if not group or not row.endswith("|"):
                raise ValueError("Incomplete Wiki row")
            source, identifier, section, terms, requests = (cell.strip() for cell in row[1:-1].split("|"))
            card = release.get(identifier.removeprefix("`").removesuffix("`"))
            if (card is None or identifier != f"`{card.id}`" or card.id in topics or section != card.section
                    or source != f"[{card.title}]({card.url})"):
                raise ValueError("Wiki source does not match release")
            topic = Topic(card.id, group, _phrases(terms), _phrases(requests))
            if bool(topic.terms) != bool(topic.requests):
                raise ValueError("Wiki lookup requires topic and intent")
            topics[card.id] = topic
        if set(topics) != {card.id for card in release.cards}:
            raise ValueError("Wiki does not cover the release")
    except ValueError:
        return TopicIndex("invalid", digest)
    return TopicIndex("ready", digest, tuple(topics.values()))
