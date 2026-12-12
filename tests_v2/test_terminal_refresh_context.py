from datetime import timedelta
from uuid import uuid4

from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_callback_case_entry import staff
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle
from test_previsit_transfer_policy import SOURCES, TARGET, record, teach

from continucare_v2.discharge import hospital_namespace
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.previsit_transfer import TransferReview


def refresh(page):
    with page.expect_response("**/api/terminal") as response:
        page.get_by_role("button", name="立即更新", exact=True).click()
    assert response.value.ok
    expect(page.get_by_role("button", name="立即更新", exact=True)).to_be_enabled()


def test_terminal_refresh_preserves_unsent_staff_and_scope_fields(tmp_path, browser):
    store = PilotStore(tmp_path / "terminal-forms.sqlite")
    _, key = store.issue_staff("合成终端", "terminal")
    _, replacement_key = store.issue_staff("合成接班终端", "terminal")
    doctor, _ = store.issue_staff("合成医生", "doctor")
    nurse, _ = store.issue_staff("合成护士", "nurse")
    terminal = store.login(key)
    date = (local_day() + timedelta(days=1)).isoformat()
    with (
        stub_api(lambda *_: (200, hospital_bundle(date))) as upstream,
        voice_browser_server(store.path, None, hospital=HospitalReader(upstream)) as origin,
        browser.new_context(viewport={"width": 390, "height": 844}) as context,
    ):
        page = context.new_page()
        staff(page, origin, key)
        page.get_by_text("创建医护账号", exact=True).click()
        name = page.get_by_label("医护姓名")
        role = page.get_by_label("岗位")
        name.fill("合成接班医护")
        role.select_option("nurse")
        recipient = page.get_by_label("授权给", exact=True)
        recipient.select_option(doctor)
        subject = page.get_by_label("院内患者标识", exact=True)
        subject.fill("DRAFT-1")
        display = page.get_by_label("患者显示名", exact=True)
        display.fill("合成待授权")
        page.get_by_text("撤回患者授权", exact=True).click()
        revoke_subject = page.get_by_label("撤回的院内患者标识")
        revoke_subject.fill("DRAFT-2")
        page.get_by_label("撤回哪位医护的权限").select_option(nurse)
        store.set_hospital_scope(nurse, hospital_namespace(upstream), "TEST-A", "合成既有授权")
        store.terminal_revoke(terminal, doctor)

        refresh(page)
        expect(name).to_be_visible()
        expect(name).to_have_value("合成接班医护")
        expect(role).to_have_value("nurse")
        expect(recipient).to_have_value("")
        expect(recipient.get_by_role("option", name="合成医生 · 医生")).to_have_count(0)
        expect(page.get_by_text("原选择的医护账号已不可用，请重新选择。", exact=True)).to_be_visible()
        expect(subject).to_have_value("DRAFT-1")
        expect(display).to_have_value("合成待授权")
        expect(revoke_subject).to_be_visible()
        expect(revoke_subject).to_have_value("DRAFT-2")
        expect(page.get_by_label("撤回哪位医护的权限")).to_have_value(nurse)

        page.route("**/api/terminal", lambda route: route.abort(), times=1)
        with page.expect_response("**/api/terminal/staff") as provisioned:
            page.get_by_role("button", name="创建账号", exact=True).click()
        assert provisioned.value.ok
        expect(name).to_have_value("")
        expect(role).to_have_value("")
        refresh(page)
        expect(page.get_by_label("新医护账号访问码")).to_be_visible()
        expect(name).to_have_value("")
        expect(role).to_have_value("")

        name.fill("合成新的未提交姓名")
        assert page.evaluate("""async code => (await fetch("/api/login", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }),
        })).ok""", replacement_key)
        with page.expect_response("**/api/terminal") as conflict:
            page.get_by_role("button", name="立即更新", exact=True).click()
        assert conflict.value.status == 401
        expect(page.get_by_role("banner")).to_contain_text("合成接班终端")
        page.get_by_text("创建医护账号", exact=True).click()
        expect(name).to_have_value("")
        expect(subject).to_have_value("")
        expect(page.get_by_label("新医护账号访问码")).to_have_count(0)


