from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server

from continucare_v2.pilot_store import PilotStore, local_day


@pytest.mark.parametrize("outage", ["write-committed", "write-unreached", "read-body"])
def test_terminal_handoff_deadline_preserves_the_exact_receipt_and_unblocks_other_cases(tmp_path, browser, outage):
    store = PilotStore(tmp_path / "synthetic-handoff.sqlite")
    _, doctor_code = store.issue_staff("合成负责医生", "doctor")
    nurse_id, _ = store.issue_staff("合成当班护士", "nurse")
    next_nurse, _ = store.issue_staff("合成接班护士", "nurse")
    _, terminal_code = store.issue_staff("合成医院终端", "terminal")
    doctor = store.login(doctor_code)
    cases = []
    for label in ("合成第一份随访", "合成第二份随访"):
        cases.append(store.publish(doctor, {
            "kind": "check-appointment", "label": label, "provenance": "合成签发", "instruction": "合成出院安排。",
            "contact": "科室电话见出院小结", "appointment": (local_day() + timedelta(days=4)).isoformat(),
        }, uuid4().hex, nurse=nurse_id)["id"])

    def transfers():
        with store.tx() as db:
            return [tuple(row) for row in db.execute(
                "SELECT visit_id,new_owner FROM followup_staff_transfers ORDER BY sequence",
            )]

    with voice_browser_server(store.path, None) as address, browser.new_context(viewport={"width": 1200, "height": 850}) as ctx:
        page = ctx.new_page()
        page.clock.install()
        page.goto(address)
        page.get_by_label("访问码", exact=True).fill(terminal_code)
        page.get_by_role("button", name="进入工作区").click()
        expect(page.locator("#staffing-" + cases[0])).to_have_text("合成负责医生 · 合成当班护士")

        def handoff_controls(case):
            card = page.locator('details[data-desk-visit="' + case + '"]').filter(has_text="交接给另一位护士")
            card.get_by_text("交接给另一位护士", exact=True).click()
            card.get_by_label("接手护士").select_option(next_nurse)
            return card

        first = handoff_controls(cases[0])
        assert "undefined" not in first.inner_text() and "false" not in first.inner_text()
        page.evaluate("""({ outage, caseId }) => {
          const realFetch = window.fetch;
          let wrote = false;
          const hold = signal => {
            document.documentElement.dataset.handoffHeld = 'true';
            return stop(signal);
          };
          const stop = signal => new Promise((resolve, reject) => {
            const abort = () => reject(new DOMException('Synthetic broken connection', 'AbortError'));
            if (signal?.aborted) abort();
            else signal?.addEventListener('abort', abort, { once: true });
          });
          window.handoffWrites = [];
          window.fetch = async (url, options) => {
            if (url === '/api/terminal/reassign') {
              const fields = JSON.parse(options.body);
              window.handoffWrites.push(fields);
              if (fields.visit !== caseId || wrote) return realFetch(url, options);
              wrote = true;
              if (outage === 'write-unreached') return hold(options.signal);
              const response = await realFetch(url, options);
              if (!response.ok) throw new Error('Synthetic fixture expected one saved handoff');
              if (outage === 'read-body') return response;
              return hold(options.signal);
            }
            if (outage !== 'read-body' || !wrote || document.documentElement.dataset.handoffHeld || url !== '/api/terminal'
                || options.headers?.['If-None-Match']) return realFetch(url, options);
            const response = await realFetch(url, options);
            return { status: response.status, ok: response.ok, headers: response.headers, json: () => hold(options.signal) };
          };
        }""", {"outage": outage, "caseId": cases[0]})
        first.get_by_role("button", name="确认交接", exact=True).click()
        expect(page.locator("html")).to_have_attribute("data-handoff-held", "true")
        assert transfers() == ([] if outage == "write-unreached" else [(cases[0], next_nurse)])
        page.clock.fast_forward(13_000)
        pending = first.get_by_role("status")
        expected = "交接已保存，列表暂时无法更新。" if outage == "read-body" else "交接结果待确认。"
        expect(pending).to_contain_text(expected, timeout=3000)
        expect(pending).to_be_focused()
        if outage == "read-body":
            first.get_by_role("button", name="读取最新责任人", exact=True).click()
            expect(page.locator("#staffing-" + cases[0])).to_have_text("合成负责医生 · 合成接班护士")
        other = handoff_controls(cases[1])
        other.get_by_role("button", name="确认交接", exact=True).click()
        expect(page.locator("#staffing-" + cases[1])).to_have_text("合成负责医生 · 合成接班护士")
        if outage != "read-body":
            first.get_by_role("button", name="重试原交接", exact=True).click()
        expect(page.locator("#staffing-" + cases[0])).to_have_text("合成负责医生 · 合成接班护士")
        sent = page.evaluate("(id) => window.handoffWrites.filter(write => write.visit === id)", cases[0])
        if outage == "read-body":
            assert len(sent) == 1
        else:
            assert len(sent) == 2 and sent[0] == sent[1]
        assert sorted(transfers()) == sorted((case, next_nurse) for case in cases)
