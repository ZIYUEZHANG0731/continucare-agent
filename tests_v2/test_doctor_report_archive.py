from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — supported browser engines
from test_browser import voice_browser_server
from test_followup_cadence import amend, report, send
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared controlled clock
from test_followup_cadence import team as team  # noqa: PLC0414 — shared hospital fixture
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import nurse_checkin_action, reassign


@pytest.mark.parametrize("version", ["signed-original", "signed-correction", "choice-only"])
def test_doctor_can_open_the_exact_signed_reply_after_it_ages_out_of_the_worklist(browser, cadence, version):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    _, doctor_key = store.issue_staff("合成署名医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成归档回复", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "010-55550123", "appointment": (day + timedelta(days=14)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    patient = store.login(store.release_invitation(nurse, visit, 1, uuid4().hex))
    corrected = version == "signed-correction"
    original_text = "" if version == "choice-only" else "合成原近况。"
    corrected_text = "合成的已转交更正。"
    note = "合成医生署名答复。"
    if version == "choice-only":
        scheduler.sign(doctor, visit, fields)
        store.detail(patient, visit)
        move(0, 9)
        status = scheduler.status(patient, visit)
        occurrence = (status["schedule"]["id"], status["today"]["day"])
    else:
        move(0, 9)
        occurrence = None
    checkin = store.record_checkin(patient, visit, 1, "worse", original_text, uuid4().hex, occurrence)
    if corrected:
        move(0, 10)
        amendment = store.amend_checkin(patient, visit, checkin, "", "same", corrected_text, uuid4().hex)
        store.act_on_amendment(nurse, visit, checkin, amendment, "refer", "")
    else:
        store.refer_checkin(nurse, visit, checkin)
    reply_route = "/checkins/amend/action" if corrected else "/checkins/reply"
    verb = "回复这次更正" if corrected else "回复这条近况"

    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 820}, has_touch=True) as clinic,
    ):
        page = clinic.new_page()
        sends = []
        page.on("request", lambda request: sends.append(request.post_data_json)
                if request.method == "POST" and request.url.endswith(reply_route) else None)
        page.goto(origin + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        entry = page.locator("#checkin-" + checkin)
        editor = "写下给患者的更正回复" if corrected else "写下给患者的近况回复"
        entry.get_by_label(editor, exact=True).fill(note)
        page.evaluate("""route => {
          const original = window.fetch;
          window.fetch = async (path, options) => {
            const response = await original(path, options);
            if (response.ok && path.endsWith(route) && options?.method === 'POST') {
              throw new TypeError('synthetic lost signature response');
            }
            return response;
          };
        }""", reply_route)
        with page.expect_response("**" + reply_route) as sent:
            entry.get_by_role("button", name=verb, exact=True).click()
        assert sent.value.ok
        receipt = page.get_by_role("region", name="医生近况回复回执", exact=True)
        expect(receipt).to_contain_text("回复发送结果待核对")
        assert len(sends) == 1
        move(8, 11)
        assert not store.checkins(doctor, visit)["entries"]
        assert store.checkins(patient, visit)["entries"]

        page.reload()
        expect(receipt).to_contain_text("这次回复已保存", timeout=8500)
        expect(entry).to_have_count(0)
        receipt.get_by_role("button", name="查看已署名回复", exact=True).click(timeout=3000)
        signed = receipt.get_by_role("region", name="已署名回复原文", exact=True)
        expect(signed).to_contain_text(corrected_text if corrected else original_text or "患者当时选择「变重了」")
        expect(signed).to_contain_text(note)
        expect(signed).to_contain_text("合成署名医生")
        expect(signed).to_be_focused()
        if corrected:
            expect(signed).not_to_contain_text(original_text)
        assert len(sends) == 1
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


@pytest.mark.parametrize("ending", ["list-recovers", "ownership-changes"])
def test_doctor_can_verify_recent_signature_while_checkin_list_is_down(browser, cadence, ending):
    _, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    _, doctor_key = store.issue_staff("合成署名医生", "doctor")
    incoming, _ = store.issue_staff("合成接手医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    _, terminal_key = store.issue_staff("合成院内终端", "terminal")
    doctor, nurse, terminal = map(store.login, (doctor_key, nurse_key, terminal_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成签发断线", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "科室电话见出院小结", "appointment": (day + timedelta(days=14)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    patient = store.login(store.release_invitation(nurse, visit, 1, uuid4().hex))
    original = "合成患者原话。"
    signed = "刚确认并署名的合成回复。"
    checkin = store.record_checkin(patient, visit, 1, "same", original, uuid4().hex)
    store.refer_checkin(nurse, visit, checkin)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 680}, has_touch=True, service_workers="block") as handset,
    ):
        page = handset.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        entry = page.locator("#checkin-" + checkin)
        draft = entry.get_by_label("写下给患者的近况回复", exact=True)
        draft.fill(signed)
        intercepted = []
        writes = []
        page.on("request", lambda request: writes.append(request.url)
                if request.method == "POST" and request.url.endswith("/checkins/reply") else None)

        def suspend_list(route):
            intercepted.append(route.request.url)
            route.fulfill(status=503, json={"error": "合成近况列表短时不可用。"})

        page.route("**/checkins", suspend_list)
        with page.expect_response("**/checkins/reply") as exchange:
            entry.get_by_role("button", name="回复这条近况", exact=True).click()
        assert exchange.value.ok
        receipt = page.get_by_role("region", name="医生近况回复回执", exact=True)
        expect(receipt).to_contain_text("这次回复已保存")
        expect(receipt).to_contain_text("近况暂时无法刷新")
        assert intercepted
        open_record = receipt.get_by_role("button", name="查看已署名回复", exact=True)
        with page.expect_response("**/checkins/signed-reply/" + checkin) as exact:
            open_record.click(timeout=2200)
        assert exact.value.ok and exact.value.json()["checkin"] == checkin
        detail = receipt.get_by_role("region", name="已署名回复原文", exact=True)
        expect(detail).to_contain_text(original)
        expect(detail).to_contain_text(signed)
        expect(detail).to_contain_text("合成署名医生")
        expect(detail).to_be_focused()
        expect(receipt).to_contain_text("近况暂时无法刷新")
        receipt.get_by_role("button", name="收起原文", exact=True).click()
        expect(detail).to_have_count(0)
        expect(open_record).to_be_focused()
        expect(receipt).to_contain_text("这次回复已保存")
        expect(draft).to_have_count(0)
        expect(entry.get_by_role("button", name="回复这条近况", exact=True)).to_have_count(0)

        if ending == "list-recovers":
            page.unroute("**/checkins", suspend_list)
            receipt.get_by_role("button", name="重新读取近况", exact=True).click()
            expect(entry.locator("#report-reply-" + checkin)).to_contain_text(signed)
        else:
            def handoff(route):
                current = store.terminal_status(terminal)["visits"][0]
                store.terminal_reassign(terminal, visit, "doctor", incoming, current["doctor_basis"], uuid4().hex)
                route.continue_()

            path = "**/checkins/signed-reply/" + checkin
            page.route(path, handoff, times=1)
            with page.expect_response(path) as denied:
                open_record.click()
            assert denied.value.status == 404
            expect(entry).to_have_count(0)
            expect(page.get_by_text(signed, exact=True)).to_have_count(0)
            assert checkin not in page.evaluate("JSON.stringify(sessionStorage)")
        expect(receipt).to_have_count(0)
        assert len(writes) == 1
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


def test_signed_archives_remain_pinned_to_the_current_doctor_and_request_version(team_on_controlled_clock, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team_on_controlled_clock
    _, move, _ = cadence
    move(0, 9)
    original = "合成患者原始输入。"
    correction = "合成患者追加更正。"
    original_reply = "合成原始署名回复。"
    correction_reply = "合成更正署名回复。"
    checkin = report(patient, path, "worse", original).json()["id"]
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
    assert send(doctor, path + "/checkins/reply", {"checkin": checkin, "body": original_reply}).is_success
    move(0, 10)
    amendment = amend(patient, path, checkin, "better", correction).json()["id"]
    action = {"checkin": checkin, "amendment": amendment, "kind": "refer", "body": ""}
    assert nurse_checkin_action(nurse, path, "amend/action", action).is_success
    assert send(doctor, path + "/checkins/amend/action", {**action, "kind": "reply", "body": correction_reply}).is_success
    move(0, 11)
    newest = path + "/checkins/signed-reply/" + checkin
    index = path + "/checkins/signed-replies"
    corrected_url = newest + "?amendment=" + amendment
    baseline_response = doctor.get(newest)
    assert baseline_response.is_success and baseline_response.headers["cache-control"] == "no-store"
    assert baseline_response.json()["source"] == original and baseline_response.json()["body"] == original_reply
    assert baseline_response.json()["trend"] == "worse"
    copied = doctor.get(corrected_url).json()
    assert copied["source"] == correction and copied["body"] == correction_reply
    assert copied["trend"] == "better"
    assert doctor.get(newest + "?amendment=" + uuid4().hex).status_code == 404
    timeline = doctor.get(index).json()
    assert [item["amendment"] for item in timeline["replies"]] == [amendment, None]
    assert all(set(item) == {"checkin", "amendment", "author", "at"} for item in timeline["replies"])
    assert doctor.get(index + "?before=" + uuid4().hex + ":").json() == {"replies": [], "before": None}
    for unauthorized in (patient, nurse, terminal):
        denied = unauthorized.get(corrected_url)
        assert denied.status_code == 403 and correction_reply not in denied.text
        assert unauthorized.get(index).status_code == 403
    replacement, incoming = provision("doctor", "合成接班医生")
    with incoming:
        assert incoming.get(corrected_url).status_code == 404
        assert reassign(terminal, visit, "doctor", replacement).is_success
        assert doctor.get(corrected_url).status_code == 404
        assert doctor.get(index).status_code == 404
        assert incoming.get(corrected_url).json() == copied
        assert incoming.get(index).json() == timeline


def test_incoming_doctor_can_find_the_original_and_corrected_signed_replies_after_seven_days(browser, cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 9).date()
    _, doctor_key = store.issue_staff("合成原签发医生", "doctor")
    incoming_id, incoming_key = store.issue_staff("合成接班医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    doctor, incoming, nurse, terminal = map(store.login, (doctor_key, incoming_key, nurse_key, terminal_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成病例署名沿革", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "010-55550123", "appointment": (day + timedelta(days=14)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    patient = store.login(store.release_invitation(nurse, visit, 1, uuid4().hex))

    def sign(number):
        source = f"合成第 {number} 条近况。"
        reply = f"合成第 {number} 条署名回复。"
        checkin = store.record_checkin(patient, visit, 1, "same", source, uuid4().hex)
        store.refer_checkin(nurse, visit, checkin)
        store.reply_checkin(doctor, visit, checkin, reply)
        return checkin

    original = sign(0)
    move(0, 10)
    change = store.amend_checkin(patient, visit, original, "", "better", "合成更正的原话。", uuid4().hex)
    store.act_on_amendment(nurse, visit, original, change, "refer", "")
    store.act_on_amendment(doctor, visit, original, change, "reply", "合成更正的署名回复。")
    for minute in range(1, 13):
        move(0, 10, minute)
        sign(minute)
    move(8, 9)
    current = store.terminal_status(terminal)["visits"][0]
    store.terminal_reassign(terminal, visit, "doctor", incoming_id, current["doctor_basis"], uuid4().hex)
    assert not store.checkins(incoming, visit)["entries"]

    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 820}, has_touch=True) as clinic,
    ):
        page = clinic.new_page()
        queries = []
        page.on("request", lambda request: queries.append(request.method)
                if "/checkins/signed-repl" in request.url else None)
        page.goto(origin + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(incoming_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        expect(page.get_by_role("heading", name="合成病例署名沿革", exact=True)).to_be_visible()
        archive = page.get_by_text("署名回复记录", exact=True)
        assert not queries
        archive.click(timeout=2500)
        history = page.get_by_role("group", name="署名回复记录", exact=True)
        listed = history.get_by_role("listitem")
        expect(listed).to_have_count(12)
        expect(history).not_to_contain_text("合成第 12 条署名回复。")
        page.evaluate("""() => {
          const live = window.fetch;
          window.fetch = async (path, options) => {
            const response = await live(path, options);
            if (!path.includes('/checkins/signed-replies?before=')) return response;
            window.fetch = live;
            return new Promise(resolve => {
              window.releaseSyntheticReplyPage = () => resolve(response);
              document.documentElement.dataset.replyPage = 'held';
            });
          };
        }""")
        older = history.get_by_role("button", name="读取更早的回复", exact=True, include_hidden=True)
        older.click()
        expect(page.locator("html")).to_have_attribute("data-reply-page", "held")
        archive.click()
        expect(older).to_be_hidden()
        page.evaluate("() => window.releaseSyntheticReplyPage()")
        expect(older).to_be_enabled()
        archive.click()
        expect(listed).to_have_count(12)
        older.click()
        expect(listed).to_have_count(14)
        for offset, evidence, message in (
            (12, "合成更正的原话。", "合成更正的署名回复。"),
            (13, "合成第 0 条近况。", "合成第 0 条署名回复。"),
        ):
            listed.nth(offset).get_by_role("button", name="查看署名原文", exact=True).click()
            detail = history.get_by_role("region", name="已署名回复原文", exact=True)
            expect(detail).to_be_focused()
            expect(detail).to_contain_text(evidence)
            expect(detail).to_contain_text(message)
            expect(detail).to_contain_text("合成原签发医生")
        assert queries == ["GET", "GET", "GET", "GET", "GET"]
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
