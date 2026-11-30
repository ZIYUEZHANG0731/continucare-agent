from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_patient_discharge import ORIGIN, send
from test_patient_entry import team_case

from continucare_v2.pilot import create_pilot_app


def commands(day):
    def build(generation, body, action="save"):
        snapshot = {"body": body, "trend": "same", "prepared_day": day.isoformat(), "mode": "ordinary"} if action == "save" else {}
        return {"revision": "1", "generation": str(generation), "request_id": uuid4().hex, "action": action, **snapshot}
    return build


def test_patient_draft_versions_reconcile_without_sending_or_removing_newer_text(cadence):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    visit, _, invitation, nurse, nurse_key, _ = team_case(store, day, scheduler, fields)
    path = "/api/visits/" + visit
    endpoint = path + "/report-draft"
    make = commands(day)
    app = create_pilot_app(store.path, origin=ORIGIN)
    with (
        TestClient(app, base_url=ORIGIN) as phone,
        TestClient(app, base_url=ORIGIN) as second,
        TestClient(app, base_url=ORIGIN) as clinic,
    ):
        for client in (phone, second):
            assert send(client, "/api/invite", {"code": invitation}).is_success
        assert send(clinic, "/api/login", {"code": nurse_key}).is_success
        assert phone.get(endpoint).json() == {"generation": 0, "draft": None}
        old = make(0, "第一份合成草稿。")
        receipt = send(phone, endpoint, old)
        assert receipt.status_code == 200
        assert receipt.json()["generation"] == 1
        assert send(phone, endpoint, old).json() == receipt.json()
        assert second.get(endpoint).json()["draft"]["body"] == "第一份合成草稿。"
        assert second.get(path).json()["report_draft"]["generation"] == 1
        assert clinic.get(endpoint).status_code == 403
        assert "report_draft" not in clinic.get(path).json()
        assert not store.checkins(nurse, visit)["entries"]

        latest = make(1, "另一台设备保存了不同的合成文字。")
        assert send(second, endpoint, latest).json()["generation"] == 2
        assert send(phone, endpoint, make(1, "这台设备也改了。")).status_code == 409
        assert send(phone, endpoint, old).status_code == 409
        report = {"revision": "1", "trend": "same", "body": "第一份内容已核对并发送。",
                  "prepared_day": day.isoformat(), "separate": "1", "request_id": uuid4().hex, "draft_generation": "1"}
        assert send(phone, path + "/checkins", report).status_code == 201
        assert phone.get(endpoint).json()["draft"]["body"] == latest["body"]
        assert send(phone, path + "/checkins", {**report, "request_id": uuid4().hex, "draft_generation": "2",
                                               "body": "第二份已核对并发送。"}).status_code == 201
        assert phone.get(endpoint).json() == {"generation": 3, "draft": None}
        assert send(second, endpoint, latest).status_code == 409
        assert len(store.checkins(nurse, visit)["entries"]) == 2


def test_mobile_patient_can_resume_a_saved_draft_in_another_browser_and_keep_its_original_day(browser, cadence):
    fields, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, nurse, *_ = team_case(store, day, scheduler, fields)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    move(0, 10)
    original = "合成草稿。下午核对测量记录后再填。"
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as first,
        browser.new_context(viewport={"width": 390, "height": 820}, has_touch=True) as second,
    ):
        page = first.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        page.get_by_role("link", name="填写今天的近况", exact=True).click(timeout=5_000)
        note = page.get_by_label("想告诉护士的变化", exact=True)
        note.fill(original)
        page.get_by_role("button", name="保存草稿", exact=True).click(timeout=2_500)
        expect(page.get_by_text("草稿已保存到随访账号", exact=False)).to_be_visible()
        assert not store.checkins(nurse, visit)["entries"]
        assert not page.evaluate("""(text) => [localStorage, sessionStorage].some(storage =>
          Object.values(storage).some(value => value.includes(text)))""", original)
        page.close()

        move(1, 10)
        other = second.new_page()
        other.goto(origin + "/preparation#invite=" + invite)
        restored = other.get_by_label("想告诉护士的变化", exact=True)
        expect(restored).to_have_value("")
        other.get_by_role("button", name="继续上次草稿", exact=True).click()
        expect(restored).to_have_value(original)
        expect(restored).to_be_focused()
        warning = other.locator("#scheduled-draft-warning")
        expect(warning).to_contain_text("原先填写的内容还在")
        expect(other.get_by_role("button", name="提交近况", exact=True)).to_be_disabled()
        warning.get_by_role("button", name="作为独立近况继续", exact=True).click()
        other.get_by_label("和上次比怎么样？").select_option("unsure")
        with other.expect_request("**/checkins", timeout=5_000) as sent:
            other.get_by_role("button", name="提交近况", exact=True).click()
        assert sent.value.post_data_json["prepared_day"] == day.isoformat()
        assert sent.value.post_data_json["separate"] == "1"
        assert sent.value.post_data_json["draft_generation"] == "1"
        expect(other.get_by_text(original, exact=True)).to_be_visible()
        assert len(store.checkins(nurse, visit)["entries"]) == 1
        assert scheduler.status(patient, visit)["today"]["stage"] == "due"


