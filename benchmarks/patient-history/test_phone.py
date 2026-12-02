"""Patient-visible controls on the local mobile build."""

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import live_url, voice_browser_server
from test_lifecycle import SHANGHAI, Followup

from continucare_v2 import pilot_store

HISTORY_READ = "**/question-history?*"
CURRENT_DATE = '[data-appointment="day"] time'


def prepare(page, address, invitation):
    page.goto(address + "/preparation#invite=" + invitation)
    return page.get_by_role("region", name="本次复诊安排", exact=True)


def staff_login(context, address, case, role):
    page = context.new_page()
    page.goto(address + "/preparation?visit=" + case.visit)
    page.get_by_label("访问码", exact=True).fill(case.staff[role][1])
    page.get_by_role("button", name="进入工作区", exact=True).click()
    return page


def phone_ask(page, text):
    page.get_by_role("button", name="给随访护士留言", exact=True).click()
    page.get_by_label("想请护士确认什么？", exact=True).fill(text)
    with page.expect_response("**/action") as response:
        page.get_by_role("button", name="确认发送", exact=True).click()
    assert response.value.ok
    event = page.locator("#question-history .care-message-ask").last
    expect(event).to_contain_text(text)
    return event.locator("time").get_attribute("datetime")


def phone_open_date(page, date):
    with page.expect_response(
        lambda response: response.url.endswith("/plan-history") and response.request.method == "POST",
    ) as receipt:
        date.scroll_into_view_if_needed()
    assert receipt.value.status == 204


def phone_read_dates(page):
    history = page.locator("#patient-plan-history")
    with page.expect_response("**/plan-history?*") as response:
        history.get_by_role("button", name="查看此前签发的日期", exact=True).click()
    assert response.value.ok
    expect(history.get_by_role("heading", name="此前显示的复诊日期")).to_be_focused()
    return history, response.value.json()["entries"]


def phone_read_messages(page):
    panel = page.locator("#patient-question-history")
    with page.expect_response(HISTORY_READ) as response:
        panel.get_by_text("查看既往留言回复", exact=True).click()
    assert response.value.ok
    return panel, response.value.json()["entries"]


def signed_by_doctor(browser, address, case, answer):
    with browser.new_context() as nursing, browser.new_context() as clinicians:
        nurse = staff_login(nursing, address, case, "nurse")
        with nurse.expect_response("**/escalate") as forwarded:
            nurse.get_by_role("button", name="转交负责医生", exact=True).click()
        assert forwarded.value.ok
        doctor = staff_login(clinicians, address, case, "doctor")
        doctor.get_by_label("发给患者的回复", exact=True).fill(answer)
        with doctor.expect_response("**/action") as response:
            doctor.get_by_role("button", name="发送给患者", exact=True).click()
        assert response.value.ok


