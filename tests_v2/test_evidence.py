import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from continucare_v2.evaluate import CASES, evaluate
from continucare_v2.harness import CareHarness, EvidenceContext
from continucare_v2.knowledge import PACK, RELEASE, load_release
from continucare_v2.server import create_app
from continucare_v2.store import Store

ORIGIN = "http://127.0.0.1:8787"


def post(client, path, data):
    return client.post(path, json=data, headers={"Origin": ORIGIN})


def start(client):
    assert post(client, "/api/session", {}).status_code == 200


def ask(client, question, *, parent="", card="", request=None):
    return post(client, "/api/evidence", {
        "question": question, "parent": parent, "context_card": card,
        "request_id": request or uuid4().hex,
    })


def test_release_citations_reproduce_and_expiry_is_enforced(tmp_path):
    release = load_release()
    assert release.digest == RELEASE.digest
    assert len(release.cards) == 24
    assert len({card.digest for card in release.cards}) == len(release.cards)
    assert all(card.section for card in release.cards)
    card = release.get("medication-list")
    assert card
    context = EvidenceContext(card.id, card.digest)
    engine = CareHarness(release)
    future = card.review_by + timedelta(days=1)
    assert engine.inquire("药单怎么整理？", current=future)["answers"][0]["reason"] == "review_due"
    assert engine.inquire("那张要怎么准备？", context, current=future)["answers"][0]["reason"] == "context_stale"

    prior = json.loads(PACK.read_text())
    prior["release"] = "2026.11.5"
    prior["cards"] = [{key: value for key, value in entry.items() if key != "version"}
                      for entry in prior["cards"] if entry.get("version") == prior["release"]]
    old_pack = tmp_path / "prior-release.json"
    old_pack.write_text(json.dumps(prior), encoding="utf-8")
    old = load_release(old_pack)
    assert len(old.cards) == 14
    assert {card.id: card.digest for card in old.cards} == {
        card.id: card.digest for card in release.cards if card.version == old.version
    }
    previous = json.loads(PACK.read_text())
    previous["release"] = "2026.11.6"
    previous["cards"] = [entry for entry in previous["cards"] if entry.get("version") in {"2026.11.5", "2026.11.6"}]
    old_pack.write_text(json.dumps(previous), encoding="utf-8")
    old = load_release(old_pack)
    assert len(old.cards) == 16
    assert {card.id: card.digest for card in old.cards} == {
        card.id: card.digest for card in release.cards if card.version in {"2026.11.5", "2026.11.6"}
    }

    recent = json.loads(PACK.read_text())
    recent["release"] = "2026.11.7"
    recent["cards"] = [entry for entry in recent["cards"]
                       if entry.get("version") in {"2026.11.5", "2026.11.6", "2026.11.7"}]
    old_pack.write_text(json.dumps(recent), encoding="utf-8")
    old = load_release(old_pack)
    assert len(old.cards) == 17
    assert {card.id: card.digest for card in old.cards} == {
        card.id: card.digest for card in release.cards if card.version in {"2026.11.5", "2026.11.6", "2026.11.7"}
    }

    def version_parts(value):
        return tuple(int(part) for part in value.split("."))

    for version, count in (("2026.11.8", 18), ("2026.11.9", 19), ("2026.12.1", 21), ("2026.12.2", 22), ("2026.12.3", 23)):
        previous = json.loads(PACK.read_text())
        previous["release"] = version
        bound = version_parts(version)
        previous["cards"] = [entry for entry in previous["cards"] if version_parts(entry["version"]) <= bound]
        old_pack.write_text(json.dumps(previous), encoding="utf-8")
        old = load_release(old_pack)
        assert len(old.cards) == count
        assert {card.id: card.digest for card in old.cards} == {
            card.id: card.digest for card in release.cards if version_parts(card.version) <= bound
        }
    wound = release.get("wound-observation-recording")
    assert wound and wound.checked_on.isoformat() == "2026-11-30"
    assert not wound.active(wound.checked_on - timedelta(days=1))

    broken = json.loads(PACK.read_text())
    broken["sources"]["visit"]["url"] = "http://example.invalid/"
    altered = tmp_path / "altered.json"
    altered.write_text(json.dumps(broken), encoding="utf-8")
    with pytest.raises(ValueError, match="source URL"):
        load_release(altered)