def test_checkin_consumes_a_known_draft_intent_even_when_the_original_write_is_delayed(cadence):
    _, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, nurse, *_ = team_case(store, day)
    endpoint = "/api/visits/" + visit
    app = create_pilot_app(store.path, origin=ORIGIN)
    make = commands(day)
    with TestClient(app, base_url=ORIGIN) as phone:
        assert send(phone, "/api/invite", {"code": invite}).is_success
        draft = make(0, "已保存但回执未收到的合成文字。")
        assert send(phone, endpoint + "/report-draft", draft).is_success
        report = {"revision": "1", "trend": "same", "body": draft["body"], "prepared_day": day.isoformat(),
                  "request_id": uuid4().hex, "draft_request": draft["request_id"]}
        assert send(phone, endpoint + "/checkins", report).status_code == 201
        assert phone.get(endpoint + "/report-draft").json() == {"generation": 2, "draft": None}
        assert send(phone, endpoint + "/report-draft", draft).status_code == 409

        delayed = make(2, "保存还没送达的合成文字。")
        raw = {**report, "body": delayed["body"], "request_id": uuid4().hex, "draft_request": delayed["request_id"]}
        assert send(phone, endpoint + "/checkins", raw).status_code == 201
        assert send(phone, endpoint + "/report-draft", delayed).status_code == 409
        assert phone.get(endpoint + "/report-draft").json() == {"generation": 2, "draft": None}
        assert len(store.checkins(nurse, visit)["entries"]) == 2


