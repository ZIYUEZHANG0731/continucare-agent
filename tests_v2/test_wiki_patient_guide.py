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


def test_retired_sources_keep_receipt_metadata_and_new_editions_can_be_organized(case):
    store, _, visit = case
    spy = Spy()
    app = create_pilot_app(store.path, origin=ORIGIN, dialogue=spy)
    route = "/api/visits/" + visit["id"]
    question = "复诊前要准备什么？"
    retired = "https://medlineplus.gov/ency/patientinstructions/000860.htm"
    old = CareHarness().inquire(question, allow_model=False)
    [old_card] = old["answers"][0]["citations"]
    old_card.update(url=retired, version="2026.11.5", digest="0" * 64, summary="合成的退役摘要占位符")
    old_run = uuid4().hex
    token = store.login(visit["access_code"])
    store.save_guide(token, visit["id"], 1, old_run, question, "local", old)
    old_reference = {"evidence_run": old_run, "evidence_card": "visit"}

    with TestClient(app, base_url=ORIGIN) as patient:
        sign_in(patient, visit["access_code"])
        history = patient.get(route + "/guide?revision=1").json()["entries"]
        [archived] = history[0]["result"]["answers"][0]["citations"]
        assert (archived["url"], archived["version"], archived["archived"]) == (retired, "2026.11.5", "retired")
        assert "summary" not in archived
        fields = {"mode": "public", "question": "", "revision": "1"}
        assert write(patient, route + "/guide", {**fields, **old_reference, "request_id": uuid4().hex}).status_code == 409
        local = {"mode": "local", "question": "那要怎么准备？", "request_id": uuid4().hex}
        stale = write(patient, route + "/guide", {**fields, **old_reference, **local})
        assert stale.is_success and stale.json()["answers"][0]["citations"] == []
        assert "重新提问" in stale.json()["answers"][0]["next_step"]
        assert spy.turns == []

        for card_id, wording in (
            ("visit", question), ("symptom-log", "复诊时症状记录怎么写？"), ("discharge", "出院计划怎么看？"),
        ):
            topic = patient.get(route + f"/education/{card_id}?revision=1")
            assert topic.is_success and topic.json()["version"] == "2026.12.6"
            assert "medlineplus.gov" not in topic.json()["url"]
            current_run = uuid4().hex
            current = write(patient, route + "/guide", {
                **fields, "mode": "local", "question": wording, "request_id": current_run,
            })
            assert current.is_success, current.text
            assert current.json()["answers"][0]["citations"][0] == topic.json()
            organized = write(patient, route + "/guide", {
                **fields, "request_id": uuid4().hex, "evidence_run": current_run, "evidence_card": card_id,
            })
            assert organized.is_success, organized.text
            assert organized.json()["answers"][0]["citations"] == [topic.json()]
            turns, followup = spy.turns[-1]
            assert followup and turns[0]["evidence"][0]["summary"] == topic.json()["summary"]
        assert len(spy.turns) == 3


def test_patient_history_shows_retired_citation_without_continuation(browser, case):
    store, _, visit = case
    card = RELEASE.get("visit")
    question = "复诊前要准备什么？"
    old = CareHarness().inquire(question, allow_model=False)
    [source] = old["answers"][0]["citations"]
    retired_url = "https://medlineplus.gov/ency/patientinstructions/000860.htm"
    source.update(url=retired_url, version="2026.11.5", digest="0" * 64, summary="合成的退役摘要占位符")
    store.save_guide(store.login(visit["access_code"]), visit["id"], 1, uuid4().hex, question, "local", old)

    with (
        stub_api(lambda *_args: (503, {})) as upstream,
        live_url(store.path, "--pilot", "--dialogue-model", "compatible", "--model-base-url", upstream + "/v1", "--model",
                 "synthetic-organizer") as address,
        browser.new_context(viewport={"width": 320, "height": 800}) as device,
    ):
        page = device.new_page()
        page.goto(address + "/preparation#invite=" + visit["access_code"])
        history = page.locator("#patient-guide-history")
        old_run = history.locator(".pilot-run").first
        expect(old_run).to_contain_text("这条资料已下线")
        expect(old_run.get_by_role("link", name=card.title, exact=False)).to_have_attribute("href", retired_url)
        old_run.get_by_text("核对出处与版本", exact=True).click()
        expect(old_run.get_by_text("资料版本 2026.11.5", exact=False)).to_be_visible()
        expect(old_run.get_by_text("合成的退役摘要占位符")).to_have_count(0)
        expect(old_run.get_by_role("button", name="追问这条资料", exact=False)).to_have_count(0)
        expect(old_run.get_by_role("button", name="联网整理这条资料", exact=False)).to_have_count(0)

        page.get_by_text("按主题查随访资料", exact=True).click()
        library = page.locator("#education-library")
        library.get_by_text("就诊、出院与联系渠道", exact=True).click()
        library.get_by_text(card.title, exact=True).click()
        expect(library.get_by_role("link", name=card.source_title, exact=False)).to_have_attribute("href", card.url)
        expect(library.get_by_text(card.credit, exact=True)).to_be_visible()
        expect(library.get_by_role("link", name="查看资料使用说明", exact=True)).to_have_attribute("href", card.reuse_policy)
        expect(library.get_by_text("资料版本 " + card.version, exact=False)).to_be_visible()