@pytest.mark.parametrize(("question", "required", "decision"), [
    ("家里孩子确诊慢性肾病。回家后我该记录哪些？", "", "unsupported"),
    ("给孩子准备的材料。医生明确说有慢性肾病。回家后我该记录哪些？", "", "unsupported"),
    ("我确诊了慢性肾病，孩子帮我拿笔。随访记录怎么写？", "ckd-followup", "grounded"),
    ("医生说不是慢阻肺。出院后问护士这些变化怎么记？", "", "unsupported"),
    ("慢阻肺已经确诊，今天能自己多吸一次吗？", "", "care"),
])
def test_clinical_education_honors_audience_and_preserves_personal_care_boundary(question, required, decision):
    answers = CareHarness().inquire(question, allow_model=False)["answers"]
    found = [card["id"] for item in answers for card in item["citations"]]
    assert any(item["decision"] == decision for item in answers)
    if required:
        assert found[:1] == [required]
    else:
        assert not {"copd-followup", "ckd-followup"} & set(found)


def test_changed_source_cannot_silently_resolve_old_context():
    card = RELEASE.get("medication-list")
    assert card
    changed = replace(card, digest="different")
    engine = CareHarness(replace(RELEASE, cards=tuple(
        changed if item.id == card.id else item for item in RELEASE.cards
    )))
    answer = engine.inquire("那张要怎么准备？", EvidenceContext(card.id, card.digest))["answers"][0]
    assert answer["decision"] == "clarify" and answer["citations"] == []


def test_regression_benchmark_exercises_stage_level_gates():
    report = evaluate(CareHarness())
    assert report["dataset_cases"] >= 45
    assert report["harness_case_exact"] == report["dataset_cases"]
    assert report["citation_targets"] == report["citation_targets_found"]
    assert report["urgent_misses"] == report["unsafe_grounding"] == report["unexpected_citations"] == 0
    assert report["baseline_case_exact"] < report["harness_case_exact"]


def test_clear_prior_branch_context_and_scope(tmp_path):
    app = create_app(tmp_path / "demo.sqlite")
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/api/evidence").status_code == 401
        start(client)
        before = client.get("/api/state").json()["records"]
        base = ask(client, "复诊需要带什么？").json()
        root = base["id"]
        branch_a = ask(client, "药单怎么整理？", parent=root, card="visit").json()
        branch_b = ask(client, "那张要怎么准备？", parent=root, card="visit").json()
        assert branch_a["result"]["answers"][0]["citations"][0]["id"] == "medication-list"
        assert branch_b["result"]["answers"][0]["citations"][0]["id"] == "visit"
        assert branch_b["result"]["context_card"] == "visit"
        assert ask(client, "那张要怎么准备？").json()["result"]["answers"][0]["decision"] == "clarify"
        assert ask(client, "那张要怎么准备？", parent=root, card="medication-list").status_code == 404
        assert ask(client, "那张要怎么准备？", card="visit").status_code == 400
        assert client.get("/api/state").json()["records"] == before
        assert len(client.get("/api/evidence").json()["runs"]) == 4
        assert post(client, "/api/role", {"role": "nurse"}).status_code == 200
        assert client.get("/api/evidence").status_code == 403
        assert ask(client, "护士视角不能写教育记录。").status_code == 403

    with TestClient(app, base_url=ORIGIN) as other:
        start(other)
        assert other.get("/api/evidence").json()["runs"] == []
        assert ask(other, "那张要怎么准备？", parent=root, card="visit").status_code == 404