def test_patient_uses_both_histories_after_a_real_server_restart(tmp_path, browser):
    signed_question = "已打开的合成留言：原来要带哪些材料？"
    signed_reply = "已打开的合成答复：请带纸面记录。"
    unseen_reply = "未打开的合成答复：请现场核对凭条。"
    pending_question = "换版时还在等待的合成留言：候诊时如何出示单据？"
    database = tmp_path / "pilot.sqlite"

    with ExitStack() as stack:
        case = Followup(stack, database)
        first_day = case.signing.day
        seen_day = (case.center + timedelta(days=1)).isoformat()
        new_day = (case.center + timedelta(days=2)).isoformat()
        case.invite()
        with (
            live_url(database, "--pilot") as address,
            browser.new_context(viewport={"width": 320, "height": 160}, has_touch=True) as phone,
        ):
            page = phone.new_page()
            current = prepare(page, address, case.invitation)
            date = current.locator(CURRENT_DATE)
            expect(date).to_have_attribute("datetime", first_day)
            expect(date).not_to_be_in_viewport()

            case.sign(seen_day)
            page.reload()
            expect(date).to_have_attribute("datetime", seen_day)
            expect(date).not_to_be_in_viewport()
            phone_open_date(page, date)

            page.set_viewport_size({"width": 390, "height": 740})
            original_asked = phone_ask(page, signed_question)
            signed_by_doctor(browser, address, case, signed_reply)
            page.reload()
            with page.expect_response("**/question-answer-open") as opened:
                page.get_by_role("button", name="查看留言回复", exact=True).click()
            assert opened.value.ok
            page.evaluate("""() => {
                const originalFetch = window.fetch;
                window.repeatedReplyReceipts = 0;
                window.fetch = (url, options) => {
                    if (url.endsWith("/question-answer-open")) window.repeatedReplyReceipts++;
                    return originalFetch(url, options);
                };
            }""")
            page.get_by_role("button", name="重看留言回复", exact=True).click()
            page.get_by_role("button", name="重看留言回复", exact=True).click()
            assert page.evaluate("window.repeatedReplyReceipts") == 0
            most_recent = page.locator("#question-latest-reply")
            expect(most_recent).to_be_focused()
            expect(most_recent).to_contain_text(signed_reply)
            original_signed = most_recent.locator("time").get_attribute("datetime")

            phone_ask(page, "未打开的合成留言：还需要旧凭条吗？")
            signed_by_doctor(browser, address, case, unseen_reply)
            page.reload()
            expect(page.get_by_role("button", name="查看留言回复", exact=True)).to_be_visible()
            pending_at = phone_ask(page, pending_question)
            case.sign(new_day)

        # A new process, browser context, and patient sign-in use the working database.
        with (
            live_url(database, "--pilot") as address,
            browser.new_context(viewport={"width": 390, "height": 740}, has_touch=True) as phone,
        ):
            page = phone.new_page()
            current = prepare(page, address, case.invitation)
            expect(current.locator(CURRENT_DATE)).to_have_attribute("datetime", new_day)
            dates, rows = phone_read_dates(page)
            assert [row["appointment"] for row in rows] == [seen_day]
            date_entries = dates.get_by_role("listitem")
            expect(date_entries).to_have_count(1)
            expect(date_entries.first).to_contain_text(seen_day)
            expect(date_entries.first).to_contain_text("本地录入")
            expect(dates).to_contain_text("出行前请核对本次复诊安排")
            dates.get_by_role("button", name="返回本次复诊", exact=True).click()
            expect(current.get_by_role("heading")).to_be_focused()
            expect(date_entries).to_have_count(0)

            messages, rows = phone_read_messages(page)
            assert rows == [{
                "revision": 2, "question": signed_question, "asked_at": original_asked,
                "reply": signed_reply, "signed_at": original_signed, "role": "doctor",
                "author": "合成签发医生",
            }]
            expect(messages.get_by_role("listitem")).to_have_count(1)
            expect(messages).to_contain_text("原随访计划第 2 版")
            expect(messages).to_contain_text(signed_question)
            expect(messages).to_contain_text(signed_reply)
            expect(messages).to_contain_text("合成签发医生 · 医生签发")
            expect(messages).not_to_contain_text(unseen_reply)
            expect(messages).not_to_contain_text(pending_question)
            messages.get_by_role("button", name="核对本次复诊安排", exact=True).click()
            expect(current.get_by_role("heading")).to_be_focused()
            expect(messages.get_by_role("listitem")).to_have_count(0)
            pending = page.locator("#question-history .care-message-ask")
            expect(pending).to_have_count(1)
            expect(pending).to_contain_text(pending_question)
            expect(pending.locator("time")).to_have_attribute("datetime", pending_at)
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


@pytest.mark.parametrize("second_signing", [31, 8], ids=["same-minute", "same-second"])
def test_rapid_same_date_signings_are_patient_distinguishable(tmp_path, browser, monkeypatch, second_signing):
    # Fix one minute near the wall clock so the two signings cannot cross a minute boundary.
    minute = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=1)
    database = tmp_path / "pilot.sqlite"
    with monkeypatch.context() as signing_clock, ExitStack() as stack:
        signing_clock.setattr(pilot_store, "utc_now", lambda: minute.replace(second=8).isoformat())
        case = Followup(stack, database)
        repeated_day = case.signing.day
        case.invite()
        with (
            voice_browser_server(database, None) as address,
            browser.new_context(viewport={"width": 320, "height": 160}, has_touch=True) as phone,
        ):
            page = phone.new_page()
            current = prepare(page, address, case.invitation)
            date = current.locator(CURRENT_DATE)
            expect(date).to_have_attribute("datetime", repeated_day)
            phone_open_date(page, date)

            signing_clock.setattr(pilot_store, "utc_now", lambda: minute.replace(second=second_signing).isoformat())
            case.sign(repeated_day)
            page.reload()
            expect(date).to_have_attribute("datetime", repeated_day)
            phone_open_date(page, date)
            case.sign((case.center + timedelta(days=2)).isoformat())
            page.reload()
            expect(date).to_have_attribute("datetime", case.signing.day)

            history, rows = phone_read_dates(page)
            assert [row["appointment"] for row in rows] == [repeated_day, repeated_day]
            signs = [datetime.fromisoformat(row["published_at"]) for row in rows]
            assert signs == [minute.replace(second=second_signing), minute.replace(second=8)]
            assert [row["revision"] for row in rows] == [2, 1]
            entries = history.get_by_role("listitem")
            expect(entries).to_have_count(2)
            for index, revision in enumerate((2, 1)):
                expect(entries.nth(index)).to_contain_text(f"原随访计划第 {revision} 版")
                stamp = signs[index].astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
                expect(entries.nth(index)).to_contain_text(stamp)