def test_re_signed_plan_does_not_adopt_an_older_ordinary_draft_as_its_checkin(cadence):
    _, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成新版计划医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成新版计划护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    fields = {"kind": "check-appointment", "label": "合成旧版草稿", "instruction": "合成旧版安排。",
              "provenance": "合成签署", "contact": "010-55550123", "appointment": (day + timedelta(days=5)).isoformat()}
    visit = store.publish(doctor, fields, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    endpoint = "/api/visits/" + visit
    app = create_pilot_app(store.path, origin=ORIGIN)
    make = commands(day)
    with TestClient(app, base_url=ORIGIN) as phone:
        assert send(phone, "/api/invite", {"code": invite}).is_success
        first = make(0, "原计划的合成草稿。")
        assert send(phone, endpoint + "/report-draft", first).is_success
        revised = {key: value for key, value in fields.items() if key != "label"}
        store.replace(doctor, visit, 1, False, {**revised, "instruction": "合成新版安排。"})
        resave = {**make(1, "继续编辑原计划的合成草稿。"), "revision": "2", "origin_revision": "1"}
        posted = send(phone, endpoint + "/report-draft", resave)
        assert posted.is_success and posted.json()["draft"]["origin_revision"] == 1
        report = {"revision": "2", "trend": "same", "body": resave["body"], "prepared_day": day.isoformat(),
                  "request_id": uuid4().hex, "draft_generation": "2"}
        assert send(phone, endpoint + "/checkins", report).status_code == 409
        assert not store.checkins(nurse, visit)["entries"]
        assert phone.get(endpoint + "/report-draft").json()["draft"]["body"] == resave["body"]
        assert send(phone, endpoint + "/checkins", {**report, "separate": "1"}).status_code == 201
        assert phone.get(endpoint + "/report-draft").json()["draft"] is None


def test_phone_can_send_after_unknown_draft_receipt_without_leaving_already_submitted_text(browser, cadence):
    _, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, nurse, *_ = team_case(store, day)
    text = "合成手机内容。草稿回执丢失后仍能提交。"
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as device,
    ):
        phone = device.new_page()
        phone.goto(origin + "/preparation#invite=" + invite)
        report = phone.get_by_label("想告诉护士的变化", exact=True)
        report.fill(text)
        phone.evaluate("""() => {
          const real = window.fetch;
          window.fetch = async (path, options) => {
            const response = await real(path, options);
            if (!path.endsWith('/report-draft') || options?.method !== 'POST' || !response.ok) return response;
            window.frozenDraft = JSON.parse(options.body);
            window.fetch = real;
            return new Response("{}", {status:503, headers:{"Content-Type":"application/json"}});
          };
        }""")
        phone.get_by_role("button", name="保存草稿", exact=True).click()
        expect(phone.get_by_role("button", name="重试保存草稿", exact=True)).to_be_visible()
        expect(report).to_have_value(text)
        assert not store.checkins(nurse, visit)["entries"]
        with phone.expect_response("**/checkins") as submitted:
            phone.get_by_role("button", name="提交近况", exact=True).click()
        assert submitted.value.ok
        assert submitted.value.request.post_data_json["draft_request"] == phone.evaluate("window.frozenDraft.request_id")
        expect(phone.get_by_text(text, exact=True)).to_be_visible()
        path = origin + "/api/visits/" + visit + "/report-draft"
        assert phone.request.get(path).json() == {"generation": 2, "draft": None}
        expect(phone.get_by_role("button", name="继续上次草稿", exact=True)).to_have_count(0)
        expect(phone.get_by_role("button", name="重试保存草稿", exact=True)).to_have_count(0)


@pytest.mark.parametrize("interrupt", [False, True], ids=["connected", "first-read-fails"])
def test_browser_return_retains_unsaved_patient_text_across_a_read_failure_and_shift_change(browser, cadence, interrupt):
    _, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    visit, _, invite, _, _, _ = team_case(store, day)
    new_nurse, new_code = store.issue_staff("合成接班人员", "nurse")
    _, terminal_code = store.issue_staff("合成终端", "terminal")
    terminal = store.login(terminal_code)
    next_session = store.login(new_code)
    saved = "第一段已保存的合成近况。"
    unsaved = saved + "后来补写的一段，仍在编辑。"
    path = "/api/visits/" + visit
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 750}, has_touch=True,
    ) as phone:
        patient = phone.new_page()
        patient.goto(origin + "/preparation#invite=" + invite)
        note = patient.get_by_label("想告诉护士的变化", exact=True)
        note.fill(saved)
        patient.get_by_role("button", name="保存草稿", exact=True).click()
        expect(patient.get_by_text("草稿已保存到随访账号", exact=False)).to_be_visible()
        note.fill(unsaved)
        note.evaluate("node => node.setSelectionRange(3, 9, 'backward')")
        if interrupt:
            patient.evaluate("""() => {
              const available = window.fetch;
              window.fetch = (url, options) => {
                if (url !== "/api/visits") return available(url, options);
                window.fetch = available;
                return Promise.reject(new Error("合成断网"));
              };
              window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
            }""")
            expect(patient.get_by_role("alert")).to_contain_text("连接暂时中断")
            expect(note).to_have_value(unsaved)
            expect(note).to_be_focused()
            assert note.evaluate("node => [node.selectionStart, node.selectionEnd, node.selectionDirection]") == [3, 9, "backward"]

        current = next(item for item in store.terminal_status(terminal)["visits"] if item["id"] == visit)
        store.terminal_reassign(terminal, visit, "nurse", new_nurse, current["nurse_basis"], uuid4().hex)
        with patient.expect_response("**" + path + "/checkins", timeout=8_000) as revalidated:
            patient.evaluate("""(hadFailure) => window.dispatchEvent(hadFailure ? new PopStateEvent("popstate")
              : new PageTransitionEvent("pageshow", { persisted: true }))""", interrupt)
        assert revalidated.value.ok
        expect(patient.locator(".pilot-error")).to_be_empty()
        expect(note).to_have_value(unsaved)
        expect(note).to_be_focused()
        assert note.evaluate("node => [node.selectionStart, node.selectionEnd, node.selectionDirection]") == [3, 9, "backward"]
        assert patient.request.get(origin + path + "/report-draft").json()["draft"]["body"] == saved
        assert not patient.evaluate("""(text) => [localStorage, sessionStorage].some(storage =>
          Object.values(storage).some(value => value.includes(text)))""", unsaved)
        assert not store.checkins(next_session, visit)["entries"]

        patient.get_by_role("button", name="提交近况", exact=True).click()
        expect(patient.get_by_text(unsaved, exact=True)).to_be_visible()
        assert [item["body"] for item in store.checkins(next_session, visit)["entries"]] == [unsaved]


