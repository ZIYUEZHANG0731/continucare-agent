import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_patient_review_status import signed_patient_visit as signed_patient_visit  # noqa: PLC0414


@pytest.mark.parametrize("outage", ["lost-response", "incomplete-response", "history-503", "omitted-from-latest-history"])
def test_amendment_receipt_survives_incomplete_response_or_history_failure(signed_patient_visit, browser, outage):
    store, _, invite, checkin, _ = signed_patient_visit
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 720}, has_touch=True) as device,
    ):
        phone = device.new_page()
        phone.goto(address + "/preparation#invite=" + invite)
        record = phone.locator("#checkin-" + checkin)
        record.get_by_role("button", name="更正这条近况", exact=True).click()
        edit = record.get_by_label("更正后的说明", exact=True)
        amendment = "请以这条合成更正的原话为准。"
        edit.fill(amendment)
        other = phone.get_by_label("想告诉护士的变化", exact=True)
        second = "这份另外的合成草稿还在写。"
        other.fill(second)
        other.evaluate("node => { window.originalOtherReport = node; node.setSelectionRange(2, 7); }")
        phone.evaluate("""outage => {
          const fetchFromServer = window.fetch;
          window.syntheticAmendWrites = [];
          window.syntheticAmendReads = 0;
          window.syntheticAmendBlockHistory = outage === "history-503";
          window.fetch = async (url, options) => {
            const path = url.split("?")[0];
            if (path.endsWith("/checkins/amend")) {
              window.syntheticAmendWrites.push(JSON.parse(options.body));
              const response = await fetchFromServer(url, options);
              if (!response.ok) return response;
              document.documentElement.dataset.amendmentSaved = "true";
              if (window.syntheticAmendWrites.length > 1) return response;
              if (["lost-response", "omitted-from-latest-history"].includes(outage)) throw new TypeError("Synthetic response lost after commit");
              if (outage === "incomplete-response") return new Response("{}", { status: 201 });
              return response;
            }
            if (path.endsWith("/checkins") && options?.method !== "POST") {
              window.syntheticAmendReads++;
              if (window.syntheticAmendBlockHistory) return new Response("{}", { status: 503 });
              if (outage === "omitted-from-latest-history" && !url.includes("?include=")) {
                const result = await fetchFromServer(url, options);
                const data = await result.json();
                data.entries = [];
                return new Response(JSON.stringify(data), { status: result.status });
              }
            }
            return fetchFromServer(url, options);
          };
        }""", outage)
        record.get_by_role("button", name="保存更正", exact=True).click()
        expect(phone.locator("html")).to_have_attribute("data-amendment-saved", "true")
        receipt = record.get_by_role("region", name="更正回执", exact=True)
        if outage == "history-503":
            expect(receipt).to_contain_text("更正已保存")
            expect(receipt).to_contain_text("暂时无法读取")
            expect(edit).to_have_count(0)
            expect(record.get_by_role("button", name="更正这条近况", exact=True)).to_have_count(0)
            phone.evaluate("() => { window.syntheticAmendBlockHistory = false; }")
            receipt.get_by_role("button", name="重新读取近况", exact=True).click()
            expect(record).to_contain_text(amendment)
            assert phone.evaluate("window.syntheticAmendWrites.length") == 1
            assert phone.evaluate("window.syntheticAmendReads") == 2
        else:
            expect(receipt).to_contain_text("更正结果待确认")
            expect(edit).to_have_value(amendment)
            expect(edit).to_be_disabled()
            if outage == "omitted-from-latest-history":
                phone.get_by_role("button", name="查看近况回复", exact=True).click()
                assert phone.evaluate("window.syntheticAmendReads") == 1
                expect(receipt).to_be_visible()
            receipt.get_by_role("button", name="重试这次更正", exact=True).click()
            expect(record).to_contain_text(amendment)
            writes = phone.evaluate("window.syntheticAmendWrites")
            assert len(writes) == 2 and writes[0] == writes[1]
        expect(record.get_by_role("status")).to_contain_text("更正已保存")
        expect(other).to_have_value(second)
        assert other.evaluate("node => [node === window.originalOtherReport, node.selectionStart, node.selectionEnd]") == [
            True, 2, 7,
        ]
        with store.tx() as db:
            rows = db.execute("SELECT body FROM followup_checkin_amendments WHERE checkin_id=?", (checkin,)).fetchall()
            assert [row["body"] for row in rows] == [amendment]
