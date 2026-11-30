import json

from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, interrupt_report, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared synthetic clock
from test_patient_entry import team_case

from continucare_v2.pilot_store import PilotStore, local_day

SAVED_MARKERS = """() => Object.entries(localStorage).filter(([key]) => key.startsWith('continu-report-status/'))"""


def pause_before_delivery(page):
    page.evaluate("""() => {
      const real = window.fetch;
      window.fetch = async (url, options) => {
        if (options?.method === 'POST' && url.endsWith('/checkins')) {
          const {method, headers, body} = options;
          window.syntheticDelayedReport = {url, options: {method, headers, body}};
          throw new TypeError('synthetic connection closed before delivery');
        }
        return real(url, options);
      };
    }""")


def close_and_reopen(page, context, origin):
    page.close()
    new = context.new_page()
    new.goto(origin + "/preparation")
    return new


def test_close_page_after_explicit_submit_recovers_exact_receipt_or_closes_delayed_post(browser, tmp_path):
    store = PilotStore(tmp_path / "reopen-after-report.sqlite")
    visit, _, invitation, nurse, _, _ = team_case(store, local_day())
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 690}, has_touch=True, locale="zh-CN",
    ) as phone:
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invitation)
        note = page.get_by_label("想告诉护士的变化", exact=True)
        text = "合成近况，第一次已经送到。"
        note.fill(text)
        assert page.evaluate(SAVED_MARKERS) == []
        interrupt_report(page, "/checkins", lose_receipt=True)
        page.get_by_role("button", name="提交近况", exact=True).click()
        expect(page.get_by_role("region", name="本次近况提交")).to_contain_text("提交结果待确认")
        first_id = page.evaluate("window.syntheticStoredReport")
        markers = page.evaluate(SAVED_MARKERS)
        assert len(markers) == 1
        assert all(value not in str(markers) for value in (text, visit, invitation, first_id))
        assert "trend" not in str(markers)
        assert "report_receipt_owner" not in store.overview(nurse) and "report_receipt_scope" not in store.detail(nurse, visit)

        page.close()
        page = phone.new_page()
        page.add_init_script("""(() => {
          const real = window.fetch;
          window.fetch = async (path, options) => {
            const response = await real(path, options);
            if (path.endsWith('/checkins') && !options?.method && response.ok) {
              const body = await response.json();
              body.entries = body.entries.filter(entry => entry.id !== OMIT);
              return new Response(JSON.stringify(body), {status: response.status, headers: response.headers});
            }
            return response;
          };
        })()""".replace("OMIT", json.dumps(first_id)))
        page.goto(origin + "/preparation")
        assert page.evaluate("sessionStorage.getItem('continu-report-receipt')") is None
        receipt = page.get_by_role("region", name="本次近况提交")
        expect(receipt).to_contain_text("上次提交已记录")
        expect(receipt).to_be_focused()
        capture(page, "reopened-phone-can-identify-exact-confirmed-report", full_page=False)
        with page.expect_response(lambda response: response.url.endswith("/checkins?include=" + first_id)) as targeted:
            receipt.get_by_role("button", name="查看这条近况").click()
        assert targeted.value.ok
        original = page.locator("#checkin-" + first_id)
        expect(original).to_be_focused()
        expect(original).to_contain_text(text)
        assert page.evaluate(SAVED_MARKERS) == []
        assert [item["id"] for item in store.checkins(nurse, visit)["entries"]] == [first_id]

        note = page.get_by_label("想告诉护士的变化", exact=True)
        note.fill("合成的未送达近况，等待核对。")
        pause_before_delivery(page)
        page.get_by_role("button", name="提交近况", exact=True).click()
        expect(receipt).to_contain_text("提交结果待确认")
        delayed = page.evaluate("window.syntheticDelayedReport")
        page = close_and_reopen(page, phone, origin)
        receipt = page.get_by_role("region", name="本次近况提交")
        expect(receipt).to_contain_text("暂未查到这次提交")
        expect(receipt).to_contain_text("未送达的文字需要重填")
        expect(page.get_by_label("想告诉护士的变化", exact=True)).to_have_value("")
        capture(page, "reopened-phone-can-safely-close-an-undelivered-report", full_page=False)
        receipt.get_by_role("button", name="结束这次提交并重新填写").click()
        expect(page.get_by_label("想告诉护士的变化", exact=True)).to_be_focused()
        result = page.evaluate("""async ({url, options}) => (await fetch(url, options)).status""", delayed)
        assert result == 409 and page.evaluate(SAVED_MARKERS) == []
        assert [item["id"] for item in store.checkins(nurse, visit)["entries"]] == [first_id]
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


