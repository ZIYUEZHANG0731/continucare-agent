from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — browser engines
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared clock
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_summary import HandoffSummaries
from continucare_v2.store import WorkflowError


@pytest.fixture
def reply_case(cadence):
    _, move, scheduler = cadence
    start = move(0, 10).date()
    store = scheduler.store
    _, doctor_code = store.issue_staff("合成随访医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = store.login(doctor_code), store.login(nurse_code)
    plan = {
        "kind": "check-appointment", "label": "合成准备事项随访", "instruction": "合成计划。",
        "provenance": "已核对的合成纸质安排", "appointment": (start + timedelta(days=5)).isoformat(),
        "contact": "010-55550001，工作日 9–17 点",
    }
    visit = store.publish(doctor, plan, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    checkin = store.record_checkin(patient, visit, 1, "same", "合成近况。", uuid4().hex)
    store.refer_checkin(nurse, visit, checkin, assignment=store.detail(nurse, visit)["reply_draft_scope"])
    return store, visit, checkin, invite, patient, doctor, doctor_code, nurse, plan, start, move


@pytest.mark.parametrize("invalidated", ["amendment", "expired", "revised", "complete"])
def test_signed_reply_task_is_independent_and_cannot_complete_a_superseded_record(reply_case, invalidated):
    store, visit, checkin, _, patient, doctor, _, nurse, plan, today, move = reply_case
    due = (today + timedelta(days=1)).isoformat()
    expected = (1, False, store.detail(doctor, visit)["reply_draft_scope"])
    key = uuid4().hex
    message = "合成回复。"
    with pytest.raises(WorkflowError, match="准备期限"):
        store.reply_checkin(doctor, visit, checkin, message, request_id=key, expected_plan=expected,
                            task_due=(today + timedelta(days=6)).isoformat())
    assert not store.checkins(patient, visit)["entries"][0]["reply"]
    signed = store.reply_checkin(doctor, visit, checkin, message, request_id=key, expected_plan=expected, task_due=due)
    assert signed["saved"]
    with pytest.raises(WorkflowError, match="已用于其他回复"):
        store.reply_checkin(doctor, visit, checkin, message, request_id=key, expected_plan=expected,
                            task_due=today.isoformat())
    assert store.reply_checkin(doctor, visit, checkin, message, request_id=key, expected_plan=expected,
                              task_due=due) == signed
    assert store.checkin_reply_task(patient, visit, checkin, None)["state"] == "pending"
    with pytest.raises(WorkflowError):
        store.checkin_reply_task(doctor, visit, checkin, None, complete=True)
    store.open_checkin_reply(patient, visit, checkin, None)
    assert store.checkin_reply_task(patient, visit, checkin, None)["state"] == "pending"
    if invalidated == "complete":
        complete = store.checkin_reply_task(patient, visit, checkin, None, complete=True)
        assert complete["state"] == "completed"
        move(2, 10)
        assert store.checkin_reply_task(patient, visit, checkin, None, complete=True) == complete
        assert store.checkins(nurse, visit)["entries"][0]["reply_task"] == complete
        assert store.archived_checkin_reply(doctor, visit, checkin, None)["reply_task"] == complete
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM access_events WHERE action='patient_completed_reply_task'").fetchone()[0] == 1
        return
    if invalidated == "amendment":
        change = store.amend_checkin(patient, visit, checkin, "", "same", "合成更正。", uuid4().hex)
        store.act_on_amendment(nurse, visit, checkin, change, "refer", "",
                               assignment=store.detail(nurse, visit)["reply_draft_scope"])
        assert store.act_on_amendment(doctor, visit, checkin, change, "reply", "合成更正回复。",
                                      request_id=uuid4().hex, expected_plan=expected, task_due=due)["saved"]
        assert store.checkin_reply_task(patient, visit, checkin, change, complete=True)["state"] == "completed"
    elif invalidated == "expired":
        move(2, 10)
    else:
        store.replace(doctor, visit, 1, False, plan)
    assert store.checkin_reply_task(patient, visit, checkin, None)["state"] == (
        "expired" if invalidated == "expired" else "superseded"
    )
    with pytest.raises(WorkflowError, match="过期或需要核对新安排"):
        store.checkin_reply_task(patient, visit, checkin, None, complete=True)


def test_reply_task_rejects_other_patient_and_staff_sessions(reply_case):
    from starlette.testclient import TestClient

    store, visit, checkin, invite, patient, doctor, doctor_code, nurse, plan, start, _ = reply_case
    expected = (1, False, store.detail(doctor, visit)["reply_draft_scope"])
    store.reply_checkin(doctor, visit, checkin, "合成回复。", request_id=uuid4().hex,
                        expected_plan=expected, task_due=start.isoformat())
    path = "/api/visits/" + visit + "/checkins/reply-task"
    other = store.publish(doctor, {**plan, "label": "另一份合成随访"}, uuid4().hex,
                          nurse=store.session_account(nurse))["id"]
    other_invite = store.release_invitation(nurse, other, 1, uuid4().hex)
    app = create_pilot_app(store.path, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as client:
        assert send(client, "/api/invite", {"code": invite}).is_success
        assert client.get(path, params={"checkin": checkin}).json()["state"] == "pending"
        assert send(client, path, {"checkin": uuid4().hex}).status_code == 404
        assert send(client, "/api/invite", {"code": other_invite}).is_success
        assert send(client, path, {"checkin": checkin}).status_code == 404
        assert send(client, "/api/login", {"code": doctor_code}).is_success
        assert send(client, path, {"checkin": checkin}).status_code == 403
    assert store.checkin_reply_task(patient, visit, checkin, None)["state"] == "pending"


def test_signed_handoff_carries_observed_preparation_and_preserves_the_original_snapshot(reply_case):
    store, visit, checkin, _, patient, doctor, _, _, _, start, move = reply_case
    assignment = store.detail(doctor, visit)["reply_draft_scope"]
    store.reply_checkin(doctor, visit, checkin, "合成回复。", request_id=uuid4().hex,
                        expected_plan=(1, False, assignment), task_due=start.isoformat())
    summaries = HandoffSummaries(store)
    before = summaries.preview(doctor, visit, "", "")
    day = start.isoformat()
    original = summaries.sign(doctor, visit, day, day, uuid4().hex,
                              summaries.preview(doctor, visit, day, day)["basis"], 1, "")
    task = before["snapshot"]["preparation"][0]
    assert task == {"checkin": checkin, "amendment": "", "due_day": day, "state": "pending", "completed_at": None}
    move(0, 10, 20)
    receipt = store.checkin_reply_task(patient, visit, checkin, None, complete=True)
    fresh = summaries.preview(doctor, visit, day, day)
    assert fresh["snapshot"]["preparation"] == [{"checkin": checkin, "amendment": "", **receipt}]
    signed = summaries.sign(doctor, visit, day, day, uuid4().hex, fresh["basis"], 1, "")
    assert signed["id"] != original["id"]
    assert "待患者核对" in summaries.signed_page(doctor, visit, original["id"])
    assert "患者已确认核对" in summaries.signed_page(doctor, visit, signed["id"])


def test_reply_task_waits_for_current_hospital_details_but_completed_receipt_survives_outage(tmp_path, browser):
    from starlette.testclient import TestClient
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader
    from continucare_v2.pilot_store import PilotStore, local_day

    store = PilotStore(tmp_path / "reply-task-hospital.sqlite")
    day = local_day()
    appointment = (day + timedelta(days=4)).isoformat()
    doctor_id, doctor_code = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    availability = "current"

    def upstream(*_args):
        if availability == "offline":
            return 503, {}
        return 200, hospital_bundle(appointment, time="10:10" if availability == "changed" else "09:40")

    with stub_api(upstream) as address:
        reader = HospitalReader(address)
        for account in (doctor_id, nurse_id):
            store.set_hospital_scope(account, hospital_namespace(address), "TEST-A", "合成院内随访")
        authority = read_visit(reader, "TEST-A")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成院内随访", "instruction": "合成安排。",
            "provenance": "合成已签安排", "appointment": appointment, "contact": "010-55550123",
        }, uuid4().hex, authority, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        checkin = store.record_checkin(patient, visit, 1, "unsure", "合成近况。", uuid4().hex)
        store.refer_checkin(nurse, visit, checkin, assignment=store.detail(nurse, visit)["reply_draft_scope"])
        store.reply_checkin(doctor, visit, checkin, "请核对本次复诊安排。", request_id=uuid4().hex,
                            expected_plan=(1, False, store.detail(doctor, visit)["reply_draft_scope"]),
                            task_due=day.isoformat())
        with (
            voice_browser_server(store.path, None, hospital=reader) as origin,
            browser.new_context(viewport={"width": 390, "height": 820}, has_touch=True) as handset,
        ):
            page = handset.new_page()
            page.add_init_script("""(() => {
              const realFetch = window.fetch;
              window.fetch = async (path, options) => {
                const response = await realFetch(path, options);
                if (!String(path).endsWith('/appointment?revision=1')) return response;
                window.fetch = realFetch;
                return new Promise(resolve => {
                  window.releaseAppointment = () => resolve(response);
                  document.documentElement.dataset.heldAppointment = 'yes';
                });
              };
            })();""")
            page.goto(origin + "/preparation#invite=" + invite)
            expect(page.locator("html")).to_have_attribute("data-held-appointment", "yes")
            page.get_by_role("button", name="查看近况回复", exact=True).click()
            task = page.get_by_role("region", name="医生签发的复诊准备", exact=True)
            expect(task).to_contain_text("暂时无法核对")
            confirmation = task.get_by_role("button", name="我已核对本次安排", exact=True)
            expect(confirmation).to_have_count(0)
            draft = page.get_by_label("想告诉护士的变化", exact=True)
            draft.fill("合成近况尚未提交。")
            page.evaluate("window.releaseAppointment()")
            expect(confirmation).to_be_visible()
            expect(draft).to_have_value("合成近况尚未提交。")
            expect(draft).to_be_focused()
            saved_slot = page.locator('[data-appointment="time"]')
            expect(saved_slot).to_have_text("09:40")
            availability = "offline"
            with page.expect_response("**/checkins/reply-task") as blocked:
                confirmation.click()
            assert blocked.value.status == 409
            expect(saved_slot).to_be_hidden()
            expect(confirmation).to_have_count(0)
            expect(task).to_contain_text("暂时无法核对")
            availability = "current"
            page.get_by_text("核对纸面安排", exact=True).click()
            page.get_by_label("纸面报到时间", exact=True).fill("09:40")
            page.get_by_role("button", name="核对填写的项目", exact=True).click()
            expect(page.locator("#paper-comparison-result")).to_contain_text("已填写的项目相符")
            expect(confirmation).to_be_visible()
            expect(draft).to_have_value("合成近况尚未提交。")
        route = f"/api/visits/{visit}/checkins/reply-task"
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=reader)
        with TestClient(app, base_url=ORIGIN) as client:
            assert send(client, "/api/invite", {"code": invite}).is_success
            for availability in ("changed", "offline"):
                blocked = send(client, route, {"checkin": checkin})
                assert blocked.status_code == 409 and blocked.json()["code"] == "appointment_unconfirmed"
                assert client.get(route, params={"checkin": checkin}).json()["state"] == "pending"
            availability = "current"
            first = send(client, route, {"checkin": checkin})
            assert first.is_success and first.json()["state"] == "completed"
            availability = "offline"
            repeated = send(client, route, {"checkin": checkin})
            assert repeated.is_success and repeated.json() == first.json()


def test_doctor_and_patient_share_completion_receipt_after_lost_response(browser, reply_case):
    store, visit, checkin, invite, _, doctor, doctor_code, _, _, start, _ = reply_case
    with voice_browser_server(store.path, None) as origin, browser.new_context() as clinic, browser.new_context(
        viewport={"width": 390, "height": 820}, has_touch=True,
    ) as handset:
        staff = clinic.new_page()
        staff.goto(origin + "/preparation")
        staff.get_by_label("访问码", exact=True).fill(doctor_code)
        staff.get_by_role("button", name="进入工作区", exact=True).click()
        staff.get_by_role("button", name="合成准备事项随访", exact=False).click()
        reply = staff.locator("#checkin-" + checkin)
        reply.get_by_label("写下给患者的近况回复", exact=True).fill("这条合成回复含有复诊准备。")
        reply.get_by_text("附上复诊准备", exact=True).click()
        reply.get_by_label("核对本次复诊安排的期限", exact=True).fill(start.isoformat())
        with staff.expect_response("**/checkins/reply") as signed:
            reply.get_by_role("button", name="回复这条近况", exact=True).click()
        assert signed.value.ok and signed.value.request.post_data_json["task_due"] == start.isoformat()

        patient = handset.new_page()
        patient.goto(origin + "/preparation#invite=" + invite)
        with patient.expect_response("**/checkins/reply-open") as opened:
            patient.get_by_role("button", name="查看近况回复", exact=True).click()
        assert opened.value.ok
        target = patient.get_by_role("region", name="医生签发的复诊准备", exact=True)
        expect(target).to_contain_text("待核对")
        patient.evaluate("""() => {
          const realFetch = window.fetch;
          window.fetch = async (path, options) => {
            const response = await realFetch(path, options);
            if (!path.endsWith('/checkins/reply-task') || options?.method !== 'POST') return response;
            await response.text();
            window.fetch = realFetch;
            throw new TypeError('合成完成回包丢失');
          };
        }""")
        with patient.expect_response("**/checkins/reply-task") as saved:
            target.get_by_role("button", name="我已核对本次安排", exact=True).click()
        assert saved.value.ok
        expect(target).to_contain_text("完成结果待核对")
        with patient.expect_response("**/checkins/reply-task?*") as checked:
            target.get_by_role("button", name="核对准备结果", exact=True).click()
        assert checked.value.ok and checked.value.request.method == "GET"
        expect(target).to_contain_text("你已确认核对")
        assert store.checkins(doctor, visit)["entries"][0]["reply_task"] == checked.value.json()
        staff.bring_to_front()
        staff.get_by_role("button", name="更新计划", exact=True).click()
        expect(reply.get_by_role("region", name="医生签发的复诊准备", exact=True)).to_contain_text("患者已确认核对")
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkin_reply_opens").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM access_events WHERE action='patient_completed_reply_task'").fetchone()[0] == 1
