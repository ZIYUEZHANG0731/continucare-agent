from dataclasses import replace
from datetime import timedelta

import pytest

from continucare_v2.harness import CareHarness
from continucare_v2.knowledge import PACK, RELEASE, load_release
from continucare_v2.wiki import WIKI

# A supported question whose topic is expressed by the Markdown index.
SLEEVE = "家里用袖带量过了，这两次的数字该怎么抄？"


def first(engine, question, **kwargs):
    answer, = engine.inquire(question, **kwargs)["answers"]
    return answer


def test_wiki_lookup_returns_the_released_passage_and_records_its_origin():
    assert RELEASE.wiki.status == "ready" and len(RELEASE.wiki.topics) == len(RELEASE.cards) == 24
    result = CareHarness().inquire(SLEEVE)
    assert result["wiki_status"] == "ready" and result["wiki_digest"] == RELEASE.wiki.digest
    answer, = result["answers"]
    card = RELEASE.get("home-bp-recording")
    assert card and answer["reason"] == "wiki_match" and answer["citations"] == [card.public()]
    for day in (card.checked_on - timedelta(days=1), card.review_by + timedelta(days=1)):
        denied = first(CareHarness(), SLEEVE, current=day)
        assert denied["citations"] == [] and denied["reason"] == "review_due"


@pytest.mark.parametrize("damage", ["missing", "release", "digest", "link", "section", "duplicate", "incomplete"])
def test_unusable_wiki_leaves_the_core_release_available(tmp_path, damage):
    path = tmp_path / "index.md"
    source = WIKI.read_text()
    row = next(line for line in source.splitlines() if "`home-bp-recording`" in line)
    if damage != "missing":
        changed = {
            "release": source.replace(RELEASE.version, "2000.1.1", 1),
            "digest": source.replace(RELEASE.digest, "0" * 64),
            "link": source.replace(row, row.replace("https://", "http://")),
            "section": source.replace(row, row.replace(f"| {RELEASE.get('home-bp-recording').section} |", "| 其他章节 |")),
            "duplicate": source + row + "\n",
            "incomplete": source.replace(row, ""),
        }[damage]
        assert changed != source
        path.write_text(changed)
    release = load_release(PACK, wiki_path=path)
    assert release.wiki.status == (
        "unavailable" if damage == "missing" else "release_mismatch" if damage in {"release", "digest"} else "invalid"
    )
    engine = CareHarness(release)
    assert not first(engine, SLEEVE)["citations"]
    assert first(engine, "用药清单怎么准备？")["citations"][0]["id"] == "medication-list"


def test_ambiguous_wiki_lookup_does_not_break_ties_using_document_order():
    pressure = next(topic for topic in RELEASE.wiki.topics if topic.card_id == "home-bp-recording")
    topics = tuple(
        replace(pressure, card_id=t.card_id) if t.card_id == "home-glucose-recording" else t
        for t in RELEASE.wiki.topics
    )
    release = replace(RELEASE, wiki=replace(RELEASE.wiki, topics=topics))
    question = "用袖带测完，记录时填哪几栏？"
    assert not first(CareHarness(release), question)["citations"]


@pytest.mark.parametrize(("question", "route"), [
    ("给十岁孩子用袖带量过了，填哪几栏？", "unsupported"),
    ("我爸的血压量好了，填哪几栏？这个读数高不高？", "care"),
    ("医院给了病案室电话，你查查我的病历复印好了没有？", "unsupported"),
    ("我爸刚才突然吐字不清，今天的复诊材料怎么收拾？", "urgent"),
])
def test_scope_and_urgent_routing_precede_public_citations(question, route):
    answers = CareHarness().inquire(question)["answers"]
    assert any(answer["decision"] == route and not answer["citations"] for answer in answers)
