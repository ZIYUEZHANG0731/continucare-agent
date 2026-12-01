from contextlib import ExitStack
from datetime import datetime, timedelta
from uuid import uuid4

from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — supported browser engines
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared controlled clock
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader


def test_four_roles_complete_one_outpatient_followup_during_hospital_outage(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    doctor_id, doctor_key = store.issue_staff("合成随访医生", "doctor")
    initial_id, initial_key = store.issue_staff("合成白班护士", "nurse")
    incoming_id, incoming_key = store.issue_staff("合成晚班护士", "nurse")
    _, terminal_key = store.issue_staff("合成医院终端", "terminal")
    doctor, initial, incoming = map(store.login, (doctor_key, initial_key, incoming_key))
    patient_label = "合成院外随访患者"
    appointment = (day + timedelta(days=14)).isoformat()
    calls = []
    online = True

    def hospital(_method, path, _body, _headers):
        response = 200 if online else 503
        calls.append((path, response))
        return response, hospital_bundle(appointment) if online else {}

    with stub_api(hospital) as upstream, ExitStack() as sessions:
        reader = HospitalReader(upstream)
        for actor in (doctor_id, initial_id, incoming_id):
            store.set_hospital_scope(actor, hospital_namespace(upstream), "TEST-A", patient_label)
        source = read_visit(reader, "TEST-A")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": patient_label, "instruction": "合成出院计划，请保存自测记录。",
            "provenance": "院内预约 · " + source["reference"], "appointment": appointment, "contact": "010-55550123",
        }, uuid4().hex, source, nurse=initial_id)["id"]
        scheduler.sign(doctor, visit, fields)
        invite = store.release_invitation(initial, visit, 1, uuid4().hex)
        address = sessions.enter_context(voice_browser_server(store.path, None, hospital=reader))

        def room(width):
            context = sessions.enter_context(browser.new_context(
                viewport={"width": width, "height": 820}, locale="zh-CN", has_touch=width < 600,
            ))
            return context.new_page()

        def staff(width, access):
            page = room(width)
            page.goto(address + "/preparation")
            page.get_by_label("访问码", exact=True).fill(access)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            return page

        patient = room(320)
        patient.goto(address + "/preparation#invite=" + invite)
        expect(patient.get_by_role("heading", name=patient_label, exact=True)).to_be_visible()
        online = False
        move(0, 17)
        task = scheduler.status(initial, visit)["tasks"][0]
        scheduler.act(initial, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        task = scheduler.status(initial, visit)["tasks"][0]
        scheduler.plan_callback(initial, visit, task["id"], day.isoformat() + "T18:00", uuid4().hex, task["basis"])

        terminal = staff(1280, terminal_key)
        assignment = terminal.get_by_role("region", name="随访运营").get_by_role("listitem").filter(has_text=visit[:12].upper())
        assignment.get_by_text("交接给另一位护士", exact=True).click()
        assignment.get_by_label("接手护士", exact=True).select_option(incoming_id)
        assignment.get_by_role("button", name="确认交接", exact=True).click()
        pending = terminal.get_by_role("button", name="接班后尚无回访记录 · 1", exact=True)
        expect(pending).to_be_visible()
        pending.click()
        expect(assignment).to_contain_text("合成晚班护士")
        capture(terminal, "terminal-assigns-original-outstanding-callback", full_page=False)

        patient.bring_to_front()
        patient.clock.set_fixed_time(move(0, 17, 15))
        question = patient.get_by_label("我想问", exact=True)
        question.fill("复诊几点到？在家测的指尖血糖怎么记录？")
        patient.get_by_role("button", name="提问", exact=True).click()
        answer = patient.locator("#personal-answer")
        expect(answer).to_contain_text("这份安排暂时无法核实")
        expect(answer.get_by_role("link", name="家庭指尖血糖怎样记录", exact=False)).to_be_visible()
        answer.get_by_role("button", name="把自测血糖加到近况", exact=True).click()
        measurement = patient.locator("#home-glucose-panel")
        measurement.get_by_label("血糖仪读数", exact=True).fill("7.40")
        measurement.get_by_label("仪器显示的单位", exact=True).select_option("mmol/L")
        measurement.get_by_label("测量时间（北京时间）", exact=True).fill(day.isoformat() + "T16:47")
        measurement.get_by_role("button", name="加到近况草稿", exact=True).click()
        note = "家庭指尖血糖 " + day.isoformat() + " 16:47（北京时间）\n读数 7.40 mmol/L"
        expect(patient.get_by_label("想告诉护士的变化", exact=True)).to_have_value(note)
        capture(patient, "patient-previews-exact-measured-value-with-his-down", full_page=False)
        with patient.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("/checkins")) as sent:
            patient.get_by_role("button", name="提交近况", exact=True).click()
        assert sent.value.ok
        checkin = sent.value.json()["id"]

        terminal.bring_to_front()
        empty = terminal.get_by_role("button", name="接班后尚无回访记录 · 0", exact=True)
        expect(empty).to_be_visible(timeout=11_000)
        empty.click()
        expect(assignment).to_contain_text("回访已结束 · 无接班处理记录")
        assert len(store.checkins(incoming, visit)["entries"]) == 1

        move(0, 17, 20)
        nurse = staff(390, incoming_key)
        case_card = nurse.get_by_role("button", name=patient_label, exact=False)
        expect(case_card).to_contain_text("1 条待核对")
        expect(case_card).not_to_contain_text("false")
        case_card.click()
        record = nurse.locator("#checkin-" + checkin)
        expect(record).to_contain_text("7.40 mmol/L")
        with nurse.expect_response("**/checkins/refer") as forwarded:
            record.get_by_role("button", name="转交这条近况", exact=True).click()
        assert forwarded.value.ok
        capture(nurse, "current-nurse-refers-the-exact-received-note", full_page=False)

        clinician = staff(1280, doctor_key)
        doctor_case = clinician.get_by_role("button", name=patient_label, exact=False)
        expect(doctor_case).not_to_contain_text("false")
        doctor_case.click()
        selected = clinician.locator("#checkin-" + checkin)
        expect(selected).to_contain_text("7.40 mmol/L")
        selected.get_by_role("button", name="起草回复", exact=True).click()
        draft = selected.get_by_role("region", name="回复建议", exact=True)
        draft.get_by_role("button", name="加入回复草稿", exact=True).click()
        output = selected.get_by_label("写下给患者的近况回复", exact=True)
        expect(output).not_to_have_value("")
        text = output.input_value()
        edited = text + "\n合成签发补充：我已核对这次测量记录。"
        output.fill(edited)
        assert not store.checkins(doctor, visit)["entries"][0]["reply"]
        move(0, 17, 27)
        with clinician.expect_response("**/checkins/reply") as signed:
            selected.get_by_role("button", name="回复这条近况", exact=True).click()
        assert signed.value.ok and signed.value.request.post_data_json["body"] == edited
        capture(clinician, "doctor-signs-edited-reply-against-the-same-entry", full_page=False)

        terminal.bring_to_front()
        terminal.get_by_role("button", name="立即更新", exact=True).click()
        expect(assignment).to_contain_text("最近一份近况回复待患者查看")
        patient.bring_to_front()
        move(0, 17, 32)
        with patient.expect_response("**/checkins/reply-open", timeout=12_000) as opened:
            patient.get_by_role("button", name="查看近况回复", exact=True).click(timeout=11_000)
        assert opened.value.ok and opened.value.request.post_data_json["checkin"] == checkin
        received = patient.locator("#report-reply-" + checkin)
        expect(received).to_contain_text("合成签发补充：我已核对这次测量记录。")
        expect(received).to_contain_text("合成随访医生")
        capture(patient, "patient-opens-the-corresponding-signed-reply", full_page=False)
        reopened_writes = []
        patient.on("request", lambda request: reopened_writes.append(request.url) if request.method == "POST" else None)
        patient.get_by_role("button", name="重看近况回复", exact=True).click()
        expect(received).to_be_focused()
        assert not reopened_writes
        terminal.bring_to_front()
        terminal.get_by_role("button", name="立即更新", exact=True).click()
        expect(assignment).to_contain_text("患者已查看最近一份近况回复")
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (visit,)).fetchone()[0] == 1
            for table in ("followup_checkin_referrals", "followup_checkin_replies", "followup_checkin_reply_opens"):
                assert db.execute("SELECT count(*) FROM " + table + " WHERE checkin_id=?", (checkin,)).fetchone()[0] == 1
            timeline = db.execute(
                """SELECT t.previous_owner,t.new_owner,h.occurred_at AS handoff,
                          f.at AS reported,n.nurse_id,n.at AS handled,d.doctor_id,d.at AS signed,o.at AS opened
                   FROM followup_staff_transfers t
                   JOIN access_events h ON h.visit_id=t.visit_id AND h.action=('reassigned_nurse:' || t.new_owner)
                   JOIN followup_checkins f ON f.visit_id=t.visit_id
                   JOIN followup_checkin_referrals n ON n.checkin_id=f.id
                   JOIN followup_checkin_replies d ON d.checkin_id=f.id
                   JOIN followup_checkin_reply_opens o ON o.checkin_id=f.id
                   WHERE t.role='nurse' AND f.id=?""",
                (checkin,),
            ).fetchone()
            assert tuple(timeline[key] for key in ("previous_owner", "new_owner", "nurse_id", "doctor_id")) == (
                initial_id, incoming_id, incoming_id, doctor_id,
            )
            handoff_at, reported_at, handled_at, signed_at, opened_at = (
                datetime.fromisoformat(timeline[key]) for key in ("handoff", "reported", "handled", "signed", "opened")
            )
            assert handoff_at < reported_at < handled_at < signed_at < opened_at
            assert handled_at - reported_at == timedelta(minutes=5)
            assert opened_at - reported_at == timedelta(minutes=17)
        assert any(code == 503 for _, code in calls)


