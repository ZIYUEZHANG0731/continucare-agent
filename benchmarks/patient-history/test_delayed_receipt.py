"""Characterize a patient acknowledgement delayed across a normal plan revision."""

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_lifecycle import Followup
from test_phone import CURRENT_DATE, phone_read_dates, phone_read_messages, prepare

from continucare_v2 import patient_plan_history, pilot_store


@pytest.mark.parametrize("record", ["appointment", "reply"])
@pytest.mark.parametrize("expired", [False, True], ids=["within-window", "expired"])
def test_seen_old_content_delayed_until_after_signing(tmp_path, browser, monkeypatch, record, expired):
    database = tmp_path / "pilot.sqlite"
    with ExitStack() as stack:
        case = Followup(stack, database)
        case.invite()
        old_revision = case.revision
        if record == "reply":
            case.ask()
            request_id = case.answer(opened=False)
            assert case.latest is not None
            original_reply = case.latest[0]
        endpoint = "/plan-history" if record == "appointment" else "/question-answer-open"
        now = datetime.now(UTC)

        def frozen_time():
            return now.isoformat(timespec="milliseconds")

        with (
            voice_browser_server(database, None) as address,
            browser.new_context(viewport={"width": 320, "height": 160}, has_touch=True) as phone,
        ):
            page = phone.new_page()
            current = prepare(page, address, case.invitation)
            date = current.locator(CURRENT_DATE)
            expect(date).to_have_attribute("datetime", case.signing.day)
            old_day = case.signing.day
            page.evaluate(
                """endpoint => {
                    const send = window.fetch;
                    window.fetch = (url, options) => {
                        if (!url.endsWith(endpoint) || options?.method !== "POST") return send(url, options);
                        window.fetch = send;
                        return new Promise((resolve, reject) => {
                            window.releaseDelayedReceipt = () => send(url, options).then(resolve, reject);
                        });
                    };
                }""", endpoint,
            )
            if record == "appointment":
                expect(date).not_to_be_in_viewport()
                date.scroll_into_view_if_needed()
                expect(date).to_be_in_viewport(ratio=1)
            else:
                page.get_by_role("button", name="查看留言回复", exact=True).click()
                reply = page.locator("#question-latest-reply")
                expect(reply).to_contain_text(original_reply.text)
                expect(reply).to_be_focused()
                expect(reply).to_be_in_viewport()
            page.wait_for_function("typeof window.releaseDelayedReceipt === 'function'")

            # The note/date is already visible. Only its outgoing acknowledgement is held.
            monkeypatch.setattr(pilot_store, "utc_now", frozen_time)
            monkeypatch.setattr(patient_plan_history, "utc_now", frozen_time)
            case.sign((case.center + timedelta(days=2)).isoformat())
            if expired:
                now += timedelta(minutes=5, milliseconds=1)
            page.get_by_role("button", name="更新计划", exact=True).click()
            expect(date).to_have_attribute("datetime", case.signing.day)

            with page.expect_response("**" + endpoint) as received:
                page.evaluate("() => { window.releaseDelayedReceipt(); }")
            status = received.value.status
            kind = "appointment" if record == "appointment" else "question"
            feedback = page.locator(f"#patient-history-{kind}-feedback")
            if expired:
                label = "复诊日期" if record == "appointment" else "留言回复"
                expect(feedback).to_contain_text(f"未能保存第 {old_revision} 版{label}的查看记录")
                expect(feedback).to_contain_text("请按当前随访安排核对，或联系随访科室。")
                expect(feedback.get_by_role("button")).to_have_count(0)
                assert status == 409
            else:
                expect(feedback).to_be_empty()
                assert status == (204 if record == "appointment" else 200)
            if record == "appointment":
                _, rows = phone_read_dates(page)
                found = any((row["revision"], row["appointment"]) == (old_revision, old_day) for row in rows)
                register = case.read("doctor", "/api/team/plan-register", number=case.visit).json()
                assert any((row["revision"], row["appointment"]) == (old_revision, old_day)
                           for row in register["entries"])
            else:
                _, rows = phone_read_messages(page)
                found = any(row["reply"] == original_reply.text and row["signed_at"] == original_reply.signed_at
                            and row["revision"] == old_revision for row in rows)
                source = case.write("doctor", case.path + "/question-answer-receipt", request_id=request_id)
                assert source["saved"] and (source["revision"], source["at"]) == (old_revision, original_reply.signed_at)
            assert found is not expired, (record, status, rows)


@pytest.mark.parametrize("record", ["appointment", "reply"])
def test_phone_can_retry_a_history_receipt_after_short_outage(tmp_path, browser, record):
    database = tmp_path / "outage.sqlite"
    with ExitStack() as stack:
        case = Followup(stack, database)
        case.invite()
        if record == "reply":
            case.ask()
            case.answer(opened=False)
        kind = "appointment" if record == "appointment" else "question"
        endpoint = "/plan-history" if record == "appointment" else "/question-answer-open"
        with (
            voice_browser_server(database, None) as address,
            browser.new_context(viewport={"width": 320, "height": 160}, has_touch=True) as phone,
        ):
            page = phone.new_page()
            current = prepare(page, address, case.invitation)
            date = current.locator(CURRENT_DATE)
            expect(date).to_have_attribute("datetime", case.signing.day)
            page.evaluate(
                """endpoint => {
                    const send = window.fetch;
                    window.failedHistoryReceipts = 0;
                    window.syntheticHistoryOffline = true;
                    window.fetch = (url, options) => {
                        if (!url.endsWith(endpoint) || options?.method !== "POST" || !window.syntheticHistoryOffline) {
                            return send(url, options);
                        }
                        window.failedHistoryReceipts++;
                        return Promise.resolve(new Response("{}", {status: 503}));
                    };
                }""", endpoint,
            )
            if record == "appointment":
                date.scroll_into_view_if_needed()
            else:
                page.get_by_role("button", name="查看留言回复", exact=True).click()
            feedback = page.locator(f"#patient-history-{kind}-feedback")
            expect(feedback).to_contain_text("连接恢复后可重试。")
            page.evaluate("() => window.dispatchEvent(new Event('online'))")
            page.wait_for_function("window.failedHistoryReceipts === 2")
            retry = feedback.get_by_role("button", name="重试保存第 1 版" +
                                         ("复诊日期" if record == "appointment" else "留言回复") + "的查看记录")
            expect(retry).to_be_visible()
            page.evaluate("window.syntheticHistoryOffline = false")
            with page.expect_response("**" + endpoint) as response:
                retry.click()
            assert response.value.ok
            expect(feedback).to_be_empty()
