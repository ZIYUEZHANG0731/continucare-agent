from dataclasses import replace
from datetime import date, timedelta
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_team import team as team  # noqa: PLC0414 — scoped synthetic hospital fixture
from test_patient_discharge import ORIGIN, send
from test_pilot import plan_data

from continucare_v2.harness import CareHarness
from continucare_v2.knowledge import RELEASE
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

KIDNEY = "慢性肾病居家记录需要写哪些？"
LUNG = "慢性阻塞性肺疾病在家记些什么？"
SAME_TURN = "那张该怎么记录？"
CARD_FIELDS = ("reference", "publisher", "source_title", "url", "section", "review_by")
EXPECTED = {
    "ckd-followup": (
        "ckd-followup", "国家卫生健康委办公厅", "成人慢性肾脏病食养指南（2024年版）",
        "https://www.nhc.gov.cn/wjw/c100378/202402/afd5dda4bd6745fda10aad8d43a16369/files/1732845128797_75692.pdf",
        "一、前言 · 适用对象 / 三（十）定期监测，强化自我管理（印刷页 13 起）", "2027-11-27",
    ),
    "copd-followup": (
        "copd-followup", "国家卫生健康委", "慢性阻塞性肺疾病患者健康服务规范（试行）",
        "https://www.nhc.gov.cn/jws/c100073/202409/ad3c2a8221184272872a31ae400ecd37/files/1733998627313_83300.pdf",
        "一、服务对象 / 二、服务内容（三） / 附件随访服务记录表", "2027-11-27",
    ),
}


@pytest.fixture
def evidence_visit(tmp_path, monkeypatch):
    database = tmp_path / "patient-evidence.sqlite"
    store = PilotStore(database)
    _, staff_key = store.coordinator("合成签发人员")
    staff = store.login(staff_key)
    day = date(2026, 12, 6)

    def create(label):
        fields = {**plan_data(), "kind": "check-appointment", "label": label,
                  "appointment": (day + timedelta(days=8)).isoformat()}
        visit = store.publish(staff, fields, uuid4().hex)
        return "/api/visits/" + visit["id"], visit["access_code"]

    monkeypatch.setattr("continucare_v2.pilot.local_day", lambda: day)
    monkeypatch.setattr("continucare_v2.pilot_store.local_day", lambda: day)
    return database, store, create("合成核对甲"), create("合成核对乙")


def _turn(client, path, question, *, bound=None, revision="1"):
    request_id = uuid4().hex
    fields = {"question": question, "request_id": request_id, "revision": revision, "mode": "local"}
    if bound:
        fields.update(evidence_run=bound[0], evidence_card=bound[1])
    return send(client, path + "/guide", fields), request_id


def _login(client, key):
    assert send(client, "/api/login", {"code": key}).is_success


def _citations(response, *cards):
    assert response.status_code == 200, response.text
    parts = response.json().get("answers", response.json().get("replies", []))
    actual = [tuple(card.get(key) for key in CARD_FIELDS) for part in parts for card in part.get("citations", ())]
    assert actual == [EXPECTED[card] for card in cards]


