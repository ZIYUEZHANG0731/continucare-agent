from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_entry import team_case


def test_phone_can_check_and_correct_the_exact_saved_checkin(browser, cadence):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, nurse, _, _ = team_case(store, day, scheduler, fields)
    actor = store.login(invite, role="patient")
    store.detail(actor, visit)
    move(0, 10)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        card = page.get_by_role("region", name="出院计划签到", exact=True)
        card.get_by_label("选择今天的变化", exact=True).select_option("better")
        writes = []
        page.on("request", lambda request: writes.append((request.url.rsplit("/", 1)[-1], request.post_data_json))
                if request.method == "POST" and request.url.endswith(("/cadence/report", "/checkins/amend")) else None)
        with page.expect_response("**/cadence/report") as posted:
            card.get_by_role("button", name="确认签到", exact=True).click()
        report = posted.value.json()["id"]
        expect(card.get_by_role("heading", name="今天已记录", exact=True)).to_be_visible()
        expect(card.get_by_text("这次签到选择 · 好些了", exact=True)).to_be_visible(timeout=2500)
        expect(card.get_by_text("已记录 · 等待护士查看", exact=True)).to_be_visible()
        move(0, 10, 1)
        separate = store.record_checkin(actor, visit, 1, "worse", "合成独立近况", uuid4().hex, separate=True)
        assert separate != report

        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("另一条尚未发送的合成草稿。")
        correct = card.get_by_role("link", name="更正这次签到", exact=True)
        assert correct.evaluate("node => node.getBoundingClientRect().height") >= 44
        with page.expect_response(lambda response: "/checkins?include=" + report in response.url) as source:
            correct.click()
        assert source.value.ok and source.value.request.method == "GET"
        record = page.locator("#checkin-" + report)
        change = record.get_by_label("更正后的变化", exact=True)
        expect(change).to_be_focused()
        expect(change).to_have_value("better")
        change.select_option("same")
        with page.expect_response("**/checkins/amend") as saved:
            record.get_by_role("button", name="保存更正", exact=True).click()
        assert saved.value.ok
        expect(card.get_by_text("这次签到选择 · 差不多", exact=True)).to_be_visible()
        expect(card.get_by_text("更正待核对", exact=True)).to_be_visible()
        expect(draft).to_have_value("另一条尚未发送的合成草稿。")
        assert [operation for operation, _ in writes] == ["report", "amend"]
        assert writes[1][1]["checkin"] == report
        rows = {row["id"]: row for row in store.checkins(nurse, visit)["entries"]}
        assert rows[report]["trend"] == "same" and rows[report]["amendment_id"] == saved.value.json()["id"]
        assert rows[separate]["trend"] == "worse" and rows[separate]["amendment_id"] is None
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


