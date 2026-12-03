"""Exercise the hospital desk's transfer originals and learned evidence route in a real browser."""

from datetime import timedelta
from uuid import uuid4

from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import voice_browser_server
from test_callback_case_entry import search_terminal, staff
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared scenario clock
from test_patient_entry import team_case

from continucare_v2.pilot_cadence import stamp


def test_terminal_finds_two_transfers_and_checks_evidence_after_restart(cadence, browser):
    _, move, scheduler = cadence
    store = scheduler.store
    first_day = move(0, 8).date()
    _, doctor_key = store.issue_staff("合成责任医生", "doctor")
    nurse_id, _ = store.issue_staff("合成首班护士", "nurse")
    middle_id, _ = store.issue_staff("合成夜间护士", "nurse")
    last_id, _ = store.issue_staff("合成凌晨护士", "nurse")
    _, desk_key = store.issue_staff("合成交班终端", "terminal")
    visit = store.publish(store.login(doctor_key), {
        "kind": "check-appointment", "label": "合成夜班接续",
        "instruction": "按合成计划复诊。", "contact": "010-55550123", "provenance": "合成签署",
        "appointment": (first_day + timedelta(days=7)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]

    with voice_browser_server(store.path, None) as origin, browser.new_context() as session:
        desk = session.new_page()
        staff(desk, origin, desk_key)
        expect(desk.get_by_role("heading", name="医院随访终端")).to_be_visible()
        api = session.request

        def transfer(recipient, request_id):
            case = next(row for row in api.get(origin + "/api/terminal").json()["visits"] if row["id"] == visit)
            return {"visit": visit, "nurse": recipient, "basis": case["nurse_basis"], "request_id": request_id}

        first_time = stamp(move(0, 23, 58))
        first = transfer(middle_id, uuid4().hex)
        endpoint = origin + "/api/terminal/reassign"
        # The transfer commits. The caller discards the response before it can interpret a receipt.
        api.post(endpoint, data=first, headers={"Origin": origin}).dispose()
        second_time = stamp(move(1, 0, 2))
        second = transfer(last_id, uuid4().hex)
        assert api.post(endpoint, data=second, headers={"Origin": origin}).json() == {"saved": True}
        assert api.post(endpoint, data=first, headers={"Origin": origin}).json() == {"saved": True}

    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 390, "height": 844}, timezone_id="UTC"
    ) as session:
        desk = session.new_page()
        staff(desk, origin, desk_key)
        panel = desk.locator("#terminal-handoff-register")
        panel.get_by_text("交班原件与助手", exact=True).click()
        panel.get_by_label("交班查询编号（12 位或完整编号）").fill(visit[:12].upper())
        panel.get_by_role("button", name="查交班原件").click()
        results = panel.get_by_role("region", name="交班核对结果")
        rows = results.get_by_role("listitem")
        expect(rows).to_have_count(2)
        for row, saved, old, new, at in (
            (rows.nth(0), second, middle_id, last_id, second_time),
            (rows.nth(1), first, nurse_id, middle_id, first_time),
        ):
            expect(row).to_contain_text(saved["request_id"])
            expect(row).to_contain_text("第 1 版")
            expect(row).to_contain_text(old)
            expect(row).to_contain_text(new)
            expect(row.locator("time")).to_have_attribute("datetime", at)
        panel.get_by_label("班次开始（北京时间）").fill(first_day.isoformat() + "T23:58")
        panel.get_by_label("班次结束（北京时间）").fill((first_day + timedelta(days=1)).isoformat() + "T00:02")
        expect(results.get_by_role("listitem")).to_have_count(0)
        panel.get_by_label("向助手提问").fill("这个班次实际交接了哪些病例？")
        with desk.expect_response("**/api/terminal/handoff-question") as asked:
            panel.get_by_role("button", name="问交班助手").click()
        assert asked.value.ok
        answer = asked.value.json()
        assert answer["tools"] == ["handoff_register"]
        assert [fact["request_id"] for fact in answer["facts"] if fact["kind"] == "transfer"] == [first["request_id"]]
        expect(results.get_by_role("listitem").filter(has_text=first["request_id"])).to_be_visible()
        expect(results).not_to_contain_text(second["request_id"])
        assert results.inner_text().count(first["request_id"]) == 1
        panel.get_by_label("向助手提问").fill("")
        panel.get_by_role("button", name="问交班助手").click()
        panel.get_by_role("button", name="查交班原件").click()
        expect(results.get_by_role("heading", name="交班原件")).to_be_visible()
        expect(results.get_by_role("listitem")).to_have_count(1)

        questions_sent = []
        desk.on("request", lambda req: questions_sent.append(req.post_data_json)
                if req.url.endswith("/api/terminal/handoff-question") else None)
        panel.get_by_text("选择常用问题", exact=True).click()
        panel.get_by_label("历史交班人员类别").select_option(label="护士")
        end = panel.get_by_label("班次结束（北京时间）")
        end_value = end.input_value()
        end.fill("")
        both = panel.get_by_role("button", name="同时核对两项")
        both.click()
        expect(end).to_be_focused()
        expect(panel.get_by_label("向助手提问")).to_have_value("")
        expect(panel.get_by_text("请填写晚于开始时间的班次结束时间。")).to_be_visible()
        end.fill(end_value)
        both.click()
        wording = "请列出所选病例的护士交班原件。同时，所选病例在这个班次现在可以转交护士吗？"
        expect(panel.get_by_label("向助手提问")).to_have_value(wording)
        assert questions_sent == []
        with desk.expect_response("**/api/terminal/handoff-question") as guided:
            panel.get_by_label("向助手提问").press("Enter")
        assert len(questions_sent) == 1 and set(questions_sent[0]) == {"visit", "start", "end", "question"}
        assert questions_sent[0]["question"] == wording
        response = guided.value.json()
        assert response["tools"] == ["handoff_register", "shift_window"]
        assert [fact["request_id"] for fact in response["facts"] if fact["kind"] == "transfer"] == [first["request_id"]]
        expect(results).to_contain_text("未查到当前可转交的病例")

        # A failed regeneration clears an obsolete preset, while preserving a clinician's manual wording.
        end.fill("")
        both.click()
        field = panel.get_by_label("向助手提问")
        expect(field).to_have_value("")
        panel.get_by_role("button", name="问交班助手").click()
        assert len(questions_sent) == 1
        field.fill("这条问题我还在核对")
        both.click()
        expect(field).to_have_value("这条问题我还在核对")