def test_exact_source_outlives_visible_history_and_cannot_be_transplanted(evidence_visit):
    database, _, (path, key), (other_path, other_key) = evidence_visit
    app = create_pilot_app(database, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as other:
        _login(patient, key)
        _login(other, other_key)
        original, oldest = _turn(patient, path, KIDNEY)
        _citations(original, "ckd-followup")
        for _ in range(9):
            newer, _ = _turn(patient, path, LUNG)
            _citations(newer, "copd-followup")
        history = patient.get(path + "/guide?revision=1").json()["entries"]
        assert len(history) == 8 and oldest not in {item["id"] for item in history}
        _citations(_turn(patient, path, SAME_TURN, bound=(oldest, "ckd-followup"))[0], "ckd-followup")
        _citations(_turn(patient, path, SAME_TURN)[0])
        assert _turn(patient, path, SAME_TURN, bound=(oldest, "copd-followup"))[0].status_code == 404
        assert _turn(other, other_path, SAME_TURN, bound=(oldest, "ckd-followup"))[0].status_code == 404


@pytest.mark.parametrize("preamble", [
    "前面那份是我的。我想换成九岁女儿的情况。", "这份是给我8岁的儿子用的。",
], ids=["switch-subject", "new-beneficiary"])
def test_old_adult_source_is_held_when_patient_changes_who_the_record_is_for(evidence_visit, preamble):
    database, _, (path, key), _ = evidence_visit
    with TestClient(create_pilot_app(database, origin=ORIGIN), base_url=ORIGIN) as patient:
        _login(patient, key)
        direct, run = _turn(patient, path, KIDNEY)
        _citations(direct, "ckd-followup")
        bound = (run, "ckd-followup")
        _citations(_turn(patient, path, SAME_TURN, bound=bound)[0], "ckd-followup")
        child, _ = _turn(patient, path, preamble + SAME_TURN, bound=bound)
        _citations(child)
        assert "请" in child.json()["answers"][-1]["next_step"]
        helper, _ = _turn(patient, path, "我女儿是在帮我填。还是我的成人记录。" + SAME_TURN, bound=bound)
        _citations(helper, "ckd-followup")
        medication, _ = _turn(patient, path, "那我的药还要继续吃吗？", bound=bound)
        _citations(medication)
        assert medication.json()["answers"][0]["can_ask_staff"]


def test_dated_public_reference_expires_and_same_id_revision_requires_new_question(evidence_visit, monkeypatch):
    database, _, (path, key), _ = evidence_visit
    boundary = date(2027, 11, 27)
    current = boundary
    monkeypatch.setattr("continucare_v2.pilot.local_day", lambda: current)
    with TestClient(create_pilot_app(database, origin=ORIGIN), base_url=ORIGIN) as patient:
        _login(patient, key)
        source, run = _turn(patient, path, KIDNEY)
        _citations(source, "ckd-followup")
        bound = (run, "ckd-followup")
        _citations(_turn(patient, path, SAME_TURN, bound=bound)[0], "ckd-followup")
        current += timedelta(days=1)
        expired, _ = _turn(patient, path, SAME_TURN, bound=bound)
        _citations(expired)
        assert "过期" in expired.text
    current = boundary
    changed = replace(RELEASE, cards=tuple(
        replace(card, summary="合成修订文本，属于另一个版本。", digest="f" * 64)
        if card.id == "ckd-followup" else card for card in RELEASE.cards
    ))
    monkeypatch.setattr("continucare_v2.pilot.CareHarness", lambda **options: CareHarness(release=changed, **options))
    with TestClient(create_pilot_app(database, origin=ORIGIN), base_url=ORIGIN) as patient:
        _login(patient, key)
        stale, _ = _turn(patient, path, SAME_TURN, bound=bound)
        _citations(stale)
        assert "过期或有更新" in stale.text
        fresh, _ = _turn(patient, path, KIDNEY)
        _citations(fresh, "ckd-followup")
        assert "合成修订文本" in fresh.text


def test_urgent_turn_interrupts_appointment_and_reference_without_a_write(team, tmp_path):
    patient, _, _, _, path, visit, _, source = team
    original, run = _turn(patient, path, LUNG)
    _citations(original, "copd-followup")
    reads = []
    source["before_response"] = lambda: reads.append(True)
    store = PilotStore(tmp_path / "team.sqlite")

    def writes():
        with store.tx() as db:
            return [
                db.execute("SELECT count(*) FROM guide_runs WHERE visit_id=?", (visit,)).fetchone()[0],
                db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (visit,)).fetchone()[0],
                db.execute("SELECT count(*) FROM actions WHERE visit_id=?", (visit,)).fetchone()[0],
            ]

    before = writes()
    context = {"evidence_run": run, "evidence_card": "copd-followup"}
    for endpoint, extras in (("ask-plan", {}), ("guide", {"mode": "local", "request_id": uuid4().hex})):
        urgent = send(patient, path + "/" + endpoint, {
            "revision": "1", "question": "我突然喘不上气。复诊几点到？" + SAME_TURN, **context, **extras,
        })
        assert urgent.is_success and set(urgent.json()) == {"notice"}
        assert reads == [] and writes() == before
    _citations(_turn(patient, path, SAME_TURN, bound=(run, "copd-followup"))[0], "copd-followup")


