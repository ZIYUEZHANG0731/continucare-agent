import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import live_url
from test_handoff_review import stub_api
from test_pilot import ORIGIN, Spy, plan_data, sign_in, write

from continucare_v2.harness import CareHarness
from continucare_v2.knowledge import RELEASE
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

CARD = "ckd-followup"
PRIVATE_QUESTION = "合成隐私标记 Q-LOCAL-ONLY。慢性肾病居家记录需要写哪些？"


@pytest.fixture
def case(tmp_path):
    store = PilotStore(tmp_path / "wiki-guide.sqlite")
    _, key = store.coordinator("合成协调员")
    owner = store.login(key)
    fields = {**plan_data(), "instruction": "合成私人安排 PLAN-LOCAL-ONLY。", "label": "合成随访 PERSON-LOCAL-ONLY"}
    return store, owner, store.publish(owner, fields, uuid4().hex)


def ask(client, route):
    fields = {"mode": "local", "question": PRIVATE_QUESTION, "request_id": uuid4().hex, "revision": "1"}
    response = write(client, route, fields)
    assert response.is_success
    assert [card["reference"] for answer in response.json()["answers"] for card in answer["citations"]] == [CARD]
    return {"mode": "public", "question": "", "request_id": uuid4().hex, "revision": "1",
            "evidence_run": fields["request_id"], "evidence_card": CARD}


@pytest.mark.parametrize("upstream_status", [200, 503])
def test_patient_selects_one_saved_citation_and_sees_verified_sentences_in_browser(browser, case, monkeypatch, upstream_status):
    store, _, visit = case
    requests = []
    monkeypatch.delenv("CONTINUCARE_MODEL_API_KEY", raising=False)

    def service(method, path, body, _headers):
        assert (method, path) == ("POST", "/v1/chat/completions")
        requests.append(body)
        if upstream_status == 503:
            return 503, {}
        organized = {"opening": "continue", "replies": [
            {"part": 0, "format": "steps", "sources": [CARD], "next_topic": ""},
        ]}
        return 200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(organized)}}]}

    with (
        stub_api(service) as upstream,
        live_url(store.path, "--pilot", "--dialogue-model", "compatible",
                 "--model-base-url", upstream + "/v1", "--model", "synthetic-organizer") as address,
        browser.new_context(viewport={"width": 320, "height": 800}) as device,
    ):
        page = device.new_page()
        page.goto(address + "/preparation#invite=" + visit["access_code"])
        page.get_by_label("我想问", exact=True).fill(PRIVATE_QUESTION)
        with page.expect_response("**/guide") as local:
            page.get_by_role("button", name="提问", exact=True).click()
        run = local.value.request.post_data_json["request_id"]
        page.get_by_label("我想问", exact=True).fill("慢阻肺随访记录怎么写？")
        with page.expect_response("**/guide"):
            page.get_by_role("button", name="提问", exact=True).click()
        page.locator(".pilot-run summary", has_text=PRIVATE_QUESTION).click()
        assert requests == []
        panel = page.locator("#patient-guide-history .pilot-run[open]")
        card = RELEASE.get(CARD)
        organize = panel.get_by_role("button", name="联网整理这条资料 · " + card.title)
        with page.expect_response("**/guide") as cloud:
            organize.click()
        sent = cloud.value.request.post_data_json
        assert (sent["evidence_run"], sent["evidence_card"], sent["question"]) == (run, CARD, "")
        assert cloud.value.ok
        latest = page.locator("#patient-guide-history .pilot-run").first
        expect(latest).to_contain_text("联网整理 · " + card.title)
        expect(latest.get_by_role("link", name=card.title, exact=False)).to_have_attribute("href", card.url)
        latest.get_by_text("核对出处与版本", exact=True).click()
        expect(latest.get_by_text(card.source_title + " · " + card.section, exact=True)).to_be_visible()
        expect(latest.get_by_text("资料版本 " + card.version, exact=False)).to_be_visible()
        if upstream_status == 200:
            expect(latest.get_by_role("listitem")).to_have_count(2)
            assert "".join(latest.get_by_role("listitem").all_text_contents()) == card.summary
            expected_notice = "接着你选的这条资料"
        else:
            expect(latest.get_by_text(card.summary, exact=True)).to_be_visible()
            expected_notice = "联网整理暂不可用"
        expect(latest).to_contain_text(expected_notice)
        page.reload()
        expect(latest.get_by_role("status")).to_contain_text(expected_notice)
        assert len(requests) == 1
        payload = requests[0]
        assert json.loads(payload["messages"][1]["content"]) == {"followup": True, "turns": [{
            "part": 0, "evidence": [{"id": CARD, "title": card.title, "summary": card.summary}], "next_topics": [],
        }]}
        assert all(secret not in str(payload) for secret in (
            "Q-LOCAL-ONLY", "PLAN-LOCAL-ONLY", "PERSON-LOCAL-ONLY", run, visit["id"], visit["access_code"],
        ))


