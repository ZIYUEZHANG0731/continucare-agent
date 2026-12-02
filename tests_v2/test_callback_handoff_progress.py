from contextlib import closing
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — supported browser engines
from test_browser import voice_browser_server
from test_followup_cadence import act, book, respond, send, status
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared schedule clock
from test_followup_cadence import team as team  # noqa: PLC0414 — shared hospital fixture
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import reassign, staffing


def visible_handoff(terminal, visit):
    return staffing(terminal, visit).get("callback_handoff")


@pytest.mark.parametrize("peer_finishes_next", [False, True], ids=["same-order", "another-nurse-finishes"])
def test_nurse_can_continue_from_a_confirmed_callback_to_the_next_due_case(browser, cadence, peer_finishes_next):
    fields, move, scheduler = cadence
    day = move(0, 8).date().isoformat()
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成随访医生", "doctor")
    assigned, nurse_key = store.issue_staff("合成接手护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    relief_id, relief_key = store.issue_staff("合成另一位接手护士", "nurse")
    _, terminal_key = store.issue_staff("合成班次终端", "terminal")
    visits = []
    for label in ("合成来电甲", "合成来电乙", "合成来电丙"):
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": label, "instruction": "合成出院安排。",
            "provenance": "合成签发", "contact": "010-55550123", "appointment": fields["ends"],
        }, uuid4().hex, nurse=assigned)["id"]
        visits.append(visit)
        scheduler.sign(doctor, visit, {**fields, "ends": day})
    move(0, 17)
    for visit, hour_minute in zip(visits, ("17:15", "17:30", "18:00"), strict=True):
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.plan_callback(nurse, visit, task["id"], day + "T" + hour_minute, uuid4().hex, task["basis"])
    move(0, 18, 5)

    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 700}, has_touch=True,
    ) as device:
        page = device.new_page()
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_role("button", name="到时回拨 · 3", exact=True).click()
        queue = page.get_by_role("region", name="患者队列", exact=True)
        queue.get_by_role("button", name="合成来电甲", exact=False).click()
        open_card = page.get_by_role("region", name="请电话核对近况", exact=True)
        expect(open_card).to_be_focused()
        writes = []
        page.on("request", lambda requested: writes.append(requested.url)
                if requested.method == "POST" and requested.url.endswith("/cadence/action") else None)

        def finish():
            with page.expect_response("**/cadence/action") as saved:
                open_card.get_by_role("button", name="已联系并完成回访", exact=True).click()
            assert saved.value.ok
            expect(page.get_by_role("region", name="回访已结束", exact=True)).to_be_focused()

        finish()
        next_case = page.get_by_role("button", name="打开下一位到时回拨", exact=True)
        expect(next_case).to_be_visible(timeout=2500)
        if peer_finishes_next:
            page.evaluate("""() => {
              const onlineFetch = window.fetch;
              window.fetch = async (url, options) => {
                if (url !== "/api/visits" || options?.method) return onlineFetch(url, options);
                window.fetch = onlineFetch;
                const snapshot = await onlineFetch(url, options);
                return new Promise(resolve => {
                  document.documentElement.dataset.dueSnapshot = "held";
                  window.releaseDueSnapshot = () => resolve(snapshot);
                });
              };
            }""")
        with page.expect_response("**/api/visits") as fresh:
            next_case.click()
        assert fresh.value.request.method == "GET"
        if peer_finishes_next:
            expect(page.locator("html")).to_have_attribute("data-due-snapshot", "held")
            terminal = store.login(terminal_key)
            basis = next(row["nurse_basis"] for row in store.terminal_status(terminal)["visits"] if row["id"] == visits[1])
            store.terminal_reassign(terminal, visits[1], "nurse", relief_id, basis, uuid4().hex)
            relief = store.login(relief_key)
            task = scheduler.status(relief, visits[1])["tasks"][0]
            scheduler.act(relief, visits[1], task["id"], "contacted", uuid4().hex, "", task["basis"])
            page.evaluate("window.releaseDueSnapshot()")
        expect(open_card).to_be_focused()
        next_index = 2 if peer_finishes_next else 1
        assert page.url.endswith("visit=" + visits[next_index])
        assert len(writes) == 1
        finish()
        next_case.click()
        if not peer_finishes_next:
            expect(open_card).to_be_focused()
            assert page.url.endswith("visit=" + visits[2])
            assert len(writes) == 2
            finish()
            next_case.click()
        expect(queue.get_by_role("heading", name="到时回拨 · 0", exact=True)).to_be_focused()
        expect(queue.get_by_text("当前没有已到时的回拨。", exact=True)).to_be_visible()
        assert len(writes) == (2 if peer_finishes_next else 3)


