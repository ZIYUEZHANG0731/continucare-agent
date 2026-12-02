"""Versioned local patient-education passages. No network access on load or search."""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .education_language import spoken_topics
from .wiki import NO_WIKI, WIKI, TopicIndex, read_index

URGENT_URL = "https://www.beijing.gov.cn/fuwu/bmfw/sy/jrts/202607/t20260713_4759730.html"
URGENT_NOTICE = "如果你或身边的人正在经历突发严重不适，请立即联系当地急救服务（中国大陆 120）。随访留言不会实时监看。"

PACK = Path(__file__).with_name("data") / "followup_education.json"
VISIT_TERMS = ("复诊", "回诊", "随访", "医院", "门诊", "就诊", "复查", "医生", "出院")
CHINESE_AGE_DIGITS = "零一二三四五六七八九"
AGE = re.compile(r"(?<![0-9零一二两三四五六七八九十])([0-9]{1,3}|[零一二两三四五六七八九十]{1,3})(?:周)?岁")
SCHOOL_AGE = r"(?:还在|正在|刚|明年才|下学期才)?(?:读|上|念|升)?(?:幼儿园|小学|初中|初[一二三]|高[一二])(?:[一二三四五六1-6]年级|[大小中]班)?(?:才?毕业)?"
CHILD_RELATION = r"(?:小孩|孩子|小朋友|女儿|儿子|外孙女?|孙子|孙女|侄[子女]|外甥女?|表[弟妹]|闺女|娃)"
RELATED_PERSON = re.compile(rf"的?{CHILD_RELATION}")
SCHOOL_PERSON = re.compile(rf"{SCHOOL_AGE}的?{CHILD_RELATION}")
SCHOOL_STUDENT = re.compile(r"(?:小学|初中|初[一二三]|高[一二])生")
YOUNG_HELPER = re.compile(
    r"(?:只是|就是|在|只是在|今天)?(?:帮我|替我|代我|帮忙|负责|在旁边).{0,12}"
    r"(?:打字|敲字|键入|记|填|拿|念|读|看|操作|点|输入|拍|递|问|转述)"
)
DIRECT_YOUNG_RECIPIENT = re.compile(
    r"(?:给|替|为|换成|改成)(?:我(?:家|的)?|家里|一名|这个)?"
    rf"(?:儿童|宝宝|婴儿|小孩|孩子|小朋友|未成年|{SCHOOL_AGE})"
)
UNCLEAR_RECIPIENT = re.compile(r"(?:记不清|分不清|不知道|不确定|不清楚).{0,10}(?:谁的|哪位的|哪个人的)")
RECIPIENT_UNCLEAR = "recipient:unclear"
AGE_TAG = "age:"
SOURCE_HOSTS = {
    "medlineplus.gov", "www.ahrq.gov", "www.fda.gov", "telehealth.hhs.gov", "www.ezhou.gov.cn",
    "www.nhc.gov.cn", "www.cdc.gov", "wjw.changzhi.gov.cn", "wjw.beijing.gov.cn", "www.zhoukou.gov.cn",
    "www.pumch.cn", "www.btch.edu.cn", "www.nia.nih.gov", "www.nhlbi.nih.gov", "www.medicare.gov",
}

RETIRED_EDUCATION_URLS = {
    "https://wjw.beijing.gov.cn/bmfw_20143/jkzs/jksh/202211/t20221116_2860488.html",
    "https://wjw.beijing.gov.cn/bmfw_20143/jkzs/jksh/202609/t20260915_4864560.html",
    "https://wjw.beijing.gov.cn/bmfw_20143/jkzs/jksh/202611/t20261126_4958625.html",
    "https://www.btch.edu.cn/xxdt/mtbd/1c4086cc11e7461ba5d7c2d0e07b9fea.htm",
    "https://www.pumch.cn/detail/14051.html",
    "https://www.zhoukou.gov.cn/page_pc/zwgk/zdlygk/shgysy/jbylws/jkkp/article26aac295aee94bdebbee92e355b96e58.html",
}


