from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_patient_discharge import ORIGIN
from test_patient_discharge import send as submit
from test_patient_entry import team_case

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day


@pytest.mark.parametrize("case", ["committed", "reloaded", "delayed", "same-words", "read-outage"])
def test_patient_can_verify_a_pending_question_without_sending_it_again(tmp_path, browser, case):
    store = PilotStore(tmp_path / "patient-question-receipt.sqlite")
    visit, _, invite, nurse, *_ = team_case(store, local_day())
    session = store.login(invite, role="patient")
    message = "这条合成留言，需要请当班护士核对。"
    action = "/api/visits/" + visit + "/action"
    route = "/api/visits/" + visit + "/question-receipt"
    committed = case in {"committed", "reloaded", "read-outage"}
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 750}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        posts = []
        page.on("request", lambda req: posts.append(req.post_data_json) if req.url.endswith(action)
                and req.method == "POST" else None)
        page.goto(origin + "/preparation#invite=" + invite)
        page.get_by_role("button", name="给随访护士留言", exact=True).click()
        note = page.get_by_label("想请护士确认什么？", exact=True)
        note.fill(message)
        page.evaluate("""config => {
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            if (url !== config.path || options?.method !== "POST") return fetchNow(url, options);
            window.syntheticQuestionRequest = JSON.parse(options.body);
            window.fetch = fetchNow;
            if (config.committed) {
              const actual = await fetchNow(url, options);
              if (!actual.ok) return actual;
            }
            return new Response("{}", {status: 503, headers: {"Content-Type": "application/json"}});
          };
        }""", {"path": action, "committed": committed})
        page.get_by_role("button", name="确认发送", exact=True).click()
        receipt = page.get_by_role("region", name="留言发送结果", exact=True)
        expect(receipt).to_contain_text("留言发送结果待确认")
        original = page.evaluate("window.syntheticQuestionRequest")
        assert original["detail"] == message
        if case == "same-words":
            store.advance(session, visit, 1, 0, uuid4().hex, "ask", message)
        if case == "reloaded":
            page.reload()
            expect(receipt).to_contain_text("留言发送结果待确认", timeout=2_000)
            assert not page.evaluate("(body) => Object.values(sessionStorage).some(value => value.includes(body))", message)
            expect(note).to_have_count(0)
        if case == "read-outage":
            page.evaluate("""path => {
              const fetchNow = window.fetch;
              window.fetch = (url, options) => {
                if (!url.startsWith(path + "?")) return fetchNow(url, options);
                window.fetch = fetchNow;
                return Promise.reject(new Error("合成回执读取中断"));
              };
            }""", route)
        before = len(posts)

        def verify():
            receipt.get_by_role("button", name="核对这次留言", exact=True).click(timeout=2_000)

        verify()
        if case == "read-outage":
            expect(receipt).to_contain_text("暂时无法核对这次留言")
            expect(note).to_have_value(message)
            verify()
        if not committed:
            expect(receipt).to_contain_text("暂未查到这次留言")
            expect(receipt).not_to_contain_text("这条留言已发送")
            if case == "delayed":
                assert not store.detail(nurse, visit)["task"]["events"]
                store.advance(session, visit, 1, 0, UUID(original["request_id"]).hex, "ask", message)
                verify()
        if case != "same-words":
            expect(receipt).to_contain_text("这条留言已发送")
            expect(receipt.locator("time")).to_be_visible()
        assert len(posts) == before
        events = store.detail(nurse, visit)["task"]["events"]
        assert [event["detail"] for event in events if event["action"] == "ask"] == [message]


def test_reloaded_unconfirmed_question_does_not_block_new_help_when_verification_is_unavailable(tmp_path, browser):
    store = PilotStore(tmp_path / "patient-question-after-reload.sqlite")
    visit, _, invite, nurse, *_ = team_case(store, local_day())
    origin_text = "上一条未能送达的合成留言。"
    updated_text = "从当前随访重新发出的合成留言。"
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 750}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        ask = page.get_by_role("button", name="给随访护士留言", exact=True)
        ask.click()
        composer = page.get_by_label("想请护士确认什么？", exact=True)
        composer.fill(origin_text)
        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = (url, options) => {
            if (!url.endsWith("/action") || options?.method !== "POST") return fetchNow(url, options);
            return Promise.reject(new Error("合成留言尚未送达"));
          };
        }""")
        send = page.get_by_role("button", name="确认发送", exact=True)
        send.click()
        receipt = page.get_by_role("region", name="留言发送结果", exact=True)
        expect(receipt).to_contain_text("留言发送结果待确认")
        page.reload()
        expect(receipt).to_be_visible()
        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = (url, options) => url.includes("/question-receipt?")
            ? Promise.reject(new Error("合成回执接口中断")) : fetchNow(url, options);
        }""")
        receipt.get_by_role("button", name="核对这次留言", exact=True).click()
        expect(receipt).to_contain_text("暂时无法核对这次留言")
        expect(receipt.get_by_role("button", name="重试原留言", exact=True)).to_have_count(0)
        receipt.get_by_role("button", name="继续当前随访", exact=True).click()
        expect(ask).to_be_focused()
        ask.click()
        composer.fill(updated_text)
        send.click()
        expect(page.get_by_text("回复会回到这里。", exact=False)).to_be_visible()
        assert [event["detail"] for event in store.detail(nurse, visit)["task"]["events"]
                if event["action"] == "ask"] == [updated_text]


def test_question_receipt_retains_exact_original_after_a_new_revision(tmp_path):
    store = PilotStore(tmp_path / "patient-question-historical-receipt.sqlite")
    _, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    fields = {
        "kind": "check-appointment", "instruction": "合成出院安排。", "contact": "010-55550123",
        "appointment": (local_day() + timedelta(days=4)).isoformat(), "provenance": "合成纸面签署",
    }
    visit = store.publish(doctor, {**fields, "label": "合成患者一"}, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    _, _, other_invite, *_ = team_case(store, local_day())
    app = create_pilot_app(store.path, origin=ORIGIN)
    request_id = str(uuid4())
    path = "/api/visits/" + visit
    route = path + "/question-receipt"
    with TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as other:
        assert submit(patient, "/api/invite", {"code": invite}).is_success
        assert submit(other, "/api/invite", {"code": other_invite}).is_success
        assert submit(patient, path + "/action", {
            "revision": "1", "version": "0", "action": "ask", "detail": "合成原留言。", "request_id": request_id,
        }).is_success
        original = store.detail(nurse, visit)["task"]["events"][0]
        store.replace(doctor, visit, 1, False, {**fields, "instruction": "合成新版安排。"})
        assert patient.get(path).json()["revision"] == 2
        receipt = patient.get(route, params={"request_id": request_id})
        assert receipt.status_code == 200
        assert receipt.json() == {"saved": True, "at": original["occurred_at"]}
        assert receipt.headers["cache-control"] == "no-store"
        assert patient.get(route, params={"request_id": str(uuid4())}).json() == {"saved": False}
        assert other.get(route, params={"request_id": request_id}).status_code == 404
        assert [row["detail"] for row in store.detail(nurse, visit)["task"]["events"]
                if row["action"] == "ask"] == ["合成原留言。"]
