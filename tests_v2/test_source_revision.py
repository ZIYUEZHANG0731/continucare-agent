import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from continucare_v2.harness import CareHarness, EvidenceContext
from continucare_v2.knowledge import PACK, RELEASE, load_release
from continucare_v2.wiki import WIKI

HISTORICAL = json.loads((Path(__file__).with_name("fixtures") / "followup_education_2026.12.4_manifest.json").read_text())
REVISION_DAY = date(2026, 12, 3)
CKD_OLD_DIGEST = "8095edf497179bc0eb1d301c9582d49982cef602d99a67b26652c1d42e2ced88"
MEDICATION_LIST_DIGEST = "2f46ac29fa5095a6e7f4b829ff82fb74dd526d81a54466b2f1fd64cd6b102d47"


def test_revised_sources_use_original_headings_and_clearly_label_record_fields():
    assert RELEASE.wiki.status == "ready"
    assert RELEASE.get("discharge").section == "PDF pp. 2–3 and 5 · Action items and My appointments"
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
    assert "吸氧" not in source and "实测时间" in recording and "吸氧" in recording
    temperature = RELEASE.get("home-temperature-recording")
    assert "实际测量部位" in temperature.summary
    assert "本项目的记录字段" in temperature.credit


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
def test_legacy_inventory_and_implicit_card_versions_with_synthetic_material(tmp_path, version, count):
    bound = _version_parts(version)
    entries = [entry for entry in HISTORICAL["cards"] if _version_parts(entry["version"]) <= bound]
    assert len(entries) == count
    # The loader still needs to read editions whose cards inherited the pack version.
    # Exercise those layouts using locally authored material and no retired text.
    sample = json.loads(PACK.read_text())["cards"][0]
    cards = [{**sample, "id": entry["id"], "version": entry["version"], "source": "synthetic", "related": [],
              "title": "合成核对事项", "summary": "合成流程中的记录提示。"} for entry in entries]
    release = {"release": version, "checked_on": "2026-11-29", "review_by": "2027-11-27", "cards": cards,
               "sources": {"synthetic": {"publisher": "合成演练", "title": "合成说明", "url": "https://www.fda.gov/"}}}
    path = tmp_path / "earlier-release.json"
    path.write_text(json.dumps(release, ensure_ascii=False))
    explicit = load_release(path)
    assert {card.id: card.version for card in explicit.cards} == {item["id"]: item["version"] for item in entries}
    for card in cards:
        if card["version"] == version:
            del card["version"]
    path.write_text(json.dumps(release, ensure_ascii=False))
    inherited = load_release(path, wiki_path=WIKI)
    assert inherited.wiki.status == "release_mismatch"
    assert {card.id: card.digest for card in inherited.cards} == {card.id: card.digest for card in explicit.cards}


def test_revised_cards_only_become_citable_on_their_new_date():
    assert HISTORICAL["pack_sha256"] == "422a3bd114e37177b73ecabda62247127e0afdf36a4df3732cb7f75d975a73b0"
    assert HISTORICAL["release_digest"] == "e1932eff477f14fe94b3f16a54749455e2cff18fb89f94a68f7236c591d23164"
    assert RELEASE.version == "2026.12.7"
    assert {card["id"] for card in HISTORICAL["cards"]} == {card.id for card in RELEASE.cards}
    unchanged = {"medication-list", "visit-papers", "telehealth-support"}
    replacements = {
        "2026.12.6": {"visit", "symptom-log", "discharge"},
        "2026.12.7": {"home-glucose-recording", "home-temperature-recording", "home-peak-flow-recording",
                      "home-oxygen-recording", "wound-observation-recording", "heart-failure-weight"},
    }
    old_day = REVISION_DAY - timedelta(days=1)
    for old in HISTORICAL["cards"]:
        current = RELEASE.get(old["id"])
        if old["id"] in unchanged:
            assert (current.digest, current.version) == (old["digest"], old["version"])
        else:
            edition = next((version for version, cards in replacements.items() if old["id"] in cards), "2026.12.5")
            assert current.digest != old["digest"] and current.version == edition
            assert not current.active(old_day)
            assert current.checked_on == REVISION_DAY and current.active(REVISION_DAY)
            assert current.review_by.isoformat() == old["review_by"]


def test_stale_digest_cannot_select_its_replacement():
    card = RELEASE.get("ckd-followup")
    fingerprints = {row["id"]: row["digest"] for row in HISTORICAL["cards"]}
    assert fingerprints[card.id] == CKD_OLD_DIGEST != card.digest
    assert fingerprints["medication-list"] == RELEASE.get("medication-list").digest == MEDICATION_LIST_DIGEST
    old_context = EvidenceContext(card.id, CKD_OLD_DIGEST)
    question = "那要怎么记录？"
    [outdated] = CareHarness().inquire(question, old_context, current=REVISION_DAY, allow_model=False)["answers"]
    assert outdated["reason"] == "context_stale" and outdated["citations"] == []
    next_context = EvidenceContext(card.id, card.digest)
    [fresh] = CareHarness().inquire(question, next_context, current=REVISION_DAY, allow_model=False)["answers"]
    assert [item["digest"] for item in fresh["citations"]] == [card.digest]


def test_rolled_back_catalog_cannot_send_retired_encyclopedia_content_to_organizer():
    from dataclasses import replace

    class UnexpectedOrganizer:
        name = "synthetic-test-organizer"

        def organize(self, *_args, **_kwargs):
            pytest.fail("Retired material reached the organizer")

    active = RELEASE.get("visit")
    retired = replace(active, summary="合成的退役摘要占位符", version="2026.11.5", digest="0" * 64,
                      url="https://medlineplus.gov/ency/patientinstructions/000860.htm")
    rollback = CareHarness(replace(RELEASE, cards=(retired,)), dialogue=UnexpectedOrganizer())
    result = rollback.inquire("复诊前要准备什么？", current=REVISION_DAY)
    assert result["answers"][0]["citations"] == []
    result = rollback.inquire("那要怎么准备？", EvidenceContext(retired.id, retired.digest), current=REVISION_DAY)
    assert result["answers"][0]["reason"] == "context_stale"