def retired_education_source(url: str) -> bool:
    source = urlsplit(url)
    if source.hostname == "medlineplus.gov" and source.path.startswith("/ency/"):
        return True
    return source._replace(query="", fragment="").geturl() in RETIRED_EDUCATION_URLS


def historical_citation(card: dict[str, str]) -> dict[str, str]:
    if not retired_education_source(card["url"]):
        return card
    return {**{key: value for key, value in card.items() if key != "summary"}, "archived": "retired"}


def compact(text: str) -> str:
    """Ignore formatting and width without changing the stored original."""
    return re.sub(r"[^\w\u3400-\u9fff]", "", unicodedata.normalize("NFKC", text).casefold())


def _age_number(raw: str) -> int | None:
    if raw.isascii():
        return int(raw)
    value = raw.replace("两", "二")
    if "十" not in value:
        return CHINESE_AGE_DIGITS.index(value) if len(value) == 1 else None
    tens, _, ones = value.partition("十")
    if len(tens) > 1 or len(ones) > 1 or ones == "十":
        return None
    return (CHINESE_AGE_DIGITS.index(tens) if tens else 1) * 10 + (CHINESE_AGE_DIGITS.index(ones) if ones else 0)


def _recipient_facts(normalized: str) -> tuple[str, ...]:
    ages = []
    for mention in AGE.finditer(normalized):
        relation = RELATED_PERSON.match(normalized, mention.end())
        if relation and YOUNG_HELPER.match(normalized, relation.end()):
            continue
        number = _age_number(mention[1])
        if number is not None:
            ages.append(number)
    facts = [AGE_TAG + str(age) for age in ages]
    if UNCLEAR_RECIPIENT.search(normalized):
        facts.append(RECIPIENT_UNCLEAR)
    if (any(age < 18 for age in ages) or DIRECT_YOUNG_RECIPIENT.search(normalized)
            or any(not YOUNG_HELPER.match(normalized, person.end())
                   for pattern in (SCHOOL_PERSON, SCHOOL_STUDENT) for person in pattern.finditer(normalized))):
        facts.append("儿童")
    return tuple(facts)


def _digest(fields: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _strings(fields: dict[str, Any], required: tuple[str, ...]) -> None:
    if any(not isinstance(fields.get(key), str) or not fields[key].strip() for key in required):
        raise ValueError("Knowledge release has missing text fields")


@dataclass(frozen=True)
class Card:
    id: str
    title: str
    summary: str
    publisher: str
    source_title: str
    url: str
    terms: tuple[str, ...]
    keywords: tuple[str, ...]
    related: tuple[str, ...]
    weak_terms: tuple[str, ...]
    context_terms: tuple[str, ...]
    scope_groups: tuple[tuple[str, ...], ...]
    source_id: str
    section: str
    category: str
    version: str
    checked_on: date
    review_by: date
    digest: str
    excluded_phrases: tuple[str, ...] = ()
    minimum_age: int | None = None
    credit: str = ""
    reuse_policy: str = ""

    def active(self, today: date) -> bool:
        return not retired_education_source(self.url) and self.checked_on <= today <= self.review_by

    def recipient_unclear(self, scope: tuple[str, ...]) -> bool:
        return bool(RECIPIENT_UNCLEAR in scope and ("儿童" in self.excluded_phrases or self.minimum_age is not None))

    def excludes(self, normalized: str, scope: tuple[str, ...]) -> bool:
        if self.recipient_unclear(scope) or any(compact(term) in normalized or term in scope for term in self.excluded_phrases):
            return True
        return self.minimum_age is not None and any(
            fact.startswith(AGE_TAG) and int(fact[len(AGE_TAG):]) < self.minimum_age for fact in scope
        )

    def public(self) -> dict[str, str]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "publisher": self.publisher,
            "source_title": self.source_title,
            "url": self.url,
            "version": self.version,
            "category": self.category,
            "source_id": self.source_id,
            "section": self.section,
            "checked_on": self.checked_on.isoformat(),
            "review_by": self.review_by.isoformat(),
            "digest": self.digest,
            **({"credit": self.credit} if self.credit else {}),
            **({"reuse_policy": self.reuse_policy} if self.reuse_policy else {}),
        }