@pytest.mark.parametrize("behavior", ["offline", "timeout", "bad-id", "summary"])
def test_organized_card_survives_fallback_and_receipt_replay(case, behavior):
    store, _, visit = case
    calls = []

    class Provider:
        name = "controlled-model"

        def organize(self, turns, *, followup):
            calls.append(turns)
            if behavior == "timeout":
                raise TimeoutError
            return {"opening": "direct", "replies": [{
                "part": 0, "sources": [CARD if behavior == "summary" else "unknown"], "format": "summary", "next_topic": "",
            }]}

    app = create_pilot_app(store.path, origin=ORIGIN, dialogue=None if behavior == "offline" else Provider())
    route = "/api/visits/" + visit["id"] + "/guide"
    with TestClient(app, base_url=ORIGIN) as patient:
        sign_in(patient, visit["access_code"])
        fields = ask(patient, route)
        assert write(patient, route, {**fields, "question": PRIVATE_QUESTION}).status_code == 400
        actual = write(patient, route, fields)
        assert actual.is_success, actual.text
        answer = actual.json()["answers"][0]
        assert answer["organization"] == ("summary" if behavior == "summary" else "fallback")
        assert ("本机保存" in answer["organization_note"]) == (behavior != "summary")
        assert answer["citations"][0]["summary"] == RELEASE.get(CARD).summary
        assert write(patient, route, fields).json() == actual.json()
        assert patient.get(route + "?revision=1").json()["entries"][0]["result"] == actual.json()
        assert len(calls) == int(behavior != "offline")
        assert write(patient, route, {**fields, "evidence_card": "visit"}).status_code == 409


def test_expired_changed_or_other_patients_card_never_goes_to_the_organizer(case, monkeypatch):
    store, owner, visit = case
    other = store.publish(owner, plan_data(), uuid4().hex)
    spy = Spy()
    app = create_pilot_app(store.path, origin=ORIGIN, dialogue=spy)
    route = "/api/visits/" + visit["id"] + "/guide"
    with TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as stranger:
        sign_in(patient, visit["access_code"])
        sign_in(stranger, other["access_code"])
        fields = ask(patient, route)
        assert write(stranger, "/api/visits/" + other["id"] + "/guide", fields).status_code == 404
        assert write(patient, route, {**fields, "evidence_card": "visit"}).status_code == 404
        stale = CareHarness().inquire(PRIVATE_QUESTION)
        next(card for part in stale["answers"] for card in part["citations"])["digest"] = "0" * 64
        stale_run = uuid4().hex
        store.save_guide(store.login(visit["access_code"]), visit["id"], 1, stale_run, PRIVATE_QUESTION, "local", stale)
        assert write(patient, route, {**fields, "evidence_run": stale_run}).status_code == 409
        assert spy.turns == []
        assert write(patient, route, fields).is_success
        monkeypatch.setattr("continucare_v2.pilot.local_day", lambda: RELEASE.get(CARD).review_by + timedelta(days=1))
        assert write(patient, route, {**fields, "request_id": uuid4().hex}).status_code == 409
        history = patient.get(route + "?revision=1").json()["entries"]
        hidden = history[0]["result"]["answers"][0]
        assert hidden["citations"] == [] and "过期" in hidden["next_step"]
        assert write(patient, route, fields).json() == history[0]["result"]
        assert len(spy.turns) == 1


@pytest.mark.parametrize("revise", [True, False])
def test_concurrent_organization_checks_plan_on_save_and_reuses_retry(case, revise):
    store, owner, visit = case
    entered, release = Event(), Event()

    class Blocking(Spy):
        def organize(self, turns, *, followup):
            entered.set()
            assert release.wait(5)
            return super().organize(turns, followup=followup)

    spy = Blocking()
    app = create_pilot_app(store.path, origin=ORIGIN, dialogue=spy)
    route = "/api/visits/" + visit["id"] + "/guide"
    with TestClient(app, base_url=ORIGIN) as patient, ThreadPoolExecutor() as pool:
        sign_in(patient, visit["access_code"])
        fields = ask(patient, route)
        pending = pool.submit(write, patient, route, fields)
        try:
            assert entered.wait(5)
            if revise:
                store.replace(owner, visit["id"], 1, False, plan_data())
            retry = pool.submit(write, patient, route, fields)
        finally:
            release.set()
        first, second = pending.result(), retry.result()
        assert first.status_code == second.status_code == (409 if revise else 200)
        assert first.json() == second.json()
        assert len(spy.turns) == 1
        history = patient.get(route + "?revision=1").json()["entries"]
        assert len(history) == (0 if revise else 2)


def test_patient_opens_a_wiki_topic_without_sending_the_unfinished_question(browser, case):
    store, _, visit = case
    chosen = RELEASE.get("home-temperature-recording")
    assert chosen
    with (
        live_url(store.path, "--pilot") as origin,
        browser.new_context(viewport={"width": 320, "height": 800}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(origin + "/preparation#invite=" + visit["access_code"])
        editor = page.get_by_label("我想问", exact=True)
        editor.fill("合成草稿：还有个问题没写完。")
        posts = []
        page.on("request", lambda req: posts.append(req.url) if req.method == "POST" else None)
        page.get_by_text("按主题查随访资料", exact=True).click()
        library = page.locator("#education-library")
        library.get_by_text("家庭观察记录", exact=True).click()
        library.get_by_text(chosen.title, exact=True).click()
        expect(library.get_by_text(chosen.summary, exact=True)).to_be_visible()
        expect(library.get_by_role("link", name=chosen.source_title, exact=False)).to_have_attribute("href", chosen.url)
        expect(library.get_by_text("原文位置 " + chosen.section, exact=False)).to_contain_text("资料版本 " + chosen.version)
        expect(editor).to_have_value("合成草稿：还有个问题没写完。")
        assert not [url for url in posts if url.endswith(("/guide", "/ask-plan", "/checkins"))]
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