def test_other_tab_keeps_its_draft_and_an_overnight_reopen_keeps_original_day(browser, cadence):
    schedule, move, scheduler = cadence
    today = move(0, 8).date()
    store = scheduler.store
    visit, _, invitation, nurse, _, _ = team_case(store, today, scheduler, schedule)
    move(0, 23, 52)
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 390, "height": 800},
    ) as phone:
        first = phone.new_page()
        first.goto(origin + "/preparation#invite=" + invitation)
        expect(first.get_by_role("heading", name="验收用随访")).to_be_visible()
        already_open = phone.new_page()
        already_open.goto(origin + "/preparation")
        note = already_open.get_by_label("想告诉护士的变化", exact=True)
        fresh = "另一页还在编辑的合成近况。"
        note.fill(fresh)
        first.get_by_label("想告诉护士的变化", exact=True).fill("第一份尚未送达的合成近况。")
        pause_before_delivery(first)
        first.get_by_role("button", name="提交近况", exact=True).click()
        expect(first.get_by_role("region", name="本次近况提交")).to_contain_text("提交结果待确认")
        already_open.bring_to_front()
        already_open.get_by_role("button", name="提交近况", exact=True).click()
        pending = already_open.get_by_role("region", name="本次近况提交")
        expect(pending).to_contain_text("这页新填写的近况还在")
        expect(note).to_have_value(fresh)
        assert store.checkins(nurse, visit)["entries"] == []
        assert len(already_open.evaluate(SAVED_MARKERS)) == 1

        first.close()
        already_open.close()
        move(1, 10, 15)
        reopened = phone.new_page()
        reopened.goto(origin + "/preparation")
        pending = reopened.get_by_role("region", name="本次近况提交")
        expect(pending).to_contain_text("暂未查到这次提交")
        pending.get_by_role("button", name="结束这次提交并重新填写").click()
        submit = reopened.get_by_role("button", name="提交近况", exact=True)
        expect(submit).to_be_disabled()
        reopen_as_extra = reopened.get_by_role("button", name="作为独立近况继续", exact=True)
        reopen_as_extra.click()
        expect(reopened.get_by_text("将补记 " + today.isoformat() + " 填写的近况。今天的签到可以另填。")).to_be_visible()
        assert store.checkins(nurse, visit)["entries"] == []


def test_reopened_receipts_are_patient_scoped_and_explicit_logout_clears_them(browser, tmp_path):
    store = PilotStore(tmp_path / "reopen-scoped.sqlite")
    _, _, first_invite, _, _, _ = team_case(store, local_day())
    _, _, second_invite, _, _, _ = team_case(store, local_day())
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 390, "height": 800}, locale="zh-CN",
    ) as phone:
        page = phone.new_page()
        entry = origin + "/preparation#invite="
        page.goto(entry + first_invite)

        def leave_pending(current):
            current.get_by_label("想告诉护士的变化", exact=True).fill("合成待核对的近况。")
            pause_before_delivery(current)
            current.get_by_role("button", name="提交近况", exact=True).click()
            expect(current.get_by_role("region", name="本次近况提交")).to_contain_text("提交结果待确认")

        leave_pending(page)
        original = page.evaluate(SAVED_MARKERS)
        assert len(original) == 1
        page.close()
        page = phone.new_page()
        lookups = []
        page.on("request", lambda request: lookups.append(request) if request.url.endswith("/checkin-receipt") else None)
        page.goto(entry + second_invite)
        expect(page.get_by_role("heading", name="验收用随访")).to_be_visible()
        expect(page.get_by_role("region", name="本次近况提交")).to_have_count(0)
        assert lookups == []
        assert page.evaluate(SAVED_MARKERS) == original

        page.goto(entry + first_invite)
        expect(page.get_by_role("region", name="本次近况提交")).to_contain_text("暂未查到这次提交")
        page.get_by_role("button", name="退出", exact=True).click()
        expect(page.get_by_role("heading", name="查看我的复诊安排")).to_be_visible()
        assert page.evaluate(SAVED_MARKERS) == []
        page.goto(entry + first_invite)
        leave_pending(page)
        page.evaluate("""() => {
          const key = Object.keys(localStorage).find(key => key.startsWith('continu-report-status/'));
          const [_, day, mode] = localStorage.getItem(key).split(':');
          localStorage.setItem(key, [Date.now()-1, day, mode].join(':'));
        }""")
        page = close_and_reopen(page, phone, origin)
        expect(page.get_by_role("heading", name="验收用随访")).to_be_visible()
        expect(page.get_by_role("region", name="本次近况提交")).to_have_count(0)
        assert page.evaluate(SAVED_MARKERS) == []