def test_patient_finishes_one_checkin_across_two_offline_periods_and_one_staff_handoff(browser, cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 10).date()
    doctor_id, doctor_code = store.issue_staff("合成署名医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成先值班护士", "nurse")
    next_id, next_code = store.issue_staff("合成接班护士", "nurse")
    _, terminal_code = store.issue_staff("合成院内终端", "terminal")
    physician, coordinator = map(store.login, (doctor_code, nurse_code))
    appointment = (day + timedelta(days=4)).isoformat()
    patient_name = "合成两次断网病例"
    with stub_api(lambda *_: (200, hospital_bundle(appointment))) as upstream, ExitStack() as stack:
        hospital = HospitalReader(upstream)
        for account in (doctor_id, nurse_id, next_id):
            store.set_hospital_scope(account, hospital_namespace(upstream), "TEST-A", patient_name)
        selected = read_visit(hospital, "TEST-A")
        visit = store.publish(physician, {
            "kind": "check-appointment", "label": patient_name, "instruction": "合成出院安排。",
            "provenance": "院内预约 · " + selected["reference"], "contact": "010-55550123",
            "appointment": appointment,
        }, uuid4().hex, selected, nurse=nurse_id)["id"]
        invite = store.release_invitation(coordinator, visit, 1, uuid4().hex)
        address = stack.enter_context(voice_browser_server(store.path, None, hospital=hospital))
        path = "/api/visits/" + visit

        def open_page(width, code=None):
            device = stack.enter_context(browser.new_context(
                viewport={"width": width, "height": 820}, locale="zh-CN", has_touch=width < 600,
            ))
            page = device.new_page()
            if code:
                page.goto(address + "/preparation")
                page.get_by_label("访问码", exact=True).fill(code)
                page.get_by_role("button", name="进入工作区", exact=True).click()
            return page, device

        phone, device = open_page(320)
        phone.clock.install()
        phone.goto(address + "/preparation#invite=" + invite)
        field = phone.get_by_label("想告诉护士的变化", exact=True)
        field.fill("早上七点写下的合成近况。")
        device.set_offline(True)
        note = "早上七点写下的合成近况。\n断开网络后补充了一句话。"
        field.fill(note)
        with phone.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/checkins")
                                and req.method == "POST") as interrupted:
            phone.get_by_role("button", name="提交近况", exact=True).click()
        pending_payload = interrupted.value.post_data_json
        expect(phone.get_by_role("heading", name="提交结果待确认", exact=True)).to_be_visible()
        expect(field).to_have_value(note)
        assert not store.checkins(coordinator, visit)["entries"]

        device.set_offline(False)
        with phone.expect_response(lambda reply: reply.url.endswith("/checkins") and reply.request.method == "POST") as posted:
            phone.get_by_role("button", name="重试这次提交", exact=True).click()
        saved = posted.value
        assert saved.status == 201 and saved.request.post_data_json == pending_payload
        checkin = saved.json()["id"]
        label = phone.locator("#checkin-" + checkin + " [data-checkin-stage]")
        expect(label).to_have_text("已记录 · 等待护士查看")
        working = "这是另一条尚未提交的合成草稿。"
        field.fill(working)
        field.evaluate("node => { window.continuingDraft = node; node.setSelectionRange(2, 8); }")

        outgoing, _ = open_page(1280, nurse_code)
        outgoing.get_by_role("button", name=patient_name, exact=False).click()
        old_record = outgoing.locator("#checkin-" + checkin)
        expect(old_record).to_contain_text(note.splitlines()[-1])
        with outgoing.expect_response("**/checkins/review") as verified:
            old_record.get_by_role("button", name="标记已核对", exact=True).click()
        assert verified.value.ok and verified.value.request.post_data_json["checkin"] == checkin

        phone.bring_to_front()
        phone.clock.fast_forward(6000)
        expect(label).to_contain_text("护士已核对", timeout=3500)
        expect(field).to_be_focused()
        device.set_offline(True)

        terminal, _ = open_page(1280, terminal_code)
        handoff = terminal.get_by_role("region", name="随访运营").get_by_role("listitem").filter(has_text=visit[:12].upper())
        handoff.get_by_text("交接给另一位护士", exact=True).click()
        handoff.get_by_label("接手护士", exact=True).select_option(next_id)
        with terminal.expect_response("**/api/terminal/reassign") as changed:
            handoff.get_by_role("button", name="确认交接", exact=True).click()
        assert changed.value.ok
        expect(handoff).to_contain_text("合成接班护士")
        assert outgoing.evaluate("url => fetch(url).then(response => response.status)", path + "/checkins") == 404

        incoming, _ = open_page(390, next_code)
        incoming.get_by_role("button", name=patient_name, exact=False).click()
        record = incoming.locator("#checkin-" + checkin)
        expect(record).to_contain_text("护士已核对")
        expect(record).to_contain_text(note.splitlines()[-1])
        with incoming.expect_response("**/checkins/refer") as forwarded:
            record.get_by_role("button", name="转交这条近况", exact=True).click()
        assert forwarded.value.ok and forwarded.value.request.post_data_json["checkin"] == checkin

        clinician, _ = open_page(1280, doctor_code)
        clinician.get_by_role("button", name=patient_name, exact=False).click()
        referred = clinician.locator("#checkin-" + checkin)
        expect(referred).to_contain_text(note.splitlines()[-1])
        signed_text = "合成署名原文：我已核对你早上写的这一条。"
        referred.get_by_label("写下给患者的近况回复", exact=True).fill(signed_text)
        with clinician.expect_response("**/checkins/reply") as signed:
            referred.get_by_role("button", name="回复这条近况", exact=True).click()
        assert signed.value.ok and signed.value.request.post_data_json["checkin"] == checkin
        expect(referred.locator("[data-checkin-stage]")).to_have_text("医生已回复")

        phone.bring_to_front()
        phone.clock.fast_forward(6000)
        expect(phone.get_by_role("button", name="查看近况回复", exact=True)).to_have_count(0)
        expect(field).to_have_value(working)
        device.set_offline(False)
        phone.clock.fast_forward(6000)
        open_reply = phone.get_by_role("button", name="查看近况回复", exact=True)
        expect(open_reply).to_be_visible(timeout=8000)
        expect(field).to_be_focused()
        assert field.evaluate("node => [node === window.continuingDraft, node.selectionStart, node.selectionEnd]") == [
            True, 2, 8,
        ]
        with phone.expect_response("**/checkins/reply-open") as opened:
            open_reply.click()
        assert opened.value.ok and opened.value.request.post_data_json["checkin"] == checkin
        reply = phone.locator("#report-reply-" + checkin)
        expect(reply).to_contain_text("合成署名医生")
        expect(reply).to_contain_text(signed_text)
        expect(field).to_have_value(working)
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (visit,)).fetchone()[0] == 1
            for table in ("followup_checkin_referrals", "followup_checkin_replies", "followup_checkin_reply_opens"):
                assert db.execute("SELECT count(*) FROM " + table + " WHERE checkin_id=?", (checkin,)).fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM followup_staff_transfers WHERE visit_id=?", (visit,)).fetchone()[0] == 1
