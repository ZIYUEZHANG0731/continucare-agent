import json
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from continucare_v2.harness import CareHarness, EvidenceContext
from continucare_v2.knowledge import RELEASE, load_release
from continucare_v2.wiki import WIKI

# Byte-for-byte copy of the published pack at Git 00a72f9.
OLD_PACK = Path(__file__).with_name("fixtures") / "followup_education_2026.12.4.json"
REVISION_DAY = date(2026, 12, 3)
CKD_OLD_DIGEST = "8095edf497179bc0eb1d301c9582d49982cef602d99a67b26652c1d42e2ced88"
MEDICATION_LIST_DIGEST = "2f46ac29fa5095a6e7f4b829ff82fb74dd526d81a54466b2f1fd64cd6b102d47"


def test_revised_sources_use_original_headings_and_clearly_label_record_fields():
    assert RELEASE.wiki.status == "ready"
    assert RELEASE.get("discharge").section == "Your Discharge Checklist"
    for card_id, location in (
        ("care-contact", "right column"), ("pending-results", "pending test results"),
        ("appointment", "followup appointments"), ("medication-questions", "middle column"),
    ):
        card = RELEASE.get(card_id)
        assert card.source_title == "Be Prepared To Go Home Checklist (IDEAL Tool 2a)"
        assert "PDF p. 2" in card.section and location in card.section

    glucose = RELEASE.get("home-glucose-recording").summary
    source, recording = glucose.split("填随访记录时", 1)
    assert "实测时间" in source and "小数位" not in source and "小数位" in recording
    oxygen = RELEASE.get("home-oxygen-recording").summary
    source, recording = oxygen.split("成人填写随访记录时", 1)
    assert "PR 是每分钟脉搏次数" in source
    assert "吸氧" not in source and "测量时间" in recording and "吸氧" in recording
    assert "儿童科普" in RELEASE.get("home-temperature-recording").summary


def test_ckd_recipient_minimum_age_is_enforced_when_given_a_numeric_age():
    card = RELEASE.get("ckd-followup")
    assert card.minimum_age == 18
    assert card.excludes("", ("age:17",)) and not card.excludes("", ("age:18",))
    for age in (17, 18):
        [answer] = CareHarness().inquire(
            f"我{age}岁，已经确诊慢性肾病，在家怎么记尿量？", current=REVISION_DAY, allow_model=False,
        )["answers"]
        assert [item["id"] for item in answer["citations"]] == ([card.id] if age == 18 else [])


def _version_parts(version):
    return tuple(int(part) for part in version.split("."))


@pytest.mark.parametrize(("version", "count"), [
    ("2026.11.5", 14), ("2026.11.6", 16), ("2026.11.7", 17), ("2026.11.8", 18),
    ("2026.11.9", 19), ("2026.12.1", 21), ("2026.12.2", 22), ("2026.12.3", 23), ("2026.12.4", 24),
])
def test_reconstructing_historical_releases_keeps_the_original_inventory_and_citation_digests(tmp_path, version, count):
    original = load_release(OLD_PACK)
    data = json.loads(OLD_PACK.read_text(encoding="utf-8"))
    data["release"] = version
    bound = _version_parts(version)
    data["cards"] = [entry for entry in data["cards"] if _version_parts(entry["version"]) <= bound]
    if version == "2026.11.5":
        for entry in data["cards"]:
            del entry["version"]
    path = tmp_path / "earlier-release.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    earlier = load_release(path)
    assert len(earlier.cards) == count
    assert {card.id: card.digest for card in earlier.cards} == {
        card.id: card.digest for card in original.cards if _version_parts(card.version) <= bound
    }


def test_revised_cards_only_become_citable_on_their_new_date():
    assert sha256(OLD_PACK.read_bytes()).hexdigest() == (
        "422a3bd114e37177b73ecabda62247127e0afdf36a4df3732cb7f75d975a73b0"
    )
    previous = load_release(OLD_PACK)
    assert previous.digest == "e1932eff477f14fe94b3f16a54749455e2cff18fb89f94a68f7236c591d23164"
    assert RELEASE.version == "2026.12.5"
    assert {card.id for card in previous.cards} == {card.id for card in RELEASE.cards}
    unchanged = {"visit", "medication-list", "symptom-log", "visit-papers", "telehealth-support"}
    old_day = REVISION_DAY - timedelta(days=1)
    for old in previous.cards:
        current = RELEASE.get(old.id)
        if old.id in unchanged:
            assert current == old
        else:
            assert current.digest != old.digest and current.version == RELEASE.version
            assert old.active(old_day) and not current.active(old_day)
            assert current.checked_on == REVISION_DAY and current.active(REVISION_DAY)
            assert current.review_by == old.review_by


def test_stale_digest_cannot_select_its_replacement():
    old_day = REVISION_DAY - timedelta(days=1)
    card = RELEASE.get("ckd-followup")
    previous = load_release(OLD_PACK, wiki_path=WIKI)
    assert previous.wiki.status == "release_mismatch"
    assert previous.get(card.id).digest == CKD_OLD_DIGEST != card.digest
    assert previous.get("medication-list").digest == RELEASE.get("medication-list").digest == MEDICATION_LIST_DIGEST

    old_context = EvidenceContext(card.id, CKD_OLD_DIGEST)
    question = "那要怎么记录？"
    [old] = CareHarness(previous).inquire(question, old_context, current=old_day, allow_model=False)["answers"]
    assert [item["digest"] for item in old["citations"]] == [CKD_OLD_DIGEST]
    [outdated] = CareHarness().inquire(question, old_context, current=REVISION_DAY, allow_model=False)["answers"]
    assert outdated["reason"] == "context_stale" and outdated["citations"] == []
    next_context = EvidenceContext(card.id, card.digest)
    [fresh] = CareHarness().inquire(question, next_context, current=REVISION_DAY, allow_model=False)["answers"]
    assert [item["digest"] for item in fresh["citations"]] == [card.digest]