def test_terminal_refresh_revalidates_open_handoff_ledger(cadence, browser):
    _, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    initial, _ = store.issue_staff("合成早班", "nurse")
    final, _ = store.issue_staff("合成晚班", "nurse")
    _, desk_key = store.issue_staff("合成终端", "terminal")
    terminal = store.login(desk_key)
    visit = store.publish(store.login(doctor_key), {
        "kind": "check-appointment", "label": "合成测试病例", "instruction": "合成复诊安排。",
        "contact": "010-55550123", "provenance": "合成签署", "appointment": (day + timedelta(days=2)).isoformat(),
    }, uuid4().hex, nurse=initial)["id"]

    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        page = context.new_page()
        staff(page, origin, desk_key)
        panel = page.locator("#terminal-handoff-register")
        panel.get_by_text("交班原件与助手", exact=True).click()
        number = panel.get_by_label("交班查询编号（12 位或完整编号）")
        number.fill(visit[:12].upper())
        question = panel.get_by_label("向助手提问")
        question.fill("先核对一下交班原件，稍后再提问")
        submitted = []
        page.on("request", lambda req: submitted.append(req.method) if req.url.endswith("/handoff-question") else None)
        panel.get_by_role("button", name="查交班原件", exact=True).click()
        result = panel.get_by_role("region", name="交班核对结果")
        expect(result.get_by_text("该病例没有查到交班原件。")).to_be_visible()
        row, = store.terminal_status(terminal)["visits"]
        store.terminal_reassign(terminal, visit, "nurse", final, row["nurse_basis"], uuid4().hex)

        refresh(page)
        expect(number).to_be_visible()
        expect(number).to_have_value(visit[:12].upper())
        expect(result.get_by_text("接手人 合成晚班", exact=False)).to_be_visible()
        expect(question).to_have_value("先核对一下交班原件，稍后再提问")
        question.fill("这是尚未提交的查询草稿")
        refresh(page)
        expect(question).to_have_value("这是尚未提交的查询草稿")
        assert not submitted
        expect(result.get_by_role("listitem")).to_have_count(0)


def test_terminal_refresh_reads_current_specialty_evidence(tmp_path, browser):
    store = PilotStore(tmp_path / "terminal-specialty.sqlite")
    _, key = store.issue_staff("合成终端", "terminal")
    review = TransferReview(store)
    for source in SOURCES:
        teach(review, source)
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context, browser.new_context() as other:
        first, second = context.new_page(), other.new_page()
        for page in (first, second):
            staff(page, origin, key)
            panel = page.locator("#terminal-previsit-transfer")
            panel.locator("summary").first.click()
            panel.get_by_label("审核专科").select_option(TARGET)
            expect(panel.get_by_text("待审核", exact=True)).to_be_visible()

        panel = second.locator("#terminal-previsit-transfer")
        first.get_by_role("button", name="启用肾内科补问提示").click()
        expect(first.get_by_text("已启用", exact=True)).to_be_visible()
        refresh(second)
        expect(panel.get_by_text("已启用", exact=True)).to_be_visible()
        record(review, TARGET, ["context", "when"])
        second.evaluate("""() => {
          const onlineFetch = window.fetch;
          window.fetch = (url, options) => {
            if (url !== "/api/terminal/previsit-transfer") return onlineFetch(url, options);
            window.fetch = onlineFetch;
            return Promise.resolve(Response.json({}, { status: 503 }));
          };
        }""")
        refresh(second)
        expect(panel.get_by_text("暂时无法读取审核状态，请重试。", exact=True)).to_be_visible()
        expect(panel.get_by_role("button", name="暂停肾内科补问提示")).to_have_count(0)
        refresh(second)
        expect(panel.get_by_text("需重新审核", exact=True)).to_be_visible()
        expect(panel.get_by_role("button", name="暂停肾内科补问提示")).to_have_count(0)


def test_terminal_specialty_review_omits_unrendered_conditions(tmp_path, browser):
    store = PilotStore(tmp_path / "terminal-specialty-empty.sqlite")
    _, key = store.issue_staff("合成终端", "terminal")
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        page = context.new_page()
        staff(page, origin, key)
        panel = page.locator("#terminal-previsit-transfer")
        panel.locator("summary").first.click()
        expect(panel.get_by_text("证据不足", exact=True)).to_be_visible()
        assert "false" not in panel.inner_text()


