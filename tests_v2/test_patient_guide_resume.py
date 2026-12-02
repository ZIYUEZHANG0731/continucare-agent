import re
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_patient_evidence_sequences import KIDNEY, LUNG, SAME_TURN

from continucare_v2.pilot_store import PilotStore, local_day

VISIT_FIELDS = {
    "kind": "check-appointment", "label": "合成资料续问", "instruction": "合成出院准备。",
    "provenance": "合成签署", "contact": "010-55550123",
}


@pytest.mark.parametrize("change", ["reload", "missing-history", "other-account", "new-revision"])
def test_patient_refresh_restores_the_chosen_citation_only_for_the_matching_context(browser, tmp_path, change):
    store = PilotStore(tmp_path / "guide-resume.sqlite")
    _, code = store.coordinator("合成资料签署人")
    owner = store.login(code)
    fields = {**VISIT_FIELDS, "appointment": (local_day() + timedelta(days=5)).isoformat()}
    first = store.publish(owner, fields, uuid4().hex)
    other = store.publish(owner, {**fields, "label": "另一份合成随访"}, uuid4().hex)
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.set_default_timeout(5_000)
        page.goto(origin + "/preparation#invite=" + first["access_code"])
        question = page.get_by_label("我想问", exact=True)
        ask = page.get_by_role("button", name="提问", exact=True)

        def lookup(text):
            question.fill(text)
            with page.expect_response(lambda response: response.url.endswith("/guide") and response.request.method == "POST") as response:
                ask.click()
            return response.value

        kidney = lookup(KIDNEY)
        old = kidney.request.post_data_json["request_id"]
        assert kidney.json()["answers"][0]["citations"][0]["reference"] == "ckd-followup"
        history = page.locator("#patient-guide-history")
        opened = history.locator("details.pilot-run[open] > summary")
        expect(opened).to_have_text(KIDNEY)
        if change == "reload":
            page.evaluate("""() => {
              const fetchGuide = window.fetch;
              window.fetch = async (url, options) => {
                const response = await fetchGuide(url, options);
                if (response.ok && String(url).includes("/guide?revision=") && !options?.method) {
                  window.fetch = fetchGuide;
                  await new Promise(resolve => { window.releaseGuideHistory = resolve; });
                }
                return response;
              };
            }""")
        lungs = lookup(LUNG)
        assert lungs.json()["answers"][0]["citations"][0]["reference"] == "copd-followup"
        if change == "reload":
            page.wait_for_function("typeof window.releaseGuideHistory === 'function'")
            expect(opened).to_have_text(KIDNEY)
            expect(history.get_by_text(LUNG, exact=True)).to_have_count(0)
            page.evaluate("window.releaseGuideHistory()")
        expect(opened).to_have_text(LUNG)
        history.get_by_text(KIDNEY, exact=True).first.click()
        history.get_by_role("button", name=re.compile("追问这条资料.*慢性肾脏病")).click()
        context = page.locator("#guide-source-context")
        expect(context).to_contain_text("接着问")
        expect(context).to_contain_text("慢性肾脏病")
        assert not page.evaluate("""() => Object.values(sessionStorage).some(value => value.includes("慢性肾病"))""")

        if change == "missing-history":
            page.evaluate("(id) => sessionStorage.setItem('syntheticGuideOmission', id)", old)
            page.add_init_script("""(() => {
              const request = window.fetch;
              const omit = sessionStorage.getItem("syntheticGuideOmission");
              window.fetch = async (path, options) => {
                const response = await request(path, options);
                if (!/\\/api\\/visits\\/[a-f0-9]{32}$/.test(path) || !response.ok) return response;
                const data = await response.json();
                if (Array.isArray(data.guide)) data.guide = data.guide.filter(item => item.id !== omit);
                return new Response(JSON.stringify(data), {status: response.status, headers: response.headers});
              };
            })()""")
        if change == "new-revision":
            revision = {key: value for key, value in fields.items() if key != "label"}
            store.replace(owner, first["id"], 1, False, {**revision, "instruction": "新版合成安排。"})
        if change == "other-account":
            page.goto(origin + "/preparation#invite=" + other["access_code"])
            expect(page.get_by_role("heading", name="另一份合成随访", exact=True)).to_be_visible()
        else:
            page.reload()

        if change == "reload":
            expect(context).to_contain_text("慢性肾脏病", timeout=2_500)
        elif change == "missing-history":
            expect(context).to_contain_text("重新选一条资料", timeout=2_500)
        else:
            expect(context).to_be_empty()
        result = lookup(SAME_TURN)
        sent = result.request.post_data_json
        cards = result.json()["answers"][0]["citations"]
        if change == "reload":
            assert (sent["evidence_run"], sent["evidence_card"]) == (old, "ckd-followup")
            assert [card["reference"] for card in cards] == ["ckd-followup"]
        else:
            assert "evidence_run" not in sent and not cards
