from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import act, book, reassign, send, status
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared scenario clock
from test_followup_cadence import team as team  # noqa: PLC0414 — shared synthetic clinic fixture
from test_patient_entry import team_case


@pytest.mark.parametrize("disposition", ["adopted", "independently-booked", "never-recorded", "adopted-due", "task-closed"])
def test_patient_can_check_the_original_suggestion_receipt_after_nurse_handoff(browser, cadence, disposition):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    visit, _, invite, original, _, _ = team_case(store, day, scheduler, fields)
    replacement, replacement_key = store.issue_staff("合成接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    incoming, terminal = map(store.login, (replacement_key, terminal_key))
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 790}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        expect(page.get_by_role("heading", name="验收用随访")).to_be_visible()
        move(0, 17)
        task = scheduler.status(original, visit)["tasks"][0]
        scheduler.act(original, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        task = scheduler.status(original, visit)["tasks"][0]
        scheduler.plan_callback(original, visit, task["id"], f"{day}T17:30", uuid4().hex, task["basis"])
        card = page.get_by_role("region", name="护士回访进展")
        card.get_by_role("button", name="这个时间不方便").click()
        editor = card.get_by_label("方便接听的时间（北京时间）")
        editor.fill(f"{day}T18:30")
        page.evaluate("""(disposition) => {
          const live = window.fetch;
          let interrupted = false;
          window.suggestionSubmissions = [];
          window.fetch = async (path, options) => {
            if (path.endsWith('/cadence/callback-suggestion') && options?.method === 'POST') {
              window.suggestionSubmissions.push(JSON.parse(options.body));
              if (!['never-recorded', 'task-closed'].includes(disposition)) await live(path, options);
              interrupted = true;
              throw new TypeError('synthetic phone disconnect');
            }
            if (interrupted && path.endsWith('/cadence') && !options?.method) {
              throw new TypeError('synthetic status interruption');
            }
            return live(path, options);
          };
          window.restoreCallbackRead = () => { interrupted = false; };
        }""", disposition)
        card.get_by_role("button", name="提交建议时间").click()
        expect(card).to_contain_text("提交结果待核对")
        [submission] = page.evaluate("window.suggestionSubmissions")
        current = store.terminal_status(terminal)["visits"][0]
        store.terminal_reassign(terminal, visit, "nurse", replacement, current["nurse_basis"], uuid4().hex)
        received = scheduler.status(incoming, visit)["tasks"][0]
        recorded = disposition not in {"never-recorded", "task-closed"}
        assert bool(received.get("patient_suggestion")) == recorded
        if recorded:
            assert received["patient_suggestion"]["id"] == submission["request_id"]
        appointment = "18:45" if disposition == "never-recorded" else "18:30"
        adopted = submission["request_id"] if disposition in {"adopted", "adopted-due"} else ""
        if disposition == "task-closed":
            scheduler.act(incoming, visit, received["id"], "contacted", uuid4().hex, "", received["basis"])
        else:
            scheduler.plan_callback(incoming, visit, received["id"], f"{day}T{appointment}",
                                    uuid4().hex, received["basis"], adopted)
        if disposition == "adopted-due":
            move(0, 18, 30)
        page.evaluate("window.restoreCallbackRead()")
        display = "暂未查到已安排的电话回访" if disposition == "task-closed" else appointment
        expect(card.locator(".patient-callback-update")).to_contain_text(display, timeout=8500)
        card.get_by_role("button", name="核对这次建议", exact=True).click(timeout=2500)
        expected = {
            "adopted": "护士已采用这次建议",
            "adopted-due": "护士已采用这次建议",
            "independently-booked": "已收到这次建议。请以上方回拨安排为准",
            "never-recorded": "未收到这次建议",
            "task-closed": "未收到这次建议",
        }
        expect(card).to_contain_text(expected[disposition])
        expect(card.locator(".patient-callback-update")).to_contain_text(display)
        expect(card.get_by_role("button", name="重试这次建议")).to_have_count(0)
        assert page.evaluate("window.suggestionSubmissions") == [submission]
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_cadence_callback_suggestions").fetchone()[0] == int(recorded)
            assert db.execute("SELECT count(*) FROM followup_cadence_callbacks").fetchone()[0] == (
                1 if disposition == "task-closed" else 2
            )
            assert db.execute("SELECT count(*) FROM followup_cadence_callback_suggestion_uses").fetchone()[0] == int(bool(adopted))


def test_patient_callback_suggestions_are_pinned_to_booking_and_exactly_adopted_by_current_nurse(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, source = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    assert status(patient, path)["callback_availability"] is None
    first = move(0, 17).date().isoformat()
    task = status(nurse, path)["tasks"][0]
    assert act(nurse, path, task, "no_answer").is_success
    task = status(nurse, path)["tasks"][0]
    assert book(nurse, path, task, first + "T18:00").is_success
    before = status(patient, path)
    source["available"] = False
    prior_reads = source["appointment_reads"]
    booking = before["callback_availability"]["booking"]
    route = path + "/cadence/callback-suggestion"
    draft = {"revision": "1", "booking": booking, "request_id": uuid4().hex, "time": first + "T18:30"}
    assert send(nurse, route, draft).status_code == 403
    assert send(patient, route, {**draft, "time": first + "T18:00"}).status_code == 400
    assert send(patient, route, {**draft, "revision": "2"}).status_code == 409
    different = {**draft, "request_id": uuid4().hex, "time": first + "T19:00"}
    with ThreadPoolExecutor() as pool:
        pair = list(pool.map(lambda fields: send(patient, route, fields), (draft, different)))
    assert sorted(response.status_code for response in pair) == [201, 409]
    recorded, original = (draft, pair[0]) if pair[0].is_success else (different, pair[1])
    assert send(patient, route, recorded).json() == original.json()
    assert send(patient, route, {**recorded, "revision": "2"}).status_code == 409
    accepted = original.json()["id"]
    receipt_route = f"{route}/{accepted}?revision=1&booking={booking}"
    assert patient.get(receipt_route).json() == {"state": "recorded", "receipt": {**original.json(), "adopted_booking": None}}
    assert nurse.get(receipt_route).status_code == 403
    assert doctor.get(receipt_route).status_code == 403
    assert terminal.get(receipt_route).status_code == 403
    missing_route = f"{route}/{uuid4().hex}?revision=1&booking={booking}&previous={accepted}"
    assert patient.get(missing_route).json() == {"state": "pending"}
    other_visit, _, other_invite, _, _, _ = team_case(scheduler.store, move(0, 17).date())
    other = scheduler.store.login(other_invite)
    assert scheduler.callback_suggestion_receipt(other, other_visit, accepted, 1, booking, "") == {"state": "unrecorded"}
    assert status(patient, path)["callback"] == before["callback"]
    assert status(nurse, path)["tasks"][0]["patient_suggestion"]["id"] == accepted
    assert nurse.get("/api/visits").json()["visits"][0]["callback_suggestion"] == accepted
    assert "patient_suggestion" not in status(doctor, path)["tasks"][0]
    assert "callback_suggestion" not in doctor.get("/api/visits").json()["visits"][0]
    assert original.json()["suggested_at"] not in terminal.get("/api/terminal").text
    noop = {**recorded, "previous": accepted, "request_id": uuid4().hex}
    assert send(patient, route, noop).status_code == 400

    replacement = {**draft, "previous": accepted, "request_id": uuid4().hex, "time": first + "T19:30"}
    owner = nurse.get("/api/visits").json()["actor"]["id"]
    grant = {"account": owner, "subject": "TEST-A"}
    assert send(terminal, "/api/terminal/scope", {**grant, "label": ""}).is_success
    assert status(patient, path)["callback"]["state"] == "handoff"
    assert status(patient, path)["callback_availability"] is None
    assert send(patient, route, replacement).status_code == 409
    assert nurse.get(path + "/cadence").status_code == 404
    assert send(terminal, "/api/terminal/scope", {**grant, "label": "合成复核"}).is_success
    newest = send(patient, route, replacement).json()
    assert newest["id"] == replacement["request_id"]
    incoming_id, incoming = provision("nurse", "合成换班护士")
    with incoming:
        assert reassign(terminal, visit, "nurse", incoming_id).is_success
        assert nurse.get(path + "/cadence").status_code == 404
        received = status(incoming, path)["tasks"][0]
        assert received["patient_suggestion"] == newest
        move(0, 18)
        at_time = status(patient, path)["callback_availability"]
        assert not at_time["can_suggest"] and at_time["suggestion"]["id"] == newest["id"]
        assert send(patient, route, {**replacement, "previous": newest["id"],
                                      "request_id": uuid4().hex, "time": first + "T20:00"}).status_code == 409
        adopt = {"task": received["id"], "time": replacement["time"], "suggestion": newest["id"],
                 "basis": received["basis"], "request_id": uuid4().hex}
        assert send(incoming, path + "/cadence/callback", {**adopt, "suggestion": accepted, "time": recorded["time"]}).status_code == 409
        assert send(incoming, path + "/cadence/callback", adopt).is_success
        assert send(incoming, path + "/cadence/callback", adopt).is_success
        booked = status(patient, path)
        assert booked["callback"] == {"state": "planned", "at": newest["suggested_at"]}
        fresh = booked["callback_availability"]
        assert fresh["booking"] != booking and fresh["suggestion"] is None
        adopted_route = f"{route}/{newest['id']}?revision=1&booking={booking}&previous={accepted}"
        assert patient.get(adopted_route).json() == {"state": "recorded", "receipt": {**newest, "adopted_booking": fresh["booking"]}}
        assert patient.get(missing_route).json() == {"state": "unrecorded"}
        assert patient.get(receipt_route).json() == {"state": "recorded", "receipt": {**original.json(), "adopted_booking": None}}
        assert send(patient, route, recorded).json() == original.json()
        assert "patient_suggestion" not in status(incoming, path)["tasks"][0]
        assert status(incoming, path)["tasks"][0]["bookings"][0]["used_patient_suggestion"]
        assert "used_patient_suggestion" not in status(doctor, path)["tasks"][0]["bookings"][0]
        with scheduler.store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_cadence_callback_suggestion_uses").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM followup_cadence_callback_suggestions").fetchone()[0] == 2
        assert patient.get(path + "/checkins").json()["entries"] == []
        assert source["appointment_reads"] == prior_reads


def test_expired_suggestion_stays_in_the_original_booking_history_and_cannot_be_adopted(team, cadence):
    patient, nurse, doctor, _, path, _, _, _ = team
    fields, move, _ = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    day = move(0, 17).date().isoformat()
    task = status(nurse, path)["tasks"][0]
    assert act(nurse, path, task, "no_answer").is_success
    task = status(nurse, path)["tasks"][0]
    assert book(nurse, path, task, day + "T17:30").is_success
    booking = status(patient, path)["callback_availability"]["booking"]
    fields = {"revision": "1", "booking": booking, "request_id": uuid4().hex, "time": day + "T18:00"}
    endpoint = path + "/cadence/callback-suggestion"
    original = send(patient, endpoint, fields)
    assert original.status_code == 201
    move(0, 18)
    assert status(patient, path)["callback_availability"]["suggestion"]["expired"]
    task = status(nurse, path)["tasks"][0]
    assert "patient_suggestion" not in task
    adopted = {"task": task["id"], "basis": task["basis"], "time": fields["time"], "request_id": uuid4().hex,
               "suggestion": original.json()["id"]}
    assert send(nurse, path + "/cadence/callback", adopted).status_code == 409
    assert send(patient, endpoint, fields).json() == original.json()
    assert status(patient, path)["callback_availability"]["booking"] == booking


def test_patient_suggests_receipt_and_nurse_explicitly_saves_without_displacing_handoff_draft(browser, cadence):
    fields, move, scheduler = cadence
    first = move(0, 8).date().isoformat()
    visit, _, invite, nurse, nurse_key, _ = team_case(scheduler.store, move(0, 8).date(), scheduler, fields)
    with (
        voice_browser_server(scheduler.store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 790}, has_touch=True) as phone,
        browser.new_context(viewport={"width": 390, "height": 800}, has_touch=True) as desk,
    ):
        patient = phone.new_page()
        patient.goto(origin + "/preparation#invite=" + invite)
        expect(patient.get_by_role("heading", name="验收用随访")).to_be_visible()
        move(0, 17)
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.plan_callback(nurse, visit, task["id"], first + "T17:30", uuid4().hex, task["basis"])

        staff = desk.new_page()
        staff.goto(origin + "/preparation?visit=" + visit)
        staff.get_by_label("访问码", exact=True).fill(nurse_key)
        staff.get_by_role("button", name="进入工作区").click()
        task = staff.get_by_role("region", name="请电话核对近况")
        task.get_by_text("添加交班记录", exact=True).click()
        note = task.get_by_label("交班记录", exact=True)
        note.fill("护士的合成交班草稿。")
        note.evaluate("node => node.setSelectionRange(3, 6)")
        draft = note.element_handle()
        patient.bring_to_front()
        card = patient.get_by_role("region", name="护士回访进展")
        trigger = card.get_by_role("button", name="这个时间不方便", exact=True)
        expect(trigger).to_be_visible(timeout=8500)
        trigger.click()
        expect(card).not_to_contain_text("undefined")
        pickup = card.get_by_label("方便接听的时间（北京时间）", exact=True)
        pickup.fill(first + "T18:30")
        patient.evaluate("""() => {
          const live = window.fetch;
          let lost = false;
          window.fetch = async (path, options) => {
            if (!lost && path.endsWith('/cadence/callback-suggestion') && options?.method === 'POST') {
              const response = await live(path, options);
              if (response.ok) {
                lost = true;
                throw new TypeError('synthetic disconnect after committing the suggestion');
              }
              return response;
            }
            if (lost && path.endsWith('/cadence') && !options?.method) {
              throw new TypeError('synthetic receipt read interruption');
            }
            return live(path, options);
          };
          window.allowCallbackReceiptRead = () => { window.fetch = live; };
        }""")
        with patient.expect_response("**/cadence/callback-suggestion") as sent:
            card.get_by_role("button", name="提交建议时间", exact=True).click()
        assert sent.value.status == 201
        expect(card).to_contain_text("提交结果待核对")
        with patient.expect_response("**/cadence/callback-suggestion") as retry:
            card.get_by_role("button", name="重试这次建议", exact=True).click()
        assert retry.value.status == 201
        assert retry.value.request.post_data_json == sent.value.request.post_data_json
        confirmed = retry.value.json()
        assert confirmed["id"] == sent.value.request.post_data_json["request_id"]
        patient.evaluate("() => window.allowCallbackReceiptRead()")
        expect(card).to_contain_text("待护士确认。原回拨安排仍有效")
        expect(card).to_contain_text("17:30")
        expect(card).to_contain_text("18:30")
        assert patient.evaluate("document.documentElement.scrollWidth === innerWidth")
        patient.evaluate("document.documentElement.style.fontSize='200%'")
        assert patient.evaluate("document.documentElement.scrollWidth === innerWidth")
        expect(card.get_by_role("button", name="修改建议接听时间")).to_be_visible()
        patient.evaluate("document.documentElement.style.fontSize=''")
        capture(patient, "patient-proposes-a-time-without-changing-the-booking", full_page=False)

        staff.bring_to_front()
        suggestion = task.get_by_role("region", name="患者建议接听时间")
        expect(suggestion).to_contain_text("18:30", timeout=8500)
        expect(note).to_have_value("护士的合成交班草稿。")
        assert draft.evaluate("node => node.isConnected && node.selectionStart === 3 && node.selectionEnd === 6")
        suggestion.get_by_role("button", name="填入患者建议时间").click()
        actual = task.get_by_label("回拨时间（上海时间）", exact=True)
        expect(actual).to_have_value(first + "T18:30")
        expect(task.get_by_text("下次回拨 ·", exact=False)).to_contain_text("17:30")
        capture(staff, "nurse-can-adopt-a-suggestion-in-the-existing-editor", full_page=False)
        with staff.expect_response("**/cadence/callback") as saved:
            task.get_by_role("button", name="保存回拨时间", exact=True).click()
        assert saved.value.ok and saved.value.request.post_data_json["suggestion"] == confirmed["id"]
        patient.bring_to_front()
        expect(card.locator(".patient-callback-update")).to_contain_text("18:30", timeout=8500)
        expect(card).not_to_contain_text("待护士确认")
        expect(card).not_to_contain_text("17:30")
