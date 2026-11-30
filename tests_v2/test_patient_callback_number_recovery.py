from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_entry import team_case


def test_patient_can_resume_callback_number_settings_after_lost_reads_and_receipts(browser, cadence):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, *_ = team_case(store, day, scheduler, fields)
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
    ):
        phone = device.new_page()
        phone.goto(origin + "/preparation#invite=" + invite)
        entrance = phone.get_by_text("我的回访号码", exact=True)
        expect(entrance).to_be_visible()
        phone.evaluate("""() => {
          const originalFetch = window.fetch;
          const originalTimeout = window.setTimeout;
          window.setTimeout = (handler, ms, ...args) => originalTimeout(handler, ms === 12000 ? 350 : ms, ...args);
          window.numberFaults = { reads: 0, writes: [], drop: true, saved: false };
          const stall = signal => new Promise((_, reject) => {
            signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
          });
          window.fetch = async (url, options) => {
            if (!url.endsWith("/callback-contact")) return originalFetch(url, options);
            if (!options.method) {
              if (++window.numberFaults.reads === 1) return stall(options.signal);
              return originalFetch(url, options);
            }
            window.numberFaults.writes.push(JSON.parse(options.body));
            const server = await originalFetch(url, options);
            if (!window.numberFaults.drop) return server;
            window.numberFaults.drop = false;
            window.numberFaults.saved = server.ok;
            return stall(options.signal);
          };
        }""")
        entrance.click()
        panel = phone.locator(".callback-contact-settings")
        expect(panel.get_by_role("status")).to_contain_text("暂时无法读取", timeout=2_000)
        expect(phone.locator('#followup-contact a[href^="tel:"]')).not_to_have_count(0)
        panel.get_by_role("button", name="重新核对回访号码", exact=True).click()
        number = panel.get_by_label("可接听回访的号码", exact=True)
        number.fill("010-55558123")
        panel.get_by_label("我同意本次随访护士使用这个号码回拨").check()
        panel.get_by_role("button", name="保存回访号码", exact=True).click()
        expect(panel.get_by_role("status")).to_contain_text("保存结果待确认", timeout=2_000)
        assert phone.evaluate("window.numberFaults.saved")
        assert not phone.evaluate("""() => [sessionStorage, localStorage].some(storage =>
          Object.values(storage).some(value => value.includes("55558123")))""")
        entrance.click()
        entrance.click()
        expect(number).to_have_value("010-55558123")
        panel.get_by_role("button", name="核对本次登记", exact=True).click()
        expect(panel.get_by_role("status")).to_have_text("回访号码已保存。")
        expect(panel.get_by_text("8123", exact=True)).to_be_visible()
        commands = phone.evaluate("window.numberFaults.writes")
        assert len(commands) == 2 and commands[0] == commands[1]
        with store.tx() as db:
            assert db.execute("SELECT generation FROM followup_callback_contacts WHERE visit_id=?",
                              (visit,)).fetchone()[0] == 1

        phone.evaluate("window.numberFaults.drop = true")
        replacement = panel.get_by_label("更换回访号码", exact=True)
        replacement.fill("010-55558756")
        panel.get_by_label("我同意本次随访护士使用这个号码回拨").check()
        panel.get_by_role("button", name="保存回访号码", exact=True).click()
        expect(panel.get_by_role("status")).to_contain_text("保存结果待确认", timeout=2_000)
        expect(panel).to_contain_text("上次确认尾号 8123")
        expect(panel).not_to_contain_text("已保存尾号 8123")
        panel.get_by_role("button", name="核对本次登记", exact=True).click()
        expect(panel).to_contain_text("已保存尾号 8756")
        commands = phone.evaluate("window.numberFaults.writes")
        assert len(commands) == 4 and commands[2] == commands[3] and commands[0] != commands[2]
        with store.tx() as db:
            assert db.execute("SELECT generation FROM followup_callback_contacts WHERE visit_id=?",
                              (visit,)).fetchone()[0] == 2