@pytest.mark.parametrize("proceed", [False, True], ids=["cancel", "confirm"])
def test_skipping_today_requires_a_separate_confirmation(browser, cadence, proceed):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    visit, _, invite, *_ = team_case(scheduler.store, day, scheduler, fields)
    actor = scheduler.store.login(invite, role="patient")
    scheduler.store.detail(actor, visit)
    move(0, 10)
    with (
        voice_browser_server(scheduler.store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        card = page.get_by_role("region", name="出院计划签到", exact=True)
        choice = card.get_by_label("选择今天的变化", exact=True)
        choice.select_option("same")
        skips = []
        page.on("request", lambda request: skips.append(request.method) if request.url.endswith("/cadence/skip") else None)
        skip = card.get_by_text("今天先跳过", exact=True)
        assert skip.evaluate("node => node.getBoundingClientRect().height") >= 44
        if proceed:
            skip.press("Enter")
        else:
            skip.tap()
        confirm = card.get_by_role("button", name="确认跳过今天", exact=True)
        expect(confirm).to_be_visible(timeout=2500)
        assert not skips
        if proceed:
            with page.expect_response("**/cadence/skip") as saved:
                confirm.click()
            assert saved.value.ok and skips == ["POST"]
            expect(card.get_by_role("heading", name="已跳过今天", exact=True)).to_be_visible()
            assert scheduler.status(actor, visit)["today"]["stage"] == "skipped"
        else:
            card.get_by_role("button", name="继续填签到", exact=True).click()
            expect(choice).to_have_value("same")
            expect(choice).to_be_focused()
            expect(confirm).not_to_be_visible()
            assert not skips and scheduler.status(actor, visit)["today"]["stage"] == "due"
            with page.expect_response("**/cadence/report") as posted:
                card.get_by_role("button", name="确认签到", exact=True).click()
            assert posted.value.status == 201 and posted.value.request.post_data_json["trend"] == "same"
            assert not skips


@pytest.mark.parametrize("first_choice", ["better", "unsure", ""])
def test_checkin_choice_and_details_follow_the_same_occurrence(browser, cadence, first_choice):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    visit, _, invite, *_ = team_case(scheduler.store, day, scheduler, fields)
    patient = scheduler.store.login(invite, role="patient")
    scheduler.store.detail(patient, visit)
    assert scheduler.status(patient, visit)["today"]["stage"] == "upcoming"
    move(0, 10)
    assert scheduler.status(patient, visit)["today"]["stage"] == "due"
    with (
        voice_browser_server(scheduler.store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.set_default_timeout(7_000)
        page.goto(address + "/preparation#invite=" + invite)
        card = page.get_by_role("region", name="出院计划签到", exact=True)
        quick = card.get_by_label("选择今天的变化", exact=True)
        details = card.get_by_role("link", name="填写今天的近况", exact=True)
        if first_choice:
            quick.select_option(first_choice)
        writes = []
        page.on("request", lambda request: writes.append(request.post_data_json)
                if request.method == "POST" and request.url.endswith("/cadence/report") else None)
        details.click()
        trend = page.get_by_label("和上次比怎么样？", exact=True)
        note = page.get_by_label("想告诉护士的变化", exact=True)
        expect(trend).to_have_value(first_choice)
        expect(page.locator("#scheduled-draft-warning")).to_contain_text(day.isoformat())
        trend.select_option("same")
        note.fill("给责任护士的合成说明，和本次签到一起发送。")
        page.get_by_role("link", name="返回今天的签到", exact=True).click()
        expect(quick).to_be_focused()
        expect(quick).to_have_value("same")
        details.click()
        expect(trend).to_have_value("same")
        expect(note).to_have_value("给责任护士的合成说明，和本次签到一起发送。")
        assert not writes
        page.get_by_role("link", name="返回今天的签到", exact=True).click()
        page.evaluate("""() => {
          const naturalFetch = window.fetch;
          window.fetch = async (url, options) => {
            const response = await naturalFetch(url, options);
            if (!url.endsWith("/cadence/report") || options?.method !== "POST") return response;
            return new Promise(resolve => {
              window.releaseCheckin = () => resolve(response);
              document.documentElement.dataset.checkinReply = "held";
            });
          };
        }""")
        with page.expect_response("**/cadence/report") as submitted:
            card.get_by_role("button", name="签到并发送说明", exact=True).click()
        assert submitted.value.status == 201
        expect(page.locator("html")).to_have_attribute("data-checkin-reply", "held")
        expect(note).to_be_disabled()
        expect(trend).to_be_disabled()
        page.evaluate("window.releaseCheckin()")
        assert len(writes) == 1 and writes[0]["day"] == day.isoformat()
        assert writes[0]["trend"] == "same" and writes[0]["body"] == "给责任护士的合成说明，和本次签到一起发送。"
        expect(card.get_by_role("heading", name="今天已记录", exact=True)).to_be_visible()
        expect(note).to_have_value("")


@pytest.mark.parametrize("send_independent_first", [False, True])
def test_existing_independent_draft_stays_separate_from_today_checkin(browser, cadence, send_independent_first):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    visit, _, invite, *_ = team_case(scheduler.store, day, scheduler, fields)
    patient = scheduler.store.login(invite, role="patient")
    scheduler.store.detail(patient, visit)
    assert scheduler.status(patient, visit)["today"]["stage"] == "upcoming"
    move(0, 10)
    assert scheduler.status(patient, visit)["today"]["stage"] == "due"
    with (
        voice_browser_server(scheduler.store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.set_default_timeout(7_000)
        page.goto(address + "/preparation#invite=" + invite)
        note = page.get_by_label("想告诉护士的变化", exact=True)
        personal = "另一份合成近况，由患者自己决定是否发送。"
        note.fill(personal)
        trend = page.get_by_label("和上次比怎么样？", exact=True)
        trend.select_option("worse")
        card = page.get_by_role("region", name="出院计划签到", exact=True)
        quick = card.get_by_label("选择今天的变化", exact=True)
        quick.select_option("better")
        card.get_by_role("link", name="填写今天的近况", exact=True).click()
        expect(page.locator("#scheduled-draft-warning")).to_contain_text("这页已有一份尚未提交的近况")
        expect(note).to_have_value(personal)
        expect(trend).to_have_value("worse")
        submit = page.get_by_role("button", name="提交近况", exact=True)
        expect(submit).to_be_disabled()
        if send_independent_first:
            page.get_by_role("button", name="作为独立近况继续", exact=True).click()
            page.evaluate("""() => {
              const original = window.fetch;
              let holdReadback = false;
              window.fetch = async (url, options) => {
                const response = await original(url, options);
                if (!url.endsWith("/checkins")) return response;
                if (options?.method === "POST" && response.status === 201) holdReadback = true;
                if (options?.method === "POST" || !holdReadback) return response;
                holdReadback = false;
                return new Promise(resolve => {
                  window.resumeIndependentReadback = () => resolve(response);
                  document.documentElement.dataset.independentReadback = "held";
                });
              };
            }""")
            with page.expect_response("**/checkins") as saved:
                submit.click()
            assert saved.value.status == 201
            assert saved.value.request.post_data_json["separate"] == "1"
            assert saved.value.request.post_data_json["body"] == personal
            expect(page.locator("html")).to_have_attribute("data-independent-readback", "held")
            expect(quick).to_have_value("better")
            expect(card.get_by_role("button", name="确认签到", exact=True)).to_be_disabled()
            expect(card.get_by_text("先确认上一份近况，再签到。", exact=True)).to_be_visible()
            page.evaluate("window.resumeIndependentReadback()")
        else:
            page.get_by_role("link", name="返回今天的签到", exact=True).click()
        expect(quick).to_have_value("better")
        confirm = card.get_by_role("button", name="确认签到", exact=True)
        expect(confirm).to_be_enabled()
        with page.expect_response("**/cadence/report") as submitted:
            confirm.click()
        assert submitted.value.status == 201
        payload = submitted.value.request.post_data_json
        assert payload["day"] == day.isoformat() and payload["trend"] == "better" and payload["body"] == ""
        if send_independent_first:
            expect(note).to_have_value("")
            expect(page.locator("#checkin-history").get_by_text(personal, exact=True)).to_have_count(1)
        else:
            expect(note).to_have_value(personal)
            expect(trend).to_have_value("worse")


def test_shared_checkin_times_out_and_recovers_the_same_write(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    visit, _, invite, *_ = team_case(store, day, scheduler, fields)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    move(0, 10)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
    ):
        page = device.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        card = page.get_by_role("region", name="出院计划签到", exact=True)
        card.get_by_label("选择今天的变化", exact=True).select_option("better")
        card.get_by_role("link", name="填写今天的近况", exact=True).click()
        note = page.get_by_label("想告诉护士的变化", exact=True)
        text = "这条合成签到已经写完，在响应卡住时继续保留。"
        note.fill(text)
        page.clock.install()
        page.evaluate("""() => {
          const naturalFetch = window.fetch;
          window.syntheticCheckinWrites = [];
          window.fetch = async (url, options) => {
            const response = await naturalFetch(url, options);
            if (!url.endsWith("/cadence/report") || options?.method !== "POST") return response;
            window.syntheticCheckinWrites.push(JSON.parse(options.body));
            if (!response.ok || window.syntheticCheckinWrites.length > 1) return response;
            return new Promise((_resolve, reject) => {
              options.signal?.addEventListener("abort", () => reject(options.signal.reason), {once: true});
              document.documentElement.dataset.checkinTimeout = "waiting";
            });
          };
        }""")
        page.get_by_role("link", name="返回今天的签到", exact=True).click()
        card.get_by_role("button", name="签到并发送说明", exact=True).click()
        expect(page.locator("html")).to_have_attribute("data-checkin-timeout", "waiting")
        expect(note).to_be_disabled()
        page.clock.fast_forward(13_000)
        receipt = page.get_by_role("region", name="本次近况提交", exact=True)
        expect(receipt).to_contain_text("提交结果待确认")
        expect(note).to_have_value(text)
        receipt.get_by_role("button", name="重试这次提交", exact=True).click()
        expect(card.get_by_role("heading", name="今天已记录", exact=True)).to_be_visible()
        writes = page.evaluate("window.syntheticCheckinWrites")
        assert len(writes) == 2 and writes[0] == writes[1]
        records = store.checkins(patient, visit)["entries"]
        assert len(records) == 1 and records[0]["body"] == text