@pytest.mark.parametrize(("card_id", "question", "retired_url"), [
    ("home-glucose-recording", "家庭指尖血糖怎么记？", "https://wjw.beijing.gov.cn/bmfw_20143/jkzs/jksh/202211/t20221116_2860488.html"),
    ("home-temperature-recording", "家里用体温计测完了，随访要记下什么？",
     "https://www.zhoukou.gov.cn/page_pc/zwgk/zdlygk/shgysy/jbylws/jkkp/article26aac295aee94bdebbee92e355b96e58.html"),
    ("home-peak-flow-recording", "家里测过峰流速，怎么记给护士？", "https://www.pumch.cn/detail/14051.html"),
    ("home-oxygen-recording", "家里用指夹血氧仪测过，血氧饱和度怎么记给护士？",
     "https://www.btch.edu.cn/xxdt/mtbd/1c4086cc11e7461ba5d7c2d0e07b9fea.htm"),
    ("wound-observation-recording", "术后切口怎么记？", "https://wjw.beijing.gov.cn/bmfw_20143/jkzs/jksh/202609/t20260915_4864560.html"),
    ("heart-failure-weight", "已经确诊心衰，实际称到的体重怎么记？",
     "https://wjw.beijing.gov.cn/bmfw_20143/jkzs/jksh/202611/t20261126_4958625.html"),
])
def test_replaced_recording_source_retires_the_old_receipt_on_the_patient_api(case, card_id, question, retired_url):
    from dataclasses import replace

    store, _, visit = case
    spy = Spy()
    app = create_pilot_app(store.path, origin=ORIGIN, dialogue=spy)
    route = "/api/visits/" + visit["id"]
    card = RELEASE.get(card_id)
    old = CareHarness().inquire(question, allow_model=False)
    [source] = old["answers"][0]["citations"]
    expired = replace(card, url=retired_url, summary="合成的退役记录文本", version="2026.12.5", digest="0" * 64)
    source.update(expired.public())
    assert not expired.active(card.checked_on)
    request = uuid4().hex
    store.save_guide(store.login(visit["access_code"]), visit["id"], 1, request, question, "local", old)
    with TestClient(app, base_url=ORIGIN) as patient:
        sign_in(patient, visit["access_code"])
        history = patient.get(route + "/guide?revision=1").json()["entries"]
        [archived] = history[0]["result"]["answers"][0]["citations"]
        assert (archived["url"], archived["version"], archived["archived"]) == (retired_url, "2026.12.5", "retired")
        assert "summary" not in archived
        organizer = {"mode": "public", "question": "", "revision": "1", "evidence_card": card_id}
        result = write(patient, route + "/guide", {**organizer, "evidence_run": request, "request_id": uuid4().hex})
        assert result.status_code == 409 and spy.turns == []
        current_run = uuid4().hex
        current = write(patient, route + "/guide", {
            "mode": "local", "question": question, "revision": "1", "request_id": current_run,
        })
        assert current.is_success, current.text
        [citation] = current.json()["answers"][0]["citations"]
        topic = patient.get(route + f"/education/{card_id}?revision=1")
        assert topic.is_success and topic.json() == citation
        assert citation["url"] == card.url and citation["version"] == "2026.12.7"
        assert citation["credit"] == card.credit and citation["reuse_policy"] == card.reuse_policy
        cloud = write(patient, route + "/guide", {**organizer, "evidence_run": current_run, "request_id": uuid4().hex})
        assert cloud.is_success and cloud.json()["answers"][0]["citations"] == [citation]
        [(turns, followup)] = spy.turns
        assert followup and turns[0]["evidence"] == [{"id": card_id, "title": card.title, "summary": card.summary}]