@dataclass(frozen=True)
class Release:
    version: str
    digest: str
    cards: tuple[Card, ...]
    wiki: TopicIndex = NO_WIKI

    def get(self, card_id: str) -> Card | None:
        return next((card for card in self.cards if card.id == card_id), None)

    def topic_context(self, preamble: str) -> tuple[str, ...]:
        terms = dict.fromkeys((*VISIT_TERMS, *(term for row in self.wiki.topics for term in row.terms), *(
            term for card in self.cards for term in card.excluded_phrases + (card.scope_groups[0] if card.scope_groups else ())
        )))
        normalized = compact(preamble)
        return tuple(dict.fromkeys((*_recipient_facts(normalized), *(term for term in terms if compact(term) in normalized))))


@dataclass(frozen=True)
class Candidate:
    card: Card
    signals: tuple[str, ...]
    score: int
    specific: bool = True
    from_wiki: bool = False


def load_release(path: Path = PACK, *, wiki_path: Path | None = None) -> Release:
    data = json.loads(path.read_text(encoding="utf-8"))
    _strings(data, ("release", "checked_on", "review_by"))
    checked_on = date.fromisoformat(data["checked_on"])
    review_by = date.fromisoformat(data["review_by"])
    if not re.fullmatch(r"\d{4}\.\d{1,2}\.\d+", data["release"]) or checked_on > review_by:
        raise ValueError("Invalid knowledge release dates or version")

    sources = data["sources"]
    for source in sources.values():
        _strings(source, ("title", "publisher", "url"))
        url = urlsplit(source["url"])
        if url.scheme != "https" or url.netloc not in SOURCE_HOSTS:
            raise ValueError("Unsupported knowledge source URL")
        _strings(source, tuple(key for key in ("credit", "reuse_policy") if key in source))
        if policy := source.get("reuse_policy"):
            parsed = urlsplit(policy)
            if parsed.scheme != "https" or parsed.netloc != url.netloc:
                raise ValueError("Unsupported knowledge reuse policy URL")

    cards = []
    ids = set()
    for entry in data["cards"]:
        _strings(entry, ("id", "title", "summary", "source", "section", "category"))
        edition = entry.get("version", data["release"])
        if not isinstance(edition, str) or not re.fullmatch(r"\d{4}\.\d{1,2}\.\d+", edition):
            raise ValueError("Invalid education card version")
        if entry["id"] in ids or not re.fullmatch(r"[a-z][a-z0-9-]{1,45}", entry["id"]):
            raise ValueError("Duplicate or invalid card ID")
        ids.add(entry["id"])
        dates = {key: entry.get(key, data[key]) for key in ("checked_on", "review_by")}
        _strings(dates, ("checked_on", "review_by"))
        card_checked = date.fromisoformat(dates["checked_on"])
        card_review = date.fromisoformat(dates["review_by"])
        if card_checked > card_review:
            raise ValueError("Invalid education card dates")
        for key in ("terms", "keywords", "related", "weak_terms", "context_terms"):
            values = entry[key]
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError("Malformed knowledge search metadata")
        if not entry["terms"] or not entry["keywords"] or entry["source"] not in sources:
            raise ValueError("An education card needs a source and search signals")
        if (set(entry["weak_terms"]) | set(entry["context_terms"])) - set(entry["terms"]):
            raise ValueError("Context and weak terms must be indexed phrases")
        groups = entry["scope_groups"]
        if not isinstance(groups, list) or (groups and (
            len(groups) != 2 or any(
                not isinstance(group, list) or not group or
                any(not isinstance(term, str) or not term.strip() for term in group)
                for group in groups
            )
        )):
            raise ValueError("A composed scope needs topic and request groups")
        excluded = entry.get("excluded_phrases", [])
        if not isinstance(excluded, list) or any(not isinstance(term, str) or not term.strip() for term in excluded):
            raise ValueError("Malformed knowledge exclusions")
        minimum_age = entry.get("minimum_age")
        if minimum_age is not None and (type(minimum_age) is not int or not 0 <= minimum_age <= 120):
            raise ValueError("Invalid knowledge audience age")
        source = sources[entry["source"]]
        cards.append(Card(
            id=entry["id"], title=entry["title"], summary=entry["summary"],
            publisher=source["publisher"], source_title=source["title"], url=source["url"],
            terms=tuple(entry["terms"]), keywords=tuple(entry["keywords"]),
            related=tuple(entry["related"]), weak_terms=tuple(entry["weak_terms"]),
            context_terms=tuple(entry["context_terms"]), scope_groups=tuple(tuple(group) for group in groups),
            source_id=entry["source"], section=entry["section"],
            credit=source.get("credit", ""), reuse_policy=source.get("reuse_policy", ""),
            category=entry["category"], version=edition, checked_on=card_checked,
            excluded_phrases=tuple(excluded), minimum_age=minimum_age, review_by=card_review, digest=_digest({
                "entry": {key: value for key, value in entry.items() if key not in {"version", *dates}},
                "source": source, **dates, "release": edition,
            }),
        ))
    if not cards or any(set(card.related) - ids for card in cards):
        raise ValueError("Knowledge release has dangling links or no cards")
    release = Release(data["release"], _digest(data), tuple(cards))
    if wiki_path is None and path == PACK:
        wiki_path = WIKI
    return replace(release, wiki=read_index(wiki_path, release)) if wiki_path is not None else release