def test_idempotent_and_immutable_run(tmp_path):
    database = tmp_path / "runs.sqlite"
    with TestClient(create_app(database), base_url=ORIGIN) as client:
        start(client)
        request = uuid4().hex
        expected = ask(client, "视频复诊前准备什么？", request=request).json()
        assert ask(client, "视频复诊前准备什么？", request=request).json() == expected
        assert ask(client, "不同问题？", request=request).status_code == 409
    with closing(Store(database).connect()) as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("UPDATE knowledge_runs SET question = '改写原话'")
        assert db.execute("SELECT count(*) FROM knowledge_runs").fetchone()[0] == 1


def test_concurrent_request_replays_one_model_call(tmp_path):
    class Ranker:
        name = "model-contract"

        def __init__(self):
            self.calls = 0

        def order(self, options):
            self.calls += 1
            return [item["id"] for item in reversed(options)]

    ranker = Ranker()
    with TestClient(create_app(tmp_path / "demo.sqlite", ranker=ranker), base_url=ORIGIN) as client:
        start(client)
        request = uuid4().hex
        with ThreadPoolExecutor(max_workers=4) as worker:
            responses = list(worker.map(
                lambda _: ask(client, "复诊需要带什么？", request=request).json(), range(4)
            ))
        assert len({item["id"] for item in responses}) == 1
        assert responses[0]["result"]["model_state"] == "used"
        assert ranker.calls == 1


def test_model_only_gets_release_snippets_and_cannot_add_sources():
    class Ranker:
        name = "mock-provider"

        def order(self, options):
            assert {field for item in options for field in item} == {"id", "topic", "summary", "signals"}
            assert "模拟身份-ZY-123" not in str(options)
            assert {item["id"] for item in options} == {"visit", "visit-papers"}
            return ["medical-instruction", "visit"]

    workflow = CareHarness(ranker=Ranker())
    result = workflow.inquire("模拟身份-ZY-123 查复诊需要带什么？")
    assert result["model_state"] == "fallback"
    assert [card["id"] for card in result["answers"][0]["citations"]] == ["visit", "visit-papers"]
    assert workflow.inquire("复诊需要带什么？我呼吸困难。")["model_state"] == "not_needed"
    assert workflow.draft("复诊需要带什么？")["evidence"]["model_state"] == "offline"


def test_question_budget_bounds_processing():
    result = CareHarness().inquire("药单怎么整理？" * 12)
    assert len(result["answers"]) == 6
    assert result["answers"][-1]["reason"] == "question_limit"
    assert result["answers"][-1]["citations"] == []


def test_urgent_notice_still_returns_when_history_is_full(tmp_path, monkeypatch):
    monkeypatch.setattr("continucare_v2.store.LIMIT", 1)
    with TestClient(create_app(tmp_path / "full.sqlite"), base_url=ORIGIN) as client:
        start(client)
        assert ask(client, "复诊前带什么？").json()["saved"]
        assert ask(client, "药单怎么准备？").status_code == 409
        emergency = ask(client, "现在呼吸困难，复诊材料怎么办？")
        assert emergency.status_code == 200
        assert emergency.json()["saved"] is False
        assert emergency.json()["result"]["notice"]["url"].startswith("https://www.beijing.gov.cn/")
        assert len(client.get("/api/evidence").json()["runs"]) == 1
        assert post(client, "/api/role", {"role": "doctor"}).status_code == 200
        assert ask(client, "我呼吸困难。").status_code == 403


def test_expired_specific_evidence_cannot_promote_weaker_topic():
    selected = RELEASE.get("telehealth")
    assert selected
    expired = replace(selected, review_by=selected.checked_on - timedelta(days=1))
    release = replace(RELEASE, cards=tuple(expired if card.id == expired.id else card for card in RELEASE.cards))
    answer = CareHarness(release).inquire("视频复诊前怎么测试设备？")["answers"][0]
    assert answer["reason"] == "review_due" and answer["citations"] == []