@pytest.mark.parametrize("deactivate_outgoing,check_prior_receipt", [
    (False, False), (True, False), (False, True),
], ids=["planned-shift", "unavailable-owner", "pending-prior-receipt"])
def test_terminal_resumes_the_same_shift_window_after_each_handoff(
    browser, cadence, deactivate_outgoing, check_prior_receipt,
):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date().isoformat()
    _, doctor_key = store.issue_staff("合成班次医生", "doctor")
    outgoing_id, _ = store.issue_staff("原班护士", "nurse")
    first_nurse, _ = store.issue_staff("合成接班护士甲", "nurse")
    second_nurse, _ = store.issue_staff("合成接班护士乙", "nurse")
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    doctor = store.login(doctor_key)
    visits = set()
    for index in range(6):
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": f"合成随访人{index}", "instruction": "合成说明。",
            "provenance": "合成签署", "contact": "010-55550123", "appointment": fields["ends"],
        }, uuid4().hex, nurse=outgoing_id)["id"]
        visits.add(visit)
        scheduler.sign(doctor, visit, fields)
    move(0, 17)
    if deactivate_outgoing:
        store.revoke(outgoing_id)
    start = day + "T15:00"
    end = day + "T23:00"

    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        page = context.new_page()
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(terminal_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_text("按时间看签到与回拨", exact=True).click()
        page.get_by_label("开始时间", exact=True).fill(start)
        page.get_by_label("结束时间", exact=True).fill(end)
        with page.expect_response("**/api/terminal/shift-window?*") as listed:
            page.get_by_role("button", name="查看交班事项", exact=True).click()
        case_order = [case["id"] for case in listed.value.json()["cases"]]
        assert set(case_order) == visits
        first, second, *_ = case_order
        results = page.get_by_role("region", name="交班时段事项")

        def window_row(visit):
            return results.get_by_role("listitem").filter(has=page.get_by_text(visit[:12].upper(), exact=False)).first

        reads = []

        def record_case_read(request):
            if request.url.endswith(("/api/terminal", "/api/team/desk-search")):
                reads.append(request)

        page.on("request", record_case_read)

        def transfer(visit, incoming):
            reads.clear()
            window_row(visit).get_by_role("button", name="打开原随访交接", exact=True).click()
            staff = page.locator("#staffing-" + visit)
            expect(staff).to_be_focused()
            queue = page.get_by_role("region", name="随访运营")
            row = queue.get_by_role("listitem").first
            if check_prior_receipt and visit == second:
                pending = queue.get_by_role("region", name="其他待核对交接")
                with page.expect_response("**/api/terminal/reassign-receipt?*") as receipt:
                    pending.get_by_role("button", name="核对本次交接", exact=True).click()
                assert receipt.value.ok and receipt.value.json()["saved"]
                verification = queue.locator("#verified-terminal-handoff")
                expect(verification).to_be_focused()
                expect(verification).to_contain_text("当前负责护士是 合成接班护士甲")
                expect(queue.get_by_role("heading", name="查找结果 · 1 例", exact=True)).to_be_visible()
                expect(pending).to_have_count(0)
                assert len(reads) == 2 and reads.pop().url.endswith("/api/terminal")
            row.get_by_text("交接给另一位护士", exact=True).click()
            row.get_by_label("接手护士", exact=True).select_option(incoming)
            if check_prior_receipt and visit == first:
                page.evaluate("""() => {
                  const onlineFetch = window.fetch;
                  window.fetch = async (url, options) => {
                    if (url !== "/api/terminal/reassign") return onlineFetch(url, options);
                    window.fetch = onlineFetch;
                    const received = await onlineFetch(url, options);
                    await received.text();
                    throw new TypeError("发送后未收到保存结果");
                  };
                }""")
            with page.expect_response("**/api/terminal/reassign") as saved:
                row.get_by_role("button", name="确认交接", exact=True).click()
            assert saved.value.ok
            if check_prior_receipt and visit == first:
                expect(row.get_by_text("交接结果待确认。", exact=False)).to_be_focused()
                assert len(reads) == 1 and reads[0].url.endswith("/api/team/desk-search")
                return
            expect(staff).to_be_focused()
            assert len(reads) == 2
            assert all(read.url.endswith("/api/team/desk-search") and read.post_data_json == {"q": visit, "page": "1"}
                       and read.headers.get("x-continu-actor") for read in reads)

        transfer(first, first_nurse)
        back = page.get_by_role("button", name="返回交班事项", exact=True)
        expect(back).to_be_visible(timeout=2500)
        if not deactivate_outgoing and not check_prior_receipt:
            page.evaluate("""() => {
              const onlineFetch = window.fetch;
              window.fetch = (url, options) => {
                if (url !== "/api/terminal") return onlineFetch(url, options);
                window.fetch = onlineFetch;
                return Promise.reject(new TypeError("随访队列暂时无法读取"));
              };
            }""")
        with page.expect_response("**/api/terminal/shift-window?*") as returned:
            back.click()
        assert returned.value.url == listed.value.url
        assert returned.value.request.method == "GET"
        expect(window_row(first)).to_contain_text("当前负责护士 合成接班护士甲")
        if not deactivate_outgoing and not check_prior_receipt:
            expect(page.get_by_text("暂时无法读取最新随访队列，可点击“立即更新”。", exact=True)).to_be_visible()
        expect(window_row(second).get_by_role("button", name="打开原随访交接")).to_be_focused()
        expect(page.get_by_label("开始时间", exact=True)).to_have_value(start)
        expect(page.get_by_label("结束时间", exact=True)).to_have_value(end)

        transfer(second, second_nurse)
        page.evaluate("""() => {
          const onlineFetch = window.fetch;
          window.fetch = (url, options) => {
            if (!url.startsWith("/api/terminal/shift-window?")) return onlineFetch(url, options);
            window.fetch = onlineFetch;
            return Promise.reject(new TypeError("交班时段暂时无法读取"));
          };
        }""")
        back.click()
        retry = results.get_by_role("button", name="重新读取这段交班事项", exact=True)
        expect(retry).to_be_focused()
        expect(window_row(second)).to_contain_text("上次核对护士 原班护士")
        expect(results.get_by_text("护士需交接", exact=True)).to_have_count(0)
        with page.expect_response("**/api/terminal/shift-window?*") as recovered:
            retry.click()
        assert recovered.value.url == listed.value.url
        expect(window_row(second)).to_contain_text("当前负责护士 合成接班护士乙")
        expect(window_row(case_order[2]).get_by_role("button", name="打开原随访交接")).to_be_focused()
        expect(results.get_by_text("护士需交接", exact=True)).to_have_count(4 if deactivate_outgoing else 0)
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_staff_transfers").fetchone()[0] == 2


def test_terminal_shift_window_keeps_return_when_exact_case_is_no_longer_listed(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date().isoformat()
    _, doctor_key = store.issue_staff("合成交班医生", "doctor")
    nurse, _ = store.issue_staff("合成负责护士", "nurse")
    store.issue_staff("合成接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    doctor = store.login(doctor_key)
    visits = []
    for cutoff in ("17:00", "17:30"):
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成随访", "instruction": "合成安排。",
            "provenance": "合成签署", "contact": "010-55550123", "appointment": fields["ends"],
        }, uuid4().hex, nurse=nurse)["id"]
        scheduler.sign(doctor, visit, {**fields, "cutoff": cutoff})
        visits.append(visit)
    first, second = visits
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        page = context.new_page()
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(terminal_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_text("按时间看签到与回拨", exact=True).click()
        page.get_by_label("开始时间", exact=True).fill(day + "T16:00")
        page.get_by_label("结束时间", exact=True).fill(day + "T18:00")
        with page.expect_response("**/api/terminal/shift-window?*") as listed:
            page.get_by_role("button", name="查看交班事项", exact=True).click()
        assert [item["id"] for item in listed.value.json()["cases"]] == visits
        terminal = page.get_by_role("region", name="随访运营")
        store.withdraw(doctor, first, 1)
        with page.expect_response("**/api/team/desk-search") as missing:
            page.locator("#terminal-window-case-" + first).click()
        assert missing.value.request.post_data_json == {"q": first, "page": "1"}
        assert missing.value.json()["visits"] == []
        expect(terminal.get_by_role("heading", name="查找结果 · 0 例")).to_be_focused()
        expect(terminal.get_by_text("当前没有匹配的随访编号。", exact=True)).to_be_visible()
        expect(terminal.locator("#staffing-" + first)).to_have_count(0)
        with page.expect_response("**/api/terminal/shift-window?*") as returned:
            page.get_by_role("button", name="返回交班事项", exact=True).click()
        assert returned.value.url == listed.value.url
        next_case = page.locator("#terminal-window-case-" + second)
        expect(next_case).to_be_focused()
        next_case.click()
        expect(terminal.locator("#staffing-" + second)).to_be_focused()


@pytest.mark.parametrize("scenario", ["opened-only", "saved-contact", "saved-booking", "patient-reports", "transferred-twice"])
def test_callback_handoff_tracks_the_actual_work_on_the_original_case(team_on_controlled_clock, cadence, scenario):
    patient, original, doctor, terminal, path, visit, provision, source = team_on_controlled_clock
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    first_task = status(original, path)["tasks"][0]
    assert visible_handoff(terminal, visit) is None
    if scenario == "saved-booking":
        assert act(original, path, first_task, "no_answer").is_success
        first_task = status(original, path)["tasks"][0]
        assert book(original, path, first_task, fields["starts"] + "T18:00").is_success
    recipient_id, incoming = provision("nurse", "下一班合成护士")
    with incoming:
        assert reassign(terminal, visit, "nurse", recipient_id).is_success
        assigned = move(0, 17).isoformat()
        source["available"] = False
        assert incoming.get(path).is_success
        active = status(incoming, path)["tasks"][0]
        assert active["id"] == first_task["id"]
        assert act(original, path, first_task, "contacted").status_code == 404
        assert "callback_handoff" not in patient.get(path).json()
        assert "callback_handoff" not in doctor.get(path).json()

        if scenario == "saved-contact":
            move(0, 17, 10)
            command = uuid4().hex
            assert act(incoming, path, active, "contacted", request_id=command).is_success
            assert act(incoming, path, active, "contacted", request_id=command).is_success
            assert not status(incoming, path)["tasks"] or status(incoming, path)["tasks"][0]["closed_at"]
            expected = "started", "attempt"
        elif scenario == "saved-booking":
            assert active["next_callback"] and active["bookings"][0]["author"] != "下一班合成护士"
            move(0, 17, 10)
            assert book(incoming, path, active, fields["starts"] + "T18:20").is_success
            expected = "started", "booking"
        elif scenario == "patient-reports":
            move(0, 17, 10)
            assert respond(patient, path, status(patient, path), "same", "患者自己补报的合成近况").is_success
            expected = "closed_without_work", None
        elif scenario == "transferred-twice":
            move(0, 17, 10)
            assert act(incoming, path, active, "reached").is_success
            assert reassign(terminal, visit, "nurse", staffing(terminal, visit)["nurse_id"]).is_success
            assert visible_handoff(terminal, visit).get("state") == "started"
            next_id, next_nurse = provision("nurse", "再下一班合成护士")
            with next_nurse:
                move(0, 17, 20)
                assert reassign(terminal, visit, "nurse", next_id).is_success
                assert status(next_nurse, path)["tasks"][0]["id"] == first_task["id"]
                assert incoming.get(path).status_code == 404
            expected = "pending", None
        else:
            expected = "pending", None

        visible = visible_handoff(terminal, visit)
        assert visible is not None
        assert (visible["state"], visible.get("first_action")) == expected
        assert (visible.get("started_at") is not None) == (expected[0] == "started")
        assert visible["assigned_at"][:10] in {assigned[:10], fields["starts"]}
        assert "task_id" not in visible
        with scheduler.store.tx() as db:
            if scenario == "saved-contact":
                assert db.execute("SELECT count(*) FROM followup_cadence_actions WHERE task_id=?",
                                  (first_task["id"],)).fetchone()[0] == 1


@pytest.mark.parametrize("worker_first", [False, True], ids=["worker-delayed", "worker-current"])
def test_handoff_captures_callbacks_due_before_the_transfer(team_on_controlled_clock, cadence, monkeypatch, worker_first):
    patient, original, doctor, terminal, path, visit, provision, _ = team_on_controlled_clock
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 16)
    tick = type(scheduler).tick

    def controlled_tick(worker, now=None):
        if worker is scheduler:
            tick(worker, now)

    monkeypatch.setattr(type(scheduler), "tick", controlled_tick)
    incoming_id, incoming = provision("nurse", "合成接手护士")
    with closing(incoming):
        move(0, 17, tick=worker_first)
        assert len(status(original, path)["tasks"]) == int(worker_first)
        assert reassign(terminal, visit, "nurse", incoming_id).is_success
        at_transfer = staffing(terminal, visit)
        scheduler.tick()
        assert visible_handoff(terminal, visit)["state"] == "pending"
        assert at_transfer["contact_due"] == 1
        tasks = status(incoming, path)["tasks"]
        assert len(tasks) == 1 and tasks[0]["day"] == fields["starts"]
        assert original.get(path + "/cadence").status_code == 404

        request = uuid4().hex
        assert act(incoming, path, tasks[0], "contacted", request_id=request).is_success
        assert act(incoming, path, tasks[0], "contacted", request_id=request).is_success
        assert visible_handoff(terminal, visit)["state"] == "started"
        assert visible_handoff(terminal, visit)["first_action"] == "attempt"
        assert staffing(terminal, visit)["contact_due"] == 0
        with scheduler.store.tx() as db:
            saved = db.execute(
                """SELECT h.task_id,w.attempt_id FROM followup_callback_handoffs h
                   JOIN followup_callback_handoff_work w USING(transfer_sequence)"""
            ).fetchall()
            assert [tuple(row) for row in saved] == [(tasks[0]["id"], request)]


def test_returned_assignment_rejects_its_old_form_and_new_task_has_no_old_status(team_on_controlled_clock, cadence):
    patient, original, doctor, terminal, path, visit, provision, _ = team_on_controlled_clock
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    old = status(original, path)["tasks"][0]
    original_id = staffing(terminal, visit)["nurse_id"]
    incoming_id, incoming = provision("nurse", "下一班合成护士")
    with incoming:
        assert reassign(terminal, visit, "nurse", incoming_id).is_success
        assert reassign(terminal, visit, "nurse", original_id).is_success
        assert act(original, path, old, "contacted").status_code == 409
        assert visible_handoff(terminal, visit)["state"] == "pending"
        current = status(original, path)["tasks"][0]
        assert current["id"] == old["id"] and current["basis"] != old["basis"]
        assert act(original, path, current, "contacted").is_success
        assert visible_handoff(terminal, visit)["state"] == "started"
        move(1, 17)
        other = next(item for item in status(original, path)["tasks"] if not item["closed_at"])
        assert other["id"] != old["id"]
        assert visible_handoff(terminal, visit) is None


def test_nurse_can_work_without_acknowledgement_and_terminal_sees_the_first_record(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成随访医生", "doctor")
    outgoing_id, _ = store.issue_staff("上一班护士", "nurse")
    incoming_id, incoming_key = store.issue_staff("下一班护士", "nurse")
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    doctor, terminal = map(store.login, (doctor_key, terminal_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成交班后待回访",
        "instruction": "合成出院计划。", "provenance": "合成签署",
        "contact": "010-55550123", "appointment": fields["ends"],
    }, uuid4().hex, nurse=outgoing_id)["id"]
    scheduler.sign(doctor, visit, fields)
    move(0, 17)
    current = store.terminal_status(terminal)["visits"][0]
    store.terminal_reassign(terminal, visit, "nurse", incoming_id, current["nurse_basis"], uuid4().hex)

    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as phone,
        browser.new_context(viewport={"width": 1280, "height": 900}) as desktop,
    ):
        def sign_in(context, code):
            page = context.new_page()
            page.goto(origin + "/preparation")
            page.get_by_label("访问码", exact=True).fill(code)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            return page

        nurse = sign_in(phone, incoming_key)
        desk = sign_in(desktop, terminal_key)
        waiting = desk.get_by_text("接班后尚无回访记录", exact=True)
        expect(waiting).to_be_visible()
        row = nurse.get_by_role("button", name="合成交班后待回访", exact=False)
        expect(row).to_contain_text("接班后尚无回访记录")
        row.click()
        callback = nurse.get_by_role("region", name="请电话核对近况", exact=True)
        expect(callback).to_be_visible()
        expect(waiting).to_be_visible()
        move(0, 17, 12)
        with nurse.expect_response("**/cadence/action") as saved:
            callback.get_by_role("button", name="已联系并完成回访", exact=True).click()
        assert saved.value.ok
        desk.bring_to_front()
        receipt = desk.get_by_text("接班人已登记回访 · ", exact=False)
        expect(receipt).to_contain_text("17:12", timeout=11_000)
        expect(waiting).to_have_count(0)
        assert nurse.evaluate("document.documentElement.scrollWidth === innerWidth")


def test_terminal_can_follow_unstarted_callbacks_across_two_incoming_nurses(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成回访医生", "doctor")
    old_id, old_key = store.issue_staff("原班护士", "nurse")
    first_id, first_key = store.issue_staff("第一位接班护士", "nurse")
    second_id, _ = store.issue_staff("第二位接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成医院终端", "terminal")
    doctor, original, terminal = map(store.login, (doctor_key, old_key, terminal_key))
    patients = {}
    for label in ("合成患者甲", "合成患者乙"):
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": label,
            "instruction": "合成出院安排。", "provenance": "合成签发",
            "contact": "010-55550123", "appointment": fields["ends"],
        }, uuid4().hex, nurse=old_id)["id"]
        scheduler.sign(doctor, visit, fields)
        patients[label] = visit
    first, second = patients.values()
    move(0, 17)
    for visit, time in ((first, "18:00"), (second, "18:15")):
        task = scheduler.status(original, visit)["tasks"][0]
        scheduler.act(original, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        task = scheduler.status(original, visit)["tasks"][0]
        scheduler.plan_callback(original, visit, task["id"], fields["starts"] + "T" + time, uuid4().hex, task["basis"])
    move(0, 18, 20)

    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as terminal_context,
        browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True) as nurse_context,
    ):
        def sign_in(context, code):
            page = context.new_page()
            page.goto(origin + "/preparation")
            page.get_by_label("访问码", exact=True).fill(code)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            return page

        page = sign_in(terminal_context, terminal_key)
        picker = page.get_by_label("按负责护士查看")
        picker.select_option(old_id)
        queue = page.get_by_role("region", name="随访运营")
        expect(queue.get_by_role("heading", name="原班护士的交班清单")).to_be_visible()

        def item(visit):
            return queue.get_by_role("listitem").filter(has_text=visit[:12].upper())

        for visit, incoming in ((first, first_id), (second, second_id)):
            row = item(visit)
            row.get_by_text("交接给另一位护士", exact=True).click()
            row.get_by_label("接手护士", exact=True).select_option(incoming)
            row.get_by_role("button", name="确认交接", exact=True).click()
            expect(row).to_have_count(0)
        assert [
            row["callback_handoff"]["state"] for row in store.terminal_status(terminal)["visits"]
        ] == ["pending", "pending"]
        expect(picker).to_have_value(old_id)
        pending = page.get_by_role("button", name="接班后尚无回访记录 · 2", exact=True)
        pending.click(timeout=2500)
        expect(queue.get_by_role("heading", name="接班后尚无回访记录 · 2")).to_be_visible()
        rows = queue.get_by_role("listitem")
        expect(rows).to_have_count(2)
        expect(rows.nth(0)).to_contain_text(first[:12].upper())
        expect(item(first)).to_contain_text("第一位接班护士")
        expect(item(second)).to_contain_text("18:15")
        assert all(label not in queue.inner_text() for label in patients)

        nurse = sign_in(nurse_context, first_key)
        nurse.get_by_role("button", name="合成患者甲", exact=False).click()
        work = nurse.get_by_role("region", name="请电话核对近况")
        expect(work).to_be_visible()
        expect(rows).to_have_count(2)
        move(0, 18, 21)
        work.get_by_role("button", name="已联系并完成回访", exact=True).click()
        page.bring_to_front()
        expect(queue.get_by_role("heading", name="接班后尚无回访记录 · 1")).to_be_visible(timeout=11_000)
        expect(item(first)).to_have_count(0)
        expect(item(second)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")

        page.reload()
        page.get_by_role("button", name="接班后尚无回访记录 · 1", exact=True).click()
        expect(rows).to_have_count(1)
        expect(item(second)).to_be_visible()


def test_terminal_shift_window_shows_the_missed_attempt_and_then_the_new_booking(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = fields["starts"]
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    original_id, original_key = store.issue_staff("原班合成护士", "nurse")
    incoming_id, incoming_key = store.issue_staff("接班合成护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    doctor, original, incoming, terminal = map(store.login, (doctor_key, original_key, incoming_key, terminal_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成跨班回访", "instruction": "合成安排。",
        "provenance": "合成签署", "contact": "010-55550123", "appointment": fields["ends"],
    }, uuid4().hex, nurse=original_id)["id"]
    scheduler.sign(doctor, visit, fields)
    move(0, 17)
    task = scheduler.status(original, visit)["tasks"][0]
    scheduler.act(original, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    task = scheduler.status(original, visit)["tasks"][0]
    scheduler.plan_callback(original, visit, task["id"], day + "T18:00", uuid4().hex, task["basis"])
    row = store.terminal_status(terminal)["visits"][0]
    store.terminal_reassign(terminal, visit, "nurse", incoming_id, row["nurse_basis"], uuid4().hex)
    move(0, 18, 5)
    task = scheduler.status(incoming, visit)["tasks"][0]
    scheduler.act(incoming, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"], disposition="due")

    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True) as phone,
    ):
        desk = phone.new_page()
        desk.goto(origin + "/preparation")
        desk.get_by_label("访问码", exact=True).fill(terminal_key)
        desk.get_by_role("button", name="进入工作区", exact=True).click()
        desk.get_by_text("按时间看签到与回拨", exact=True).click()
        desk.get_by_label("开始时间", exact=True).fill(day + "T19:00")
        desk.get_by_label("结束时间", exact=True).fill(day + "T20:00")
        check = desk.get_by_role("button", name="查看交班事项", exact=True)
        results = desk.get_by_role("region", name="交班时段事项", exact=True)
        check.click()
        expect(results).to_contain_text("当前负责护士 接班合成护士")
        expect(results).to_contain_text("未接通 · 待安排回拨")
        expect(results).to_contain_text("上次登记未接通")
        expect(results).to_contain_text("18:05")

        task = scheduler.status(incoming, visit)["tasks"][0]
        scheduler.plan_callback(incoming, visit, task["id"], day + "T19:15", uuid4().hex, task["basis"])
        check.click()
        expect(results).to_contain_text("已约回拨")
        expect(results).to_contain_text("19:15")
        expect(results).to_contain_text("上次登记未接通")
        expect(results).not_to_contain_text("待安排回拨")
        assert desk.evaluate("document.documentElement.scrollWidth === innerWidth")