def test_terminal_hides_old_shift_handoffs_when_range_changes(cadence, browser):
    fields, move, scheduler = cadence
    store = scheduler.store
    first = move(0, 8).date()
    next_day = first + timedelta(days=1)
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse, _ = store.issue_staff("合成护士", "nurse")
    _, desk_key = store.issue_staff("合成终端", "terminal")
    doctor = store.login(doctor_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成随访窗口", "instruction": "按合成计划复诊。",
        "contact": "010-55550123", "provenance": "合成签署", "appointment": (first + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse)["id"]
    scheduler.sign(doctor, visit, {**fields, "ends": first.isoformat()})

    with voice_browser_server(store.path, None) as origin, browser.new_context(viewport={"width": 390, "height": 844}) as context:
        page = context.new_page()
        staff(page, origin, desk_key)
        page.get_by_text("按时间看签到与回拨", exact=True).click()
        start = page.get_by_label("开始时间", exact=True)
        end = page.get_by_label("结束时间", exact=True)
        start.fill(first.isoformat() + "T08:00")
        end.fill(first.isoformat() + "T18:00")
        submit = page.get_by_role("button", name="查看交班事项", exact=True)
        submit.click()
        handoff = page.get_by_role("button", name="打开原随访交接", exact=True)
        expect(handoff).to_be_visible()
        start.fill(next_day.isoformat() + "T08:00")
        end.fill(next_day.isoformat() + "T18:00")
        expect(handoff).to_be_hidden()
        expect(page.get_by_text("交班时段已修改，请重新查询。", exact=True)).to_be_visible()
        submit.click()
        expect(page.get_by_text("这个时段没有需要核对的预约、签到截止或待约回拨。")).to_be_visible()


def test_terminal_drafts_survive_sorting_pagination_and_search_without_crossing_cases(tmp_path, browser):
    store = PilotStore(tmp_path / "terminal-navigation.sqlite")
    _, access = store.issue_staff("合成终端", "terminal")
    doctor, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse, _ = store.issue_staff("合成护士", "nurse")
    day = (local_day() + timedelta(days=7)).isoformat()
    signed = store.login(doctor_key)
    visits = []
    for index in range(21):
        created = store.publish(signed, {
            "kind": "check-appointment", "label": f"合成队列患者{index}", "instruction": "合成安排。",
            "contact": "010-55550123", "appointment": day, "provenance": "合成签署",
        }, uuid4().hex, nurse=nurse)["id"]
        assert created
        visits.append(created)
    with (
        stub_api(lambda *_: (200, hospital_bundle(day))) as upstream,
        voice_browser_server(store.path, None, hospital=HospitalReader(upstream)) as origin,
        browser.new_context(viewport={"width": 390, "height": 844}) as context,
    ):
        page = context.new_page()
        staff(page, origin, access)
        page.get_by_role("link", name="医护账号").click()
        name = page.get_by_label("医护姓名")
        name.fill("合成账号草稿")
        page.get_by_label("岗位").select_option("nurse")
        target = page.get_by_label("授权给", exact=True)
        target.select_option(doctor)
        subject = page.get_by_label("院内患者标识", exact=True)
        subject.fill("SYNTH-DRAFT")
        page.get_by_label("患者显示名", exact=True).fill("合成授权草稿")
        page.get_by_text("撤回患者授权", exact=True).click()
        revoke = page.get_by_label("撤回的院内患者标识")
        revoke.fill("SYNTH-REVOKE")
        page.get_by_label("撤回哪位医护的权限").select_option(nurse)
        page.get_by_role("link", name="交班原件", exact=True).click()
        handoff = page.get_by_label("向助手提问")
        handoff.fill("合成未发出的交班问题")
        page.get_by_role("link", name="签发登记").click()
        number = page.locator("#plan-register-number")
        number.fill(visits[0][:12].upper())
        page.get_by_label("签发版次（选填）").fill("2")
        page.get_by_label("签发来源").select_option("manual")
        register_requests = []
        page.on("request", lambda request: register_requests.append(request.url)
                if any(path in request.url for path in ("/plan-register?", "/handoff-register?", "/handoff-question")) else None)

        def check_drafts():
            expect(name).to_be_visible()
            expect(name).to_have_value("合成账号草稿")
            expect(target).to_have_value(doctor)
            expect(subject).to_have_value("SYNTH-DRAFT")
            expect(revoke).to_be_visible()
            expect(revoke).to_have_value("SYNTH-REVOKE")
            expect(page.get_by_label("撤回哪位医护的权限")).to_have_value(nurse)
            expect(handoff).to_have_value("合成未发出的交班问题")
            expect(number).to_have_value(visits[0][:12].upper())
            expect(page.get_by_label("签发版次（选填）")).to_have_value("2")
            expect(page.get_by_label("签发来源")).to_have_value("manual")

        page.get_by_role("button", name="下一页", exact=True).click()
        check_drafts()
        page.get_by_role("button", name="常规待办 · 21 例").click()
        check_drafts()
        search = page.get_by_role("search", name="查找随访").get_by_label("随访编号")
        for visit in visits[1:3]:
            search.fill(visit[:12].upper())
            page.get_by_role("button", name="查找", exact=True).click()
            expect(page.get_by_role("heading", name="查找结果 · 1 例")).to_be_focused()
            expect(handoff).to_have_value("")
            expect(number).to_have_value("")
            expect(page.locator("#handoff-ledger-visit")).to_have_value(visit.upper())
            page.get_by_role("link", name="交班原件", exact=True).click()
            handoff.fill("合成搜索中的另一条交班问题")
            page.get_by_role("link", name="签发登记").click()
            number.fill(visit[:12].upper())
        page.get_by_role("button", name="清除查找", exact=True).click()
        expect(search).to_be_focused()
        check_drafts()
        refresh(page)
        check_drafts()
        assert register_requests == []


def test_clinical_signing_register_retains_unsent_fields_in_both_staff_roles(tmp_path, browser):
    store = PilotStore(tmp_path / "clinical-navigation.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse, nurse_key = store.issue_staff("合成护士", "nurse")
    successor, _ = store.issue_staff("合成接手护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    day = (local_day() + timedelta(days=7)).isoformat()
    visit = store.publish(store.login(doctor_key), {
        "kind": "check-appointment", "label": "合成随访", "instruction": "合成安排。",
        "contact": "010-55550123", "appointment": day, "provenance": "合成签署",
    }, uuid4().hex, nurse=nurse)["id"]
    assert visit
    with voice_browser_server(store.path, None) as origin:
        for key in (doctor_key, nurse_key):
            with browser.new_context() as context:
                page = context.new_page()
                staff(page, origin, key)
                page.get_by_text("计划签发登记", exact=True).click()
                number = page.locator("#plan-register-number")
                number.fill(visit[:12].upper())
                version = page.get_by_label("签发版次（选填）")
                version.fill("5")
                page.get_by_label("签发来源").select_option("hospital")
                with page.expect_response("**/api/visits") as updated:
                    page.get_by_role("button", name="立即更新", exact=True).click()
                assert updated.value.ok
                expect(number).to_be_visible()
                expect(number).to_have_value(visit[:12].upper())
                expect(version).to_have_value("5")
                expect(page.get_by_label("签发来源")).to_have_value("hospital")
                if key == nurse_key:
                    summary = page.get_by_text("计划签发登记", exact=True)
                    summary.click()
                    expect(number).to_be_hidden()
                    summary.click()
                    expect(number).to_have_value(visit[:12].upper())
                    terminal = store.login(terminal_key)
                    row, = store.terminal_status(terminal)["visits"]
                    store.terminal_reassign(terminal, visit, "nurse", successor, row["nurse_basis"], uuid4().hex)
                    expect(page.get_by_text("随访归属或院内名册有更新，请重新查询。")).to_be_visible(timeout=11_000)
                    expect(number).to_have_value("")
                    expect(version).to_have_value("")
                    expect(page.get_by_role("heading", name="随访 " + visit[:12].upper() + " 的签发记录")).to_have_count(0)