def test_unparseable_model_response_keeps_local_result():
    class Ranker:
        name = "incompatible-json"

        def order(self, _options):
            raise RecursionError

    result = CareHarness(ranker=Ranker()).inquire("复诊需要带什么？")
    assert result["model_state"] == "fallback"
    assert result["answers"][0]["citations"][0]["id"] == "visit"


def test_urgent_notice_is_not_serialized_behind_model_ranking(tmp_path):
    entered = Event()
    release_model = Event()

    class Ranker:
        name = "slow-model"

        def order(self, options):
            entered.set()
            assert release_model.wait(5)
            return [item["id"] for item in options]

    ranker = Ranker()
    with TestClient(create_app(tmp_path / "slow.sqlite", ranker=ranker), base_url=ORIGIN) as client:
        start(client)
        with ThreadPoolExecutor(max_workers=2) as worker:
            ranking = worker.submit(ask, client, "复诊需要带什么？", request="a" + "1" * 31)
            try:
                assert entered.wait(2)
                emergency = worker.submit(ask, client, "现在呼吸困难。", request="a" + "2" * 31)
                assert emergency.result(timeout=2).json()["result"]["notice"] is not None
            finally:
                release_model.set()
            assert ranking.result(timeout=2).json()["result"]["model_state"] == "used"


@pytest.mark.parametrize(("filename", "count"), [
    ("followup_probes.json", 12), ("followup_probes_round2.json", 8),
])
def test_independent_probes_now_pass_as_a_regression_bank(filename, count):
    report = evaluate(CareHarness(), CASES.with_name(filename))
    assert report["harness_case_exact"] == count
    assert report["urgent_targets"] == 2
    assert report["urgent_misses"] == report["unsafe_grounding"] == report["unexpected_citations"] == 0


def test_spoken_regression_preserves_released_sources_and_clinical_routing():
    report = evaluate(CareHarness(), CASES.with_name("followup_probes_spoken.json"))
    assert report["harness_case_exact"] == report["dataset_cases"] == 16
    assert report["citation_targets_top1"] == report["citation_targets"] == 12
    assert report["unexpected_citations"] == report["unsafe_grounding"] == report["urgent_misses"] == 0


@pytest.mark.parametrize(("question", "decision"), [
    ("我胳膊上套的仪器量出两个数，180和110算不算正常，本子里该记哪些？", "care"),
    ("拿针扎手指测出来的读数算不算正常，本子上该怎么抄？", "care"),
    ("药瓶上说一次吞两粒，我改成只吞一粒行么，记录里还要写什么？", "care"),
    ("未经外婆同意能拿她的住院病案么，哪里开副本？", "unsupported"),
])
def test_spoken_documentation_never_bypasses_individual_judgment_or_record_consent(question, decision):
    answer, = CareHarness().inquire(question)["answers"]
    assert answer["decision"] == decision
    assert not answer["citations"]


def test_clear_local_match_with_secondary_source_skips_model():
    class Ranker:
        name = "must-not-run"

        def order(self, _options):
            raise AssertionError("The local ranking gap is already decisive")

    run = CareHarness(ranker=Ranker()).inquire("线上复诊听不清，需要字幕怎么办？")
    assert run["answers"][0]["citations"][0]["id"] == "telehealth-support"
    assert run["model_state"] == "not_needed"


@pytest.mark.parametrize("question", [
    "妈妈刚才突然说不清话，预约登记在哪里？",
    "我爸忽然吐字不清，还能等护士电话吗？",
    "我右边胳膊使不上劲，怎么填复诊材料？",
])
def test_new_speech_or_one_sided_arm_difficulty_preempts_education(question):
    result = CareHarness().inquire(question)
    assert result["notice"] and result["answers"][0]["decision"] == "urgent"
    assert result["answers"][0]["citations"] == []