def test_older_page_cannot_replace_another_cases_result(cadence, browser):
    _, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 9).date()
    first, _, _, original, *_ = team_case(store, day)
    second = team_case(store, day)[0]
    _, key = store.issue_staff("合成原件查询终端", "terminal")
    session_token = store.login(key)
    owners = [store.issue_staff("合成轮班护士", "nurse")[0], store.session_account(original)]
    requests = []
    for index in range(12):
        basis = next(row["nurse_basis"] for row in store.terminal_status(session_token)["visits"] if row["id"] == first)
        requests.append(uuid4().hex)
        store.terminal_reassign(session_token, first, "nurse", owners[index % 2], basis, requests[-1])

    with voice_browser_server(store.path, None) as origin, browser.new_context() as room:
        desk = room.new_page()
        staff(desk, origin, key)
        search_terminal(desk, first[:12].upper())
        panel = desk.locator("#terminal-handoff-register")
        panel.locator("summary").click()
        number = panel.get_by_label("交班查询编号（12 位或完整编号）")
        expect(number).to_have_value(first.upper())
        read = panel.get_by_role("button", name="查交班原件")
        read.click()
        rows = panel.get_by_role("listitem")
        expect(rows).to_have_count(10)
        expect(rows.first).to_contain_text(requests[-1])
        older = panel.get_by_role("button", name="查看更早的交班原件")
        older.click()
        expect(rows).to_have_count(2)
        expect(rows.last).to_contain_text(requests[0])
        read.click()
        expect(rows).to_have_count(10)

        # Hold the actual older-page response after the server has answered and before the panel sees it.
        desk.evaluate("""() => {
            const original = window.fetch;
            window.fetch = async (...args) => {
                const response = await original(...args);
                if (response.url.includes("/api/team/handoff-register?") && new URL(response.url).searchParams.has("before")) {
                    window.fetch = original;
                    window.olderReceiptPage = await response.clone().json();
                    await new Promise(resolve => { window.releaseOlderPage = resolve; });
                }
                return response;
            };
        }""")
        paging_control = older.element_handle()
        older.click()
        desk.wait_for_function("() => typeof window.releaseOlderPage === 'function'")
        assert desk.evaluate("window.olderReceiptPage.entries.at(-1).request_id") == requests[0]
        number.fill(second)
        expect(rows).to_have_count(0)
        desk.evaluate("window.releaseOlderPage()")
        desk.wait_for_function("control => !control.disabled", arg=paging_control)
        expect(rows).to_have_count(0)
        with desk.expect_response("**/api/team/handoff-register?visit=" + second):
            read.click()
        expect(panel.get_by_text("该病例没有查到交班原件。")).to_be_visible()
        expect(rows).to_have_count(0)

        number.fill("")
        panel.get_by_label("班次开始（北京时间）").fill(day.isoformat() + "T08:00")
        panel.get_by_label("班次结束（北京时间）").fill(day.isoformat() + "T10:00")
        question = panel.get_by_label("向助手提问")
        question.fill("请列出所选病例的交班原件。")
        with desk.expect_response("**/api/terminal/handoff-question") as missing_case:
            panel.get_by_role("button", name="问交班助手").click()
        assert missing_case.value.json()["status"] == "clarify"
        assert not missing_case.value.json()["facts"]
        question.fill("想核对松栎那位的交班原件。")
        with desk.expect_response("**/api/terminal/handoff-question") as scoped:
            panel.get_by_role("button", name="问交班助手").click()
        clarification = scoped.value.json()
        assert clarification["status"] == "clarify"
        assert not clarification["facts"] and not clarification["tools"]
        expect(panel.get_by_role("region", name="交班核对结果")).not_to_contain_text(requests[-1])
        panel.get_by_role("button", name="填写随访编号").click()
        expect(number).to_be_focused()
        number.fill(first)
        panel.get_by_role("button", name="问交班助手").click()
        rephrase = panel.get_by_role("button", name="改问所选病例的交班原件")
        expect(rephrase).to_be_visible()
        rephrase.click()
        expect(question).to_have_value("请列出所选病例的交班原件。")
        expect(question).to_be_focused()
        expect(rows).to_have_count(0)
        with desk.expect_response("**/api/terminal/handoff-question") as retried:
            panel.get_by_role("button", name="问交班助手").click()
        assert retried.value.json()["tools"] == ["handoff_register", "handoff_register"]
        expect(rows).to_have_count(12)
        expect(rows.first).to_contain_text(requests[-1])
