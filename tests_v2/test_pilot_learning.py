from contextlib import ExitStack
from datetime import date, timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_pilot import ORIGIN, plan_data, sign_in, write

from continucare_v2.harness import CareHarness
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_learning import (
    CONTROL_QUESTIONS,
    EXPRESSIONS,
    GuideLearning,
    _grade,
    expression_key,
    match_result,
)
from continucare_v2.pilot_store import PilotStore

PATH = "/api/terminal/guide-improvements"
QUERY = "远程看诊前要做什么"
COPD = "慢阻肺随访记录怎么写？"
SOURCE = "https://telehealth.hhs.gov/patients/what-should-i-know-before-my-telehealth-visit"
# The current telehealth and results cards enter review validity on this day.
REVIEW_DAY = date(2026, 12, 3)


@pytest.fixture
def clinic(tmp_path, monkeypatch):
    db_path = tmp_path / "clinic.sqlite"
    store = PilotStore(db_path)
    terminal_id, terminal_key = store.issue_staff("合成维护人", "terminal")
    _, doctor_key = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    physician, nurse = map(store.login, (doctor_key, nurse_key))
    start = REVIEW_DAY
    today = start

    def move(offset):
        nonlocal today
        today = start + timedelta(days=offset)
        return today

    monkeypatch.setattr("continucare_v2.pilot.local_day", lambda: today)
    monkeypatch.setattr("continucare_v2.pilot_store.local_day", lambda: today)
    cases = []
    for index in range(5):
        fields = {**plan_data(), "label": f"合成患者资料核验 {index}", "kind": "check-appointment",
                  "appointment": (start + timedelta(days=80)).isoformat()}
        visit = store.publish(physician, fields, uuid4().hex, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        cases.append((visit, invite))
    return store, move, cases, (terminal_id, terminal_key), doctor_key


def _guide(client, visit, question=QUERY, **extras):
    args = {"mode": "local", "question": question, "revision": "1", "request_id": uuid4().hex, **extras}
    return write(client, f"/api/visits/{visit}/guide", args), args


def _refs(response):
    assert response.is_success, response.text
    return [card["reference"] for answer in response.json().get("answers", ()) for card in answer["citations"]]


def _action(item, intent="publish"):
    return {"expression": item["id"], "operation": intent, "basis": item["basis"], "attempt": uuid4().hex}


def test_optional_expression_counts_only_distinct_recent_cases_and_needs_current_review(clinic):
    store, move, cases, (_, terminal_key), doctor_key = clinic
    off = create_pilot_app(store.path, origin=ORIGIN)
    with TestClient(off, base_url=ORIGIN) as operator, TestClient(off, base_url=ORIGIN) as patient:
        sign_in(operator, terminal_key)
        assert operator.get(PATH).status_code == 404
        sign_in(patient, cases[0][1])
        assert _refs(_guide(patient, cases[0][0])[0]) == []
    with store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_guide_observations").fetchone()[0] == 0

    app = create_pilot_app(store.path, origin=ORIGIN, enable_guide_improvements=True)
    with ExitStack() as clients:
        patients = [clients.enter_context(TestClient(app, base_url=ORIGIN)) for _ in cases]
        operator = clients.enter_context(TestClient(app, base_url=ORIGIN))
        doctor = clients.enter_context(TestClient(app, base_url=ORIGIN))
        sign_in(operator, terminal_key)
        sign_in(doctor, doctor_key)
        for patient, (_, invite) in zip(patients, cases, strict=True):
            sign_in(patient, invite)

        assert doctor.get(PATH).status_code == 403
        assert operator.get(PATH).json()["items"] == []
        patient, visit = patients[0], cases[0][0]
        miss, payload = _guide(patient, visit)
        assert _refs(miss) == []
        for _ in range(100):
            assert _refs(_guide(patient, visit, request_id=payload["request_id"])[0]) == []
        assert _refs(_guide(patient, visit, "远程。看诊前要做什么？")[0]) == []
        assert _refs(_guide(patient, visit, "我替孩子问远程看诊前要做什么")[0]) == []
        urgent = _guide(patient, visit, "突然喘不上气，远程看诊前要做什么？")[0]
        assert urgent.is_success and set(urgent.json()) == {"notice"}
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_guide_observations").fetchone()[0] == 1

        move(29)
        for client, (case_id, _) in zip(patients[1:4], cases[1:4], strict=True):
            assert _refs(_guide(client, case_id)[0]) == []
        assert operator.get(PATH).json()["items"] == []
        assert _refs(_guide(patients[-1], cases[-1][0])[0]) == []
        item = operator.get(PATH).json()["items"][0]
        assert item["threshold_met"] and item["can_publish"] and item["state"] == "pending"
        assert item["grade"] == {"before": 0, "after": 6, "total": 6, "control_ok": True, "passed": True}
        assert set(item["evidence"]) == {"title", "publisher", "source_title", "url", "section", "review_by"}
        public_packet = operator.get(PATH)
        for case_id, invite in cases:
            assert case_id not in public_packet.text and invite not in public_packet.text
        attempt = _action(item)
        assert write(patient, PATH, attempt).status_code == 403
        assert write(doctor, PATH, attempt).status_code == 403

        move(30)
        assert operator.get(PATH).json()["items"] == []
        assert write(operator, PATH, attempt).status_code == 409
        assert _refs(_guide(patient, visit)[0]) == []
        approved = write(operator, PATH, attempt)
        assert approved.is_success and write(operator, PATH, attempt).json() == approved.json()
        answer, used = _guide(patient, visit)
        assert _refs(answer) == ["telehealth"]
        assert answer.json()["answers"][0]["question"] == QUERY
        assert "guide_improvement" not in answer.text and used["request_id"] not in answer.text
        pinned = {"evidence_run": used["request_id"], "evidence_card": "telehealth"}
        follow, later = _guide(patient, visit, "那份怎么准备？", **pinned)
        assert _refs(follow) == ["telehealth"]
        active = operator.get(PATH).json()["items"][0]
        assert active["state"] == "active"
        rollback = _action(active, "rollback")
        canceled = write(operator, PATH, rollback)
        assert canceled.is_success
        assert write(operator, PATH, rollback).json() == canceled.json()
        assert _refs(_guide(patient, visit)[0]) == []
        assert write(patient, f"/api/visits/{visit}/guide", used).status_code == 409
        assert write(patient, f"/api/visits/{visit}/guide", later).status_code == 409
        assert _guide(patient, visit, "那份怎么准备？", **pinned)[0].status_code == 409
        historical = patient.get(f"/api/visits/{visit}/guide?revision=1")
        assert historical.is_success and QUERY in historical.text
        assert _refs(_guide(patient, visit, "视频复诊前需要准备什么？")[0]) == ["telehealth"]


def test_rollback_between_computation_and_save_and_restored_snapshot_cannot_reactivate(clinic, monkeypatch, tmp_path):
    store, move, cases, (terminal_id, terminal_key), _ = clinic
    today = move(0)
    app = create_pilot_app(store.path, origin=ORIGIN, enable_guide_improvements=True)
    with TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as operator:
        sign_in(operator, terminal_key)
        for visit, invite in cases:
            sign_in(patient, invite)
            assert _refs(_guide(patient, visit)[0]) == []
        initial = operator.get(PATH).json()["items"][0]
        accepted = write(operator, PATH, _action(initial)).json()["revision"]
        current = operator.get(PATH).json()["items"][0]
        assert current["revision"] == accepted

        backup = tmp_path / "copy.sqlite"
        store.backup(backup)
        restored = PilotStore(backup)
        new_token = restored.login(restored.rotate_coordinator(terminal_id))
        old_learning = GuideLearning(restored, CareHarness())
        assert old_learning.approved("video-visit", today) == 0
        assert old_learning.list(new_token, today)["items"][0]["state"] == "stale"
        with restored.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_guide_observations").fetchone()[0] == 0

        terminal = store.login(terminal_key)
        learning = GuideLearning(store, CareHarness())

        def intervening_rollback(harness, question, result, key, day):
            improved = match_result(harness, question, result, key, day)
            assert improved is not result
            learning.release(terminal, day, key, "rollback", current["basis"], uuid4().hex)
            return improved

        monkeypatch.setattr("continucare_v2.pilot.match_result", intervening_rollback)
        visit = cases[-1][0]
        response, same = _guide(patient, visit)
        assert _refs(response) == []
        assert write(patient, f"/api/visits/{visit}/guide", same).json() == response.json()
        with store.tx() as db:
            rows = db.execute("SELECT result FROM guide_runs WHERE request_id=?", (same["request_id"],)).fetchall()
            assert len(rows) == 1 and "guide_improvement" not in rows[0]["result"]
            assert db.execute("SELECT count(*) FROM followup_guide_observations").fetchone()[0] == 5


def test_frozen_public_routing_controls_keep_existing_results_and_expire_with_source():
    day = REVIEW_DAY
    engine = CareHarness()
    assert [_grade(engine, key, day)["after"] for key in EXPRESSIONS] == [6, 5]
    for control in CONTROL_QUESTIONS:
        ordinary = engine.inquire(control, current=day, allow_model=False)
        assert expression_key(control, ordinary) == ""
        for key in EXPRESSIONS:
            assert match_result(engine, control, ordinary, key, day) is ordinary
    far = date(2028, 1, 1)
    ordinary = engine.inquire(QUERY, current=far, allow_model=False)
    assert match_result(engine, QUERY, ordinary, "video-visit", far) is ordinary

    for wording, key, expected in (
        ("开视频问诊前要备点啥？", "video-visit", "telehealth"),
        ("视频看医生之前该先弄好什么？", "video-visit", "telehealth"),
        ("检验单一直没收到要怎么打听？", "waiting-for-results", "pending-results"),
    ):
        original = engine.inquire(wording, current=day, allow_model=False)
        assert expression_key(wording, original) == key
        improved = match_result(engine, wording, original, key, day)
        assert [card["id"] for answer in improved["answers"] for card in answer["citations"]] == [expected]


def test_terminal_can_review_publish_and_stop_a_public_expression_in_a_browser(clinic, browser):
    store, _, cases, (_, terminal_key), _ = clinic
    app = create_pilot_app(store.path, origin=ORIGIN, enable_guide_improvements=True)
    with TestClient(app, base_url=ORIGIN) as client:
        for visit, invite in cases:
            sign_in(client, invite)
            assert _refs(_guide(client, visit)[0]) == []

    with (
        voice_browser_server(store.path, None, enable_guide_improvements=True) as address,
        browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN") as terminal,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, locale="zh-CN") as phone,
    ):
        operator = terminal.new_page()
        operator.goto(address + "/preparation")
        operator.get_by_label("访问码", exact=True).fill(terminal_key)
        operator.get_by_role("button", name="进入工作区", exact=True).click()
        panel = operator.locator("#terminal-guide-improvements")
        panel.get_by_text("患者资料检索改进", exact=True).click()
        expect(panel.get_by_text("待审核", exact=True)).to_be_visible()
        expect(panel.get_by_text("合成评测 · 现用 0/6 · 启用后 6/6 · 对照用例已通过", exact=True)).to_be_visible()
        expect(panel.get_by_role("link", name="视频复诊前准备", exact=True)).to_have_attribute("href", SOURCE)
        assert "合成患者资料核验" not in panel.inner_text()
        assert all(visit not in panel.inner_text() for visit, _ in cases)
        capture(operator, "terminal-reviews-a-public-phrase", full_page=False)

        operator.evaluate("""() => {
          const original = window.fetch;
          window.fetch = async (url, options) => {
            const response = await original(url, options);
            if (options?.method === "POST" && url.endsWith("/guide-improvements") && response.ok) {
              window.fetch = original;
              throw new TypeError("synthetic disconnected after publishing");
            }
            return response;
          };
        }""")
        with operator.expect_response("**/guide-improvements") as first:
            panel.get_by_role("button", name="核对后发布此说法", exact=True).click()
        assert first.value.status == 200
        expect(panel.locator("#guide-improvement-outcome")).to_contain_text("暂时无法确认结果")
        with operator.expect_response("**/guide-improvements") as retry:
            panel.get_by_role("button", name="核对本次操作", exact=True).click()
        assert retry.value.request.post_data_json == first.value.request.post_data_json
        expect(panel.get_by_text("已发布", exact=True)).to_be_visible()
        expect(panel.locator("#guide-improvement-outcome")).to_have_text("已发布这项说法。")
        capture(operator, "terminal-confirms-the-reviewed-phrase", full_page=False)

        mobile = phone.new_page()
        mobile.goto(address + "/preparation#invite=" + cases[0][1])
        question = mobile.get_by_label("我想问", exact=True)
        question.fill(QUERY)
        mobile.get_by_role("button", name="提问", exact=True).click()
        guide = mobile.locator("#patient-guide-history")
        cite = guide.get_by_role("link", name="视频复诊前准备", exact=False)
        expect(cite).to_have_attribute("href", SOURCE)
        expect(mobile.get_by_text("患者资料检索改进", exact=True)).to_have_count(0)
        capture(mobile, "patient-uses-an-accepted-public-phrase", full_page=False)

        question.fill("开视频问诊前要准备点啥？")
        with mobile.expect_response("**/guide"):
            mobile.get_by_role("button", name="提问", exact=True).click()
        expect(cite).to_have_attribute("href", SOURCE)

        panel.get_by_role("button", name="停用此说法", exact=True).click()
        expect(panel.get_by_text("已停用", exact=True)).to_be_visible()
        mobile.bring_to_front()
        question.fill(QUERY)
        mobile.get_by_role("button", name="提问", exact=True).click()
        missing = guide.get_by_text("暂无能回答这个问题的资料。可以请随访人员确认。", exact=True).filter(visible=True)
        expect(missing).to_be_visible()
        expect(cite).to_have_count(0)
        with store.tx() as db:
            assert [row[0] for row in db.execute(
                "SELECT operation FROM followup_guide_improvements ORDER BY version"
            )] == ["publish", "rollback"]