def test_browser_return_revalidates_a_replaced_patient_account_before_restoring_any_text(browser, cadence):
    _, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    _, _, original, _, _, _ = team_case(store, day)
    other_visit, _, other, _, _, _ = team_case(store, day)
    note_text = "前一位合成患者未保存的私有近况。"
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 750}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + original)
        note = page.get_by_label("想告诉护士的变化", exact=True)
        note.fill(note_text)
        assert phone.request.post(origin + "/api/invite", data={"code": other}, headers={"Origin": origin}).ok
        with page.expect_response("**/api/visits/" + other_visit + "/checkins", timeout=8_000) as checked:
            page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
        assert checked.value.ok
        expect(note).to_have_value("")
        expect(page.get_by_text(note_text, exact=True)).to_have_count(0)


def test_browser_return_preserves_the_original_plan_of_an_unsaved_draft(browser, cadence):
    _, move, scheduler = cadence
    day = move(0, 8).date()
    store = scheduler.store
    _, doctor_code = store.issue_staff("合成重签医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成接收护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    fields = {"kind": "check-appointment", "instruction": "合成原版安排。", "provenance": "合成原版签署",
              "appointment": (day + timedelta(days=4)).isoformat(), "contact": "010-55550123"}
    visit = store.publish(doctor, {**fields, "label": "合成同日换版"}, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    note_text = "原计划仍有效时填写的合成近况。"
    path = "/api/visits/" + visit
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 750}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        note = page.get_by_label("想告诉护士的变化", exact=True)
        note.fill(note_text)
        submit = page.get_by_role("button", name="提交近况", exact=True)
        expect(submit).to_be_enabled()
        store.replace(doctor, visit, 1, False, {**fields, "instruction": "合成同日新版安排。"})
        with page.expect_response("**" + path + "/checkins", timeout=8_000) as checked:
            page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
        assert checked.value.ok
        expect(page.get_by_text("合成同日新版安排。", exact=True)).to_be_visible()
        expect(note).to_have_value(note_text)
        expect(submit).to_be_disabled()
        expect(page.locator("#scheduled-draft-warning")).to_contain_text("这份草稿采用了之前的随访安排")
        page.get_by_role("button", name="保存草稿", exact=True).click()
        expect(page.get_by_text("草稿已保存到随访账号", exact=False)).to_be_visible()
        saved = page.request.get(origin + path + "/report-draft").json()["draft"]
        assert saved["origin_revision"] == 1 and saved["body"] == note_text
        assert not store.checkins(nurse, visit)["entries"]
        page.get_by_role("button", name="作为独立近况继续", exact=True).click()
        with page.expect_response("**" + path + "/checkins") as submitted:
            submit.click()
        assert submitted.value.ok
        assert submitted.value.request.post_data_json["separate"] == "1"
        assert [entry["body"] for entry in store.checkins(nurse, visit)["entries"]] == [note_text]
