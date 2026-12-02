from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared controlled clock

from continucare_v2.pilot_store import local_day


@pytest.mark.parametrize("changed", [False, True], ids=["same-evidence", "changed-evidence"])
def test_doctor_refresh_keeps_focus_only_for_current_trend_evidence(browser, cadence, changed):
    fields, move, scheduler = cadence
    store = scheduler.store
    today = local_day()
    _, doctor_key = store.issue_staff("合成复核医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成值班护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    move(-2, 8)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成复核病例", "instruction": "合成出院计划。",
        "provenance": "合成签署", "appointment": (today + timedelta(days=3)).isoformat(), "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    assert isinstance(visit, str)
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invitation, role="patient")
    scheduler.sign(doctor, visit, {**fields, "starts": (today - timedelta(days=2)).isoformat(),
                                   "ends": (today - timedelta(days=1)).isoformat()})
    move(-2, 10)
    store.record_checkin(patient, visit, 1, "worse", "合成第一天变化。", uuid4().hex)
    move(-1, 10)
    second = store.record_checkin(patient, visit, 1, "worse", "合成第二天变化。", uuid4().hex)
    move(0, 10)
    path = "/api/visits/" + visit

    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 414, "height": 896},
    ) as office:
        page = office.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        panel = page.get_by_role("region", name="连续变化复核", exact=True)
        editor = panel.get_by_label("如需回复患者，可写在这里")
        expect(editor).to_be_visible()
        page.evaluate("""path => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            const response = await realFetch(url, options);
            if (url === path && !options?.method) {
              window.fetch = realFetch;
              await new Promise(resolve => {
                window.releaseTrendRefresh = resolve;
                document.documentElement.dataset.trendPlanRead = "held";
              });
            }
            return response;
          };
        }""", path)
        reload = page.get_by_role("button", name="更新计划", exact=True)
        reload.click()
        expect(page.locator("html")).to_have_attribute("data-trend-plan-read", "held")
        draft = "医生在页面刷新期间填写的合成草稿。"
        editor.fill(draft)
        editor.evaluate("node => { node.setSelectionRange(3, 8, 'backward'); window.priorTrendEditor = node; }")
        expect(editor).to_be_focused()
        if changed:
            store.amend_checkin(patient, visit, second, "", "same", "合成患者更正。", uuid4().hex)

        with page.expect_response("**" + path + "/checkins") as loaded:
            page.evaluate("window.releaseTrendRefresh()")
        assert loaded.value.ok
        expect(reload).to_be_enabled()
        expect(editor).to_have_value(draft)
        assert not editor.evaluate("node => node === window.priorTrendEditor")
        if changed:
            expect(panel.get_by_text("合成患者更正。", exact=True)).to_be_visible()
            expect(panel.get_by_text("患者更新了近况。", exact=False)).to_be_visible()
            expect(panel.get_by_role("button", name="确认复核", exact=True)).to_be_disabled()
            expect(editor).not_to_be_focused()
        else:
            expect(editor).to_be_focused()
            assert editor.evaluate("node => [node.selectionStart, node.selectionEnd, node.selectionDirection]") == [3, 8, "backward"]
            expect(panel.get_by_role("button", name="确认复核", exact=True)).to_be_enabled()