def test_mixed_followup_keeps_reference_and_withholds_superseded_hospital_time(team):
    patient, _, doctor, _, path, _, _, source = team
    reference, run = _turn(patient, path, KIDNEY)
    _citations(reference, "ckd-followup")
    assert patient.get(path + "/appointment?revision=1").json()["verified_plan"]["slot"]["time"] == "09:40"
    context = {"evidence_run": run, "evidence_card": "ckd-followup"}
    source["available"] = False
    question = "复诊几点到？" + SAME_TURN
    offline = send(patient, path + "/ask-plan", {"question": question, "revision": "1", **context})
    _citations(offline, "ckd-followup")
    assert offline.json()["appointment_status"] == "unavailable"
    assert "09:40" not in offline.text
    source.update(available=True, time="11:05")
    changed = send(patient, path + "/ask-plan", {"question": question, "revision": "1", **context})
    _citations(changed, "ckd-followup")
    assert changed.json()["appointment_status"] == "changed"
    assert all(value not in changed.text for value in ("09:40", "11:05"))
    proof = send(doctor, path + "/preview-his", {"revision": "1"}).json()
    assert send(doctor, path + "/refresh-his", {
        "revision": "1", "instruction": "合成重新核对安排。", "contact": "合成科室",
        "kind": "check-appointment", "fingerprint": proof["fingerprint"],
    }).is_success
    assert _turn(patient, path, SAME_TURN, bound=(run, "ckd-followup"), revision="2")[0].status_code == 404
    ready, fresh = _turn(patient, path, KIDNEY, revision="2")
    _citations(ready, "ckd-followup")
    renewed = send(patient, path + "/ask-plan", {
        "question": question, "revision": "2", "evidence_run": fresh, "evidence_card": "ckd-followup",
    })
    _citations(renewed, "ckd-followup")
    assert "11:05" in renewed.text and "09:40" not in renewed.text


def test_recipient_restriction_survives_a_mixed_hospital_turn(team):
    patient, _, _, _, path, _, _, _ = team
    source, run = _turn(patient, path, KIDNEY)
    _citations(source, "ckd-followup")
    context = {"revision": "1", "evidence_run": run, "evidence_card": "ckd-followup"}
    earlier = "前面那份资料现在是给我七岁的儿子看的。"
    mixed = send(patient, path + "/ask-plan", {
        **context, "question": earlier + "我的复诊几点到？" + SAME_TURN,
    })
    _citations(mixed)
    assert "09:40" in mixed.text
    assert "请" in mixed.json()["replies"][-1]["next_step"]
    adult = send(patient, path + "/ask-plan", {
        **context, "question": "我的复诊几点到？" + SAME_TURN,
    })
    _citations(adult, "ckd-followup")


def test_direct_retrieval_keeps_school_age_patient_separate_from_an_adult_helper_context(evidence_visit):
    database, _, (path, key), _ = evidence_visit
    with TestClient(create_pilot_app(database, origin=ORIGIN), base_url=ORIGIN) as patient:
        _login(patient, key)
        for question in (
            "替上小学三年级的女儿来问。她确诊慢性肾病，在家做随访要记哪些变化？",
            "我读小学的儿子确诊了慢性肾病，他要记哪些随访情况？",
            "确诊慢性肾病的是我刚升初一的侄女。我替她问，在家记随访时该写些什么？",
            "我先给明年才小学毕业的外甥女问，她确诊慢性肾病，居家跟踪要记什么？",
        ):
            held, _ = _turn(patient, path, question + "还有我自己的慢阻肺，居家随访要记什么？")
            _citations(held, "copd-followup")
        helper, _ = _turn(patient, path, "我五十七，慢性肾病已经确诊。上小学的女儿帮我打字，"
                                        "这次记的是我自己的。居家随访我要记哪些变化？")
        _citations(helper, "ckd-followup")


def test_public_article_minimum_age_is_applied_per_question_and_unclear_owner_gets_clarified(evidence_visit):
    database, _, (path, key), _ = evidence_visit
    with TestClient(create_pilot_app(database, origin=ORIGIN), base_url=ORIGIN) as patient:
        _login(patient, key)
        result, run = _turn(patient, path, LUNG)
        _citations(result, "copd-followup")
        pair, _ = _turn(patient, path, "我三十四周岁，确诊了慢阻肺，居家随访怎么记？"
                          "我姐姐三十五周岁，也确诊慢阻肺，她的随访记录怎么写？")
        _citations(pair, "copd-followup")
        assert [len(answer["citations"]) for answer in pair.json()["answers"]] == [0, 1]
        below, _ = _turn(patient, path, "这是本人三十四周岁的记录。" + SAME_TURN, bound=(run, "copd-followup"))
        _citations(below)
        unclear, _ = _turn(patient, path, "我和十四岁的侄子都有随访手记，眼前这本记不清是谁的了。" + SAME_TURN,
                           bound=(run, "copd-followup"))
        _citations(unclear)
        assert "记录是谁的" in unclear.text and unclear.json()["answers"][0]["can_ask_staff"] is False
        helper, _ = _turn(patient, path, "我七十岁，出院单写的是慢阻肺。二十七岁的女儿替我敲字，"
                          "记录是我本人用的。出院后的随访要记些什么？")
        _citations(helper, "copd-followup")
