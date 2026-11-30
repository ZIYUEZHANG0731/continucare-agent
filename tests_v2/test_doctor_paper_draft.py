from datetime import timedelta

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server

from continucare_v2.pilot_store import PilotStore, local_day


@pytest.mark.parametrize("composing", [False, True], ids=["ordinary", "chinese-composition"])
def test_doctor_can_finish_a_paper_plan_while_the_ward_list_refreshes(tmp_path, browser, composing):
    store = PilotStore(tmp_path / "new-paper-plan.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    chosen_id, _ = store.issue_staff("合成初始责任护士", "nurse")
    day = (local_day() + timedelta(days=4)).isoformat()
    data = {
        "label": "合成纸面病例", "nurse": chosen_id, "kind": "check-appointment", "appointment": day,
        "instruction": "已检查合成纸面说明，请带原出院记录。", "provenance": "演练用纸面预约单",
        "contact": "010-55550123，工作日 9-17 点",
    }
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 390, "height": 780}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        page.goto(origin)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        form = page.locator("form").filter(has=page.get_by_role("button", name="签署纸质安排并交给护士"))
        expect(form).to_be_visible()
        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = (url, options) => {
            if (url !== "/api/visits" || options?.method) return fetchNow(url, options);
            window.fetch = fetchNow;
            return new Promise(resolve => {
              window.releaseRosterRead = () => resolve(fetchNow(url, options));
              document.documentElement.dataset.rosterHeld = "1";
            });
          };
        }""")
        page.get_by_role("button", name="立即更新", exact=True).click()
        expect(page.locator("html")).to_have_attribute("data-roster-held", "1")
        for key, value in data.items():
            field = form.locator(f'[name="{key}"]')
            if key in {"nurse", "kind"}:
                field.select_option(value)
            else:
                field.fill(value)
        note = form.locator('[name="instruction"]')
        note.focus()
        note.evaluate("node => node.setSelectionRange(2, 8, 'backward')")
        if composing:
            note.evaluate("""node => {
              node.dataset.originalPaperInput = "1";
              node.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true }));
            }""")
        store.issue_staff("合成新入岗护士", "nurse")
        with page.expect_response(lambda response: response.url == origin + "/api/visits" and response.request.method == "GET") as refresh:
            page.evaluate("window.releaseRosterRead()")
        assert refresh.value.ok
        expect(page.get_by_role("button", name="立即更新", exact=True)).to_be_enabled()
        if composing:
            expect(note).to_have_attribute("data-original-paper-input", "1")
            expect(form.get_by_role("option", name="合成新入岗护士")).to_have_count(0)
            note.evaluate("""node => {
              node.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true }));
              node.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true }));
              setTimeout(() => document.documentElement.dataset.secondComposition = "1", 0);
            }""")
            expect(page.locator("html")).to_have_attribute("data-second-composition", "1")
            expect(note).to_have_attribute("data-original-paper-input", "1")
            expect(form.get_by_role("option", name="合成新入岗护士")).to_have_count(0)
            note.evaluate('node => node.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true }))')
        expect(form.get_by_role("option", name="合成新入岗护士")).to_have_count(1)
        for key, value in data.items():
            expect(form.locator(f'[name="{key}"]')).to_have_value(value)
        expect(note).to_be_focused()
        assert note.evaluate("node => [node.selectionStart, node.selectionEnd, node.selectionDirection]") == [2, 8, "backward"]

        page.get_by_role("heading", name="复诊与转交", exact=True).focus()
        store.issue_staff("合成下一次轮询护士", "nurse")
        expect(form.get_by_role("option", name="合成下一次轮询护士")).to_have_count(1, timeout=8_500)
        expect(note).to_have_value(data["instruction"])
        with page.expect_response(lambda response: response.url == origin + "/api/visits" and response.request.method == "POST") as saved:
            form.get_by_role("button", name="签署纸质安排并交给护士").click()
        assert saved.value.ok
        assert {key: saved.value.request.post_data_json[key] for key in data} == data
        expect(page.get_by_role("heading", name=data["label"])).to_be_visible()
        page.get_by_role("button", name="返回计划列表", exact=True).click()
        expect(form.locator('[name="label"]')).to_have_value("")
        expect(form.locator('[name="instruction"]')).to_have_value("")