RELEASE = load_release()
VERSION = RELEASE.version
CARDS = RELEASE.cards


def _scope_match(card: Card, question: str, context: tuple[str, ...]) -> tuple[str, ...]:
    if not card.scope_groups:
        return ()
    topics, requests = card.scope_groups
    topic = next((term for term in topics if compact(term) in question or term in context), None)
    # Speaking in one's own words can describe symptoms as well as repeat instructions.
    if card.id == "teach-back" and not any(
        term in question for term in ("复述", "再说", "说一遍", "重复", "理解", "听懂", "出院说明", "医嘱")
    ):
        requests = tuple(term for term in requests if term != "用自己的话")
    request = next((term for term in requests if compact(term) in question), None)
    return (topic, request) if topic and request else ()


def candidates(
    question: str, release: Release = RELEASE, *, context: tuple[str, ...] = (), spoken: bool = False,
) -> list[Candidate]:
    normalized = compact(question)
    found = []
    in_visit = any(term in normalized or term in context for term in VISIT_TERMS)
    audience = (*context, *_recipient_facts(normalized))
    for card in release.cards:
        if card.excludes(normalized, audience):
            continue
        phrases = tuple(
            term for term in card.terms
            if compact(term) in normalized and (term not in card.context_terms or in_visit)
        )
        words = tuple(word for word in card.keywords if compact(word) in normalized)
        title_match = compact(card.title) in normalized
        if title_match:
            phrases = (card.title, *phrases)
        composed = _scope_match(card, normalized, context)
        if not phrases and not composed:
            continue
        # Weak lexical overlap can rank an eligible card, but cannot create eligibility.
        phrase_score = 4 * max((len(compact(phrase)) for phrase in phrases), default=0)
        scope_score = 4 * sum(len(compact(term)) for term in composed)
        score = max(phrase_score, scope_score) + len(phrases) * 2 + len(words)
        specific = bool(composed) or any(term not in card.weak_terms for term in phrases)
        found.append(Candidate(card, (composed or phrases)[:3], score, specific))
    if spoken and (not found or all(not hit.specific or hit.card.id in {"care-contact", "discharge", "visit"} for hit in found)):
        topics = spoken_topics(normalized, context, release.wiki.topics)
        if len(topics) > 1:
            return []
        if topics:
            identifier, used_wiki = next(iter(topics.items()))
            card = release.get(identifier)
            if card is None or card.excludes(normalized, audience):
                return []
            return [Candidate(card, (card.title,), 1, from_wiki=used_wiki)]
    return sorted(found, key=lambda hit: -hit.score)
