from base64 import b64decode
from contextlib import ExitStack
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, hospital_bundle, send

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.knowledge import URGENT_NOTICE, URGENT_URL
from continucare_v2.pilot import create_pilot_app
from continucare_v2.previsit import next_prompt


def radiology(day, *, version="1", patient="TEST-A"):
    return {"resourceType": "Bundle", "type": "searchset", "total": 1, "entry": [{"resource": {
        "resourceType": "DiagnosticReport", "id": "Test-Ortho-Report", "status": "final",
        "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v2-0074", "code": "RAD"}]}],
        "subject": {"reference": "Patient/" + patient}, "encounter": {"reference": "Encounter/test-prior-imaging"},
        "effectiveDateTime": day + "T08:00:00+08:00", "meta": {"versionId": version},
        "code": {"text": "合成骨科影像报告"}, "conclusion": "合成院内原文，供测试核对。",
    }}]}


def command(client, route, verb, state, *, assignment=None, data=None, key=None):
    fields = {"revision": str(state["revision"]), "version": str(state["version"]), "round": state["round"],
              "request_id": key or uuid4().hex, **(data or {})}
    if assignment:
        fields["assignment"] = assignment
    return send(client, route + "/" + verb, fields)


@pytest.fixture
def planned_previsit(cadence):
    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse, nurse_key = store.issue_staff("合成护士", "nurse")
    plan = {"kind": "check-appointment", "label": "合成复诊", "appointment": move(0, 8).date().isoformat(),
            "instruction": "合成安排", "contact": "合成科室", "provenance": "纸面"}
    visit = store.publish(store.login(doctor_key), plan, uuid4().hex, nurse=nurse)["id"]
    path = "/api/visits/" + visit
    route = path + "/previsit"
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as doctor:
        send(doctor, "/api/login", {"code": doctor_key}).raise_for_status()
        invite = store.release_invitation(store.login(nurse_key), visit, 1, uuid4().hex)
        yield store, doctor, route, invite


def start_previsit(doctor, route):
    assignment = doctor.get(route.removesuffix("/previsit")).json()["reply_draft_scope"]
    command(doctor, route, "start", doctor.get(route).json(), assignment=assignment,
            data={"confirmed": "1"}).raise_for_status()


@pytest.fixture
def started_previsit(planned_previsit):
    _, doctor, route, _ = planned_previsit
    start_previsit(doctor, route)
    return planned_previsit


@pytest.mark.parametrize("field", ["reason", "changes", "daily", "questions"])
def test_previsit_notice_on_patient_write_replay_and_read(started_previsit, field):
    store, doctor, route, invite = started_previsit
    values = {"reason": "核对复诊", "changes": "如常", "daily": "走路如常", field: "我现在喘不上气，怎么办？"}
    with TestClient(doctor.app, base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        state = patient.get(route).json()
        for operation in ("save", "submit"):
            before, key = state, uuid4().hex
            first = command(patient, route, operation, before, data=values, key=key)
            first.raise_for_status()
            assert command(patient, route, operation, before, data=values, key=key).json() == first.json()
            state = patient.get(route).json()
            assert state["version"] == before["version"] + 1 == first.json()["version"]
            assert state["agent"]["next_action"] == "urgent_help"
            assert state["agent"]["notice"] == first.json().get("notice") == {"text": URGENT_NOTICE, "url": URGENT_URL}
            review = doctor.get(route).json()
            assert review["agent"]["notice"] is None
            assert review["intake"].get(field) == (values[field] if operation == "submit" else None)
        _, desk = store.issue_staff("合成终端", "terminal")
        send(doctor, "/api/login", {"code": desk}).raise_for_status()
        assert doctor.get("/api/terminal/previsit-skill").json()["profile"]["patterns"] == []


def test_previsit_notice_ignores_report_excerpt_and_accepted_history_question(started_previsit):
    _, doctor, route, invite = started_previsit
    values = {"reason": "核对复诊", "changes": "没有新变化", "daily": "如常", "paper_title": "合成原件",
              "paper_date": doctor.get(route).json()["appointment"], "paper_text": "既往记录：胸痛。",
              "questions": "我去年中风住院已经出院，现在想按出院计划做康复，康复记录表怎么填？"}
    with TestClient(doctor.app, base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        response = command(patient, route, "submit", patient.get(route).json(), data=values)
        response.raise_for_status()
        assert "notice" not in response.json()
        assert patient.get(route).json()["agent"]["next_action"] == "wait_for_clinician"


def test_patient_sees_previsit_notice_even_when_readback_fails(browser, started_previsit):
    store, _, route, invite = started_previsit
    with voice_browser_server(store.path, None) as address, browser.new_context(viewport={"width": 390, "height": 780}) as phone:
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        panel = page.locator("#orthopedic-previsit")
        panel.get_by_text("骨科预问诊", exact=True).click()
        panel.get_by_label("这次复诊最想解决什么？", exact=True).fill("想核对上次记录。")
        panel.get_by_label("最近有什么变化？", exact=True).fill("已记录。")
        panel.get_by_label("日常活动有什么变化？", exact=True).fill("见记录。")
        question = panel.get_by_label("想问医生的问题（选填）", exact=True)
        question.fill("突然呼吸困难，能等到复诊再提吗？")
        page.evaluate("""path => {
          const send = window.fetch;
          window.fetch = (url, options) => {
            if (!url.endsWith(path)) return send(url, options);
            window.fetch = send;
            return new Promise((_, reject) => {
              window.dropRead = () => reject(new TypeError('synthetic read disconnect'));
            });
          };
        }""", route)
        panel.get_by_role("button", name="提交给医生", exact=True).click()
        expect(panel).to_contain_text("正在读取本次骨科记录")
        alert = panel.get_by_role("alert")
        expect(alert).to_contain_text(URGENT_NOTICE)
        expect(alert).to_be_in_viewport()
        page.evaluate("window.dropRead()")
        expect(panel).to_contain_text("操作已保存。暂时无法读取最新记录")
        expect(alert).to_be_in_viewport()
        panel.get_by_role("button", name="重新读取本次记录").click()
        expect(panel).to_contain_text("本次资料已交给医生")
        expect(alert).to_have_count(1)
        expect(alert).to_be_in_viewport()
        expect(panel.get_by_text(URGENT_NOTICE, exact=True)).to_have_count(1)
        question.fill("需要带哪些原件？")
        title = panel.get_by_label("报告标题", exact=True)
        title.fill("合成原件")
        panel.get_by_role("button", name="更新并提交给医生").click()
        error = panel.get_by_text("如填写纸面资料，请一并填写标题、检查日期和核对过的原文。", exact=True)
        expect(error).to_be_in_viewport()
        expect(error).to_be_focused()
        title.fill("")
        panel.get_by_role("button", name="更新并提交给医生").click()
        expect(alert).to_have_count(0)


@pytest.mark.parametrize("source", ["hospital", "paper", "hospital-offline"])
def test_two_orthopedic_appointments_share_verified_memory_and_run_the_original_followup(cadence, source):
    cadence_fields, move, scheduler = cadence
    store = scheduler.store
    current = move(0, 8).date()
    day, next_day = current.isoformat(), (current + timedelta(days=4)).isoformat()
    doctor_id, doctor_code = store.issue_staff("骨科合成医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("骨科合成护士", "nurse")
    _, terminal_code = store.issue_staff("骨科合成终端", "terminal")
    patient_report_version = "1"
    report_subject = "TEST-A"
    report_online = True
    chart_day = day
    encounter_number = "ortho-current"

    def upstream(_method, path, *_args):
        if "/DiagnosticReport?" in path:
            return (200, radiology(day, version=patient_report_version, patient=report_subject)) if report_online else (503, {})
        bundle = hospital_bundle(chart_day)
        bundle["entry"][0]["resource"]["id"] = encounter_number
        return 200, bundle

    with stub_api(upstream) as address:
        reader = HospitalReader(address) if source != "paper" else None
        physician = store.login(doctor_code)
        if reader:
            for account in (doctor_id, nurse_id):
                store.set_hospital_scope(account, hospital_namespace(address), "TEST-A", "合成骨科复诊")
        authority = read_visit(reader, "TEST-A") if reader else None
        plan = {"kind": "check-appointment", "label": "合成骨科复诊", "instruction": "合成复诊安排。",
                "provenance": "纸面已核对", "appointment": day, "contact": "010-55550123"}
        visit = store.publish(physician, plan, uuid4().hex, authority, nurse=nurse_id)["id"]
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=reader)
        path = "/api/visits/" + visit
        route = path + "/previsit"
        with (TestClient(app, base_url=ORIGIN) as doctor, TestClient(app, base_url=ORIGIN) as nurse,
              TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as terminal):
            for client, code in ((doctor, doctor_code), (nurse, nurse_code), (terminal, terminal_code)):
                assert send(client, "/api/login", {"code": code}).is_success
            assignment = doctor.get(path).json()["reply_draft_scope"]
            inactive = doctor.get(route).json()
            assert inactive["can_start"] and inactive["stage"] == "inactive"
            assert command(doctor, route, "start", inactive, assignment=assignment).status_code == 409
            assert command(doctor, route, "start", inactive, assignment=assignment, data={"confirmed": "1"}).is_success
            assert terminal.get(route).status_code == 403 and nurse.get(route).status_code == 403
            invite = send(nurse, path + "/deliver", {"revision": "1", "request_id": uuid4().hex})
            assert invite.is_success, invite.text
            assert send(patient, "/api/invite", {"code": invite.json()["access_code"]}).is_success
            assert patient.get(path).json()["ortho_previsit"]
            state = patient.get(route).json()
            original_round = state["round"]
            assert state["agent"]["next_action"] == "reason" and state["previous"] is None
            fields = {"reason": "确认合成复诊进度", "changes": "合成变化已补充", "daily": "如常记录合成日常活动",
                      "questions": "带哪些原件？", "remember": "" if source == "paper" else "1"}
            if source != "hospital":
                fields.update(paper_title="纸面合成报告", paper_date=day, paper_text="纸面原件合成摘录")
            assert command(patient, route, "save", state, data={"reason": fields["reason"]}).is_success
            state = patient.get(route).json()
            assert state["agent"]["next_action"] == "changes"
            assert not doctor.get(route).json()["intake"]
            assert command(patient, route, "submit", state, data=fields).is_success
            reviewed = doctor.get(route).json()
            assert reviewed["stage"] == "submitted" and reviewed["intake"]["reason"] == fields["reason"]

            # Amend this appointment without creating a new encounter or discarding the submitted intake.
            if source == "hospital-offline":
                encounter_number = "replacement-number"
                assert reader is not None
                authority = read_visit(reader, "TEST-A")
            store.replace(physician, visit, 1, False, {**plan, "instruction": "本次合成安排补充。"}, authority)
            assert command(doctor, route, "sign", reviewed, assignment=assignment).status_code == 409
            reviewed = doctor.get(route).json()
            assignment = doctor.get(path).json()["reply_draft_scope"]
            assert reviewed["revision"] == 2 and reviewed["round"] == original_round and not reviewed["can_start"]
            decision = {"note": "合成医生核对了本人原资料。", "carry": "下一次核对是否带回指定原件。", "confirmed": "1"}
            if reader:
                report_subject = "OTHER"
                assert doctor.get(route + "/reports", params={"revision": 2}).json() == {"state": "invalid", "reports": []}
                report_subject = "TEST-A"
                report = doctor.get(route + "/reports", params={"revision": 2}).json()["reports"][0]
                assert report["encounter"] == "Encounter/test-prior-imaging"
                decision.update(source=report["reference"], report_basis=report["basis"])
                patient_report_version = "2"
                assert command(doctor, route, "sign", reviewed, assignment=assignment, data=decision).status_code == 409
                if source == "hospital-offline":
                    report_online = False
                    assert doctor.get(route + "/reports", params={"revision": 2}).json()["state"] == "offline"
                    assert command(doctor, route, "sign", reviewed, assignment=assignment, data=decision).status_code == 409
                else:
                    report = doctor.get(route + "/reports", params={"revision": 2}).json()["reports"][0]
                    decision.update(report_basis=report["basis"])
            if source != "hospital":
                decision.update(source="paper", report_basis="")
            if source == "paper":
                assert command(doctor, route, "sign", reviewed, assignment=assignment, data=decision).status_code == 409
                decision["carry"] = ""
            if source == "hospital-offline":
                assert reviewed["appointment_changed"]
                assert command(doctor, route, "sign", reviewed, assignment=assignment, data=decision).status_code == 409
                decision["same_appointment"] = "1"
            else:
                assert not reviewed["appointment_changed"]
            key = uuid4().hex
            result = command(doctor, route, "sign", reviewed, assignment=assignment, data=decision, key=key)
            assert result.is_success, result.text
            report_online = False
            assert command(doctor, route, "sign", reviewed, assignment=assignment, data=decision, key=key).json() == result.json()
            signed = patient.get(route).json()
            assert signed["stage"] == "signed" and signed["signed"]["intake_version"] == reviewed["version"]
            assert signed["signed"]["report"]["kind"] == ("hospital" if source == "hospital" else "paper")
            assert signed["followup"] is None and not doctor.get(route).json()["can_start"]

            chart_day, encounter_number = next_day, "ortho-next"
            upcoming = read_visit(reader, "TEST-A") if reader else None
            store.replace(physician, visit, 2, False, {**plan, "appointment": next_day}, upcoming)
            fields = {**cadence_fields, "revision": "3", "schedule": "0", "starts": day,
                      "ends": (current + timedelta(days=2)).isoformat()}
            assert send(doctor, path + "/cadence", fields).is_success
            assert patient.get(route).json()["followup"]["starts"] == day
            move(0, 10)
            status = patient.get(path + "/cadence").json()
            report = send(patient, path + "/cadence/report", {"revision": "3", "schedule": str(status["schedule"]["id"]),
                          "day": day, "trend": "same", "body": "合成诊后近况", "request_id": uuid4().hex})
            assert report.is_success, report.text
            assert nurse.get(path + "/checkins").json()["entries"][0]["body"] == "合成诊后近况"

            latest = doctor.get(route).json()
            assert latest["can_start"]
            assignment = doctor.get(path).json()["reply_draft_scope"]
            assert command(doctor, route, "start", latest, assignment=assignment, data={"confirmed": "1"}).is_success
            next_intake = patient.get(route).json()
            assert next_intake["round"] != original_round and next_intake["intake"] == {}
            history = next_intake["history"][0]
            assert (history["round"], history["note"], history["report"]) == (
                original_round, decision["note"], signed["signed"]["report"],
            )
            if source == "paper":
                assert next_intake["previous"] is None
            else:
                assert next_intake["previous"]["round"] == original_round
                assert next_intake["previous"]["text"] == decision["carry"]


def test_bounded_prompt_selection_never_repeats_answered_or_adds_unrecognized_questions():
    class FixturePlanner:
        def __init__(self, result):
            self.result = result

        def next_prompt(self, missing, *, has_previous):
            assert missing == ("changes", "daily") and has_previous
            return self.result

    answered = {"reason": "合成已填写"}
    assert next_prompt(answered, True, FixturePlanner("daily")) == "daily"
    assert next_prompt(answered, True, FixturePlanner("reason")) == "changes"
    assert next_prompt(answered, True, FixturePlanner("invented_diagnosis")) == "changes"
    assert next_prompt({"reason": "已有", "changes": "没有变化", "daily": "未观察"}, False) == ""


def test_resume_prompt_benchmark_checks_all_eight_completion_patterns():
    # The static workflow asks all three questions again on reopen. Each row states the expected remaining sequence.
    scenarios = [
        ((), ("reason", "changes", "daily")),
        (("reason",), ("changes", "daily")),
        (("changes",), ("reason", "daily")),
        (("daily",), ("reason", "changes")),
        (("reason", "changes"), ("daily",)),
        (("reason", "daily"), ("changes",)),
        (("changes", "daily"), ("reason",)),
        (("reason", "changes", "daily"), ()),
    ]
    observed = 0
    for answered, expected in scenarios:
        fields = dict.fromkeys(answered, "合成已填写")
        remaining = []
        for _ in range(4):
            prompt = next_prompt(fields, previous=True)
            if not prompt:
                break
            assert prompt not in fields
            remaining.append(prompt)
            fields[prompt] = "合成已填写"
        assert tuple(remaining) == expected
        observed += len(remaining)
    assert (len(scenarios) * 3, observed) == (24, 12)


@pytest.mark.parametrize("source", ["hospital", "paper"])
def test_portrait_patient_and_doctor_finish_previsit_and_keep_followup(browser, cadence, source):
    _, move, scheduler = cadence
    store = scheduler.store
    day = move(0, 8).date()
    doctor_id, doctor_key = store.issue_staff("合成骨科医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成骨科护士", "nurse")
    physician = store.login(doctor_key)
    plan = {"kind": "check-appointment", "label": "合成骨科门诊", "instruction": "合成纸面安排。",
            "provenance": "合成纸面", "contact": "010-55550123", "appointment": day.isoformat()}
    appointment_day, appointment_ref = day.isoformat(), "browser-ortho-first"

    def upstream(_method, path, *_args):
        if "/DiagnosticReport?" in path:
            return 200, radiology(day.isoformat())
        bundle = hospital_bundle(appointment_day)
        bundle["entry"][0]["resource"]["id"] = appointment_ref
        return 200, bundle

    def login(page, address, key):
        page.goto(address + "/preparation")
        page.get_by_label("访问码", exact=True).fill(key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_role("button", name="合成骨科门诊", exact=False).click()

    with ExitStack() as sessions:
        reader = None
        if source == "hospital":
            reader = HospitalReader(sessions.enter_context(stub_api(upstream)))
            for account in (doctor_id, nurse_id):
                store.set_hospital_scope(account, hospital_namespace(reader.base), "TEST-A", plan["label"])
        authority = read_visit(reader, "TEST-A") if reader else None
        visit = store.publish(physician, plan, uuid4().hex, authority, nurse=nurse_id)["id"]
        address = sessions.enter_context(voice_browser_server(store.path, None, hospital=reader))
        clinic = sessions.enter_context(browser.new_context())
        nursing = sessions.enter_context(browser.new_context())
        phone = sessions.enter_context(browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True))
        doctor = clinic.new_page()
        login(doctor, address, doctor_key)
        doctor_panel = doctor.locator("#orthopedic-previsit")
        doctor_panel.get_by_text("预问诊与接诊", exact=True).click()
        doctor_panel.get_by_role("button", name="确认发起本次预问诊", exact=True).click()
        expect(doctor_panel).to_contain_text("已发起本次骨科预问诊")

        nurse = nursing.new_page()
        login(nurse, address, nurse_key)
        nurse.get_by_role("button", name="生成患者邀请", exact=True).click()
        invite = nurse.get_by_label("患者邀请链接", exact=True).input_value()
        patient = phone.new_page()
        errors = []
        patient.on("pageerror", lambda error: errors.append(error.stack))
        patient.goto(invite)
        panel = patient.locator("#orthopedic-previsit")
        panel.get_by_text("骨科预问诊", exact=True).click()
        expect(panel).to_contain_text("请补充本次复诊的情况。")
        main = panel.get_by_label("这次复诊最想解决什么？", exact=True)
        assert not errors, errors
        expect(main).to_be_visible()
        main.fill("我想确认走路时的合成变化。")
        phone.set_offline(True)
        panel.get_by_role("button", name="保存草稿", exact=True).click()
        expect(panel).to_contain_text("本页填写仍在，可重新读取或重试")
        expect(main).to_have_value("我想确认走路时的合成变化。")
        phone.set_offline(False)
        panel.get_by_role("button", name="保存草稿", exact=True).click()
        expect(panel).to_contain_text("草稿已保存")
        patient.reload()
        panel.get_by_text("骨科预问诊", exact=True).click()
        expect(main).to_have_value("我想确认走路时的合成变化。")
        panel.get_by_label("最近有什么变化？", exact=True).fill("合成变化已填写。")
        panel.get_by_label("日常活动有什么变化？", exact=True).fill("合成日常活动有记录。")
        if reader:
            panel.get_by_text("查看院内检查报告", exact=True).click()
            panel.get_by_role("button", name="读取院内报告", exact=True).click()
            panel.get_by_text("合成骨科影像报告", exact=False).click()
            expect(panel.get_by_text("合成院内原文，供测试核对。", exact=True)).to_be_visible()
        else:
            title = panel.get_by_label("报告标题", exact=True)
            title.fill("合成纸面检查结果")
            expect(panel).to_contain_text("请对照原件补上检查日期")
            title.fill("")
            expect(panel).to_contain_text("请核对填写和纸面资料，再提交给医生。")
            title.fill("合成纸面检查结果")
            panel.get_by_label("检查日期", exact=True).fill(day.isoformat())
            expect(panel).to_contain_text("请填写已核对的报告原文摘录")
            photo = panel.locator("#ortho-photo-reader")
            photo.get_by_text("用照片核对纸面原文", exact=True).click()
            photo.get_by_label("选择资料图片", exact=True).set_input_files({
                "name": "synthetic.png", "mimeType": "image/png",
                "buffer": b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg=="),
            })
            photo.get_by_label("对照照片填写（核对识别文字）", exact=True).fill("合成抄录，已经对照纸面。")
            photo.get_by_role("button", name="加入纸面报告摘录", exact=True).click()
            expect(panel.get_by_label("已对照原件的文字", exact=True)).to_have_value("合成抄录，已经对照纸面。")
        panel.get_by_role("checkbox", name="同意保留医生确认的事项，供下一次骨科复诊查看").check()
        panel.get_by_role("button", name="提交给医生", exact=True).click()
        expect(panel).to_contain_text("本次资料已交给医生")
        expect(panel).to_contain_text("本次资料已提交，请等待接诊医生核对。")
        original = main.input_value()
        main.fill(original + "另有待核对的合成补充。")
        expect(panel).to_contain_text("请核对填写和纸面资料，再提交给医生。")
        main.fill(original)
        expect(panel).not_to_contain_text("请核对填写和纸面资料，再提交给医生。")
        main.blur()

        doctor.get_by_role("button", name="返回计划列表", exact=True).click()
        queue = doctor.get_by_role("button", name="合成骨科门诊", exact=False)
        expect(queue).to_contain_text("骨科待接诊")
        queue.click()
        expect(doctor_panel).to_contain_text("我想确认走路时的合成变化。")
        if reader:
            doctor_panel.get_by_text("查看院内检查报告", exact=True).click()
            doctor_panel.get_by_role("button", name="读取院内报告", exact=True).click()
            doctor_panel.get_by_text("合成骨科影像报告", exact=False).click()
            doctor_panel.get_by_role("button", name="采用这份报告", exact=True).click()
        else:
            expect(doctor_panel).to_contain_text("合成抄录，已经对照纸面。")
            doctor_panel.get_by_label("本次报告核对来源", exact=True).select_option("paper")
        doctor_panel.get_by_label("本次接诊记录", exact=True).fill("合成病历已核对。")
        doctor_panel.get_by_label("下次复诊可查看的确认事项（选填）", exact=True).fill("下次带原件。")
        doctor_panel.get_by_role("checkbox", name="我已完成本次接诊，核对患者提交的资料，并确认上述接诊记录和报告来源").check()
        doctor_panel.get_by_role("button", name="签署本次接诊记录", exact=True).click()
        expect(doctor_panel).to_contain_text("本次接诊已签署")
        patient.bring_to_front()
        expect(panel).to_contain_text("合成病历已核对。", timeout=12_000)

        upcoming = (day + timedelta(days=5)).isoformat()
        appointment_day, appointment_ref = upcoming, "browser-ortho-next"
        authority = read_visit(reader, "TEST-A") if reader else None
        store.replace(physician, visit, 1, False, {**plan, "appointment": upcoming}, authority)
        doctor.get_by_role("button", name="更新计划", exact=True).click()
        expect(doctor.locator(".page-heading").first).to_contain_text(upcoming)
        doctor.get_by_text("设定出院签到", exact=True).click()
        doctor.get_by_label("开始日期", exact=True).fill(day.isoformat())
        doctor.get_by_label("最后一天", exact=True).fill((day + timedelta(days=2)).isoformat())
        doctor.get_by_role("button", name="签署签到安排", exact=True).click()
        expect(doctor.get_by_text("调整签到安排", exact=True)).to_be_visible()
        move(0, 10)
        patient.reload()
        report = patient.locator("#scheduled-checkin-form")
        report.get_by_role("combobox").select_option("same")
        with patient.expect_response("**/cadence/report") as saved:
            report.get_by_role("button", name="确认签到", exact=True).click()
        assert saved.value.ok
        assert store.checkins(store.login(nurse_key), visit)["entries"][0]["trend"] == "same"

        fresh_day = move(6, 8).date()
        appointment_day, appointment_ref = (fresh_day + timedelta(days=2)).isoformat(), "browser-ortho-reregistered"
        authority = read_visit(reader, "TEST-A") if reader else None
        fresh = store.publish(physician, {**plan, "appointment": appointment_day}, uuid4().hex, authority,
                              nurse=nurse_id)["id"]

        paper_code = ""
        if not reader:
            patient.reload()
            patient_panel = patient.locator("#orthopedic-previsit")
            patient_panel.locator("summary").first.click()
            patient_panel.get_by_text("把纸面随访接到新档案", exact=True).click()
            patient_panel.get_by_role("button", name="生成接续码", exact=True).click()
            paper_code = patient_panel.get_by_label("完整接续码", exact=True).input_value()

        def open_new_case(page):
            page.get_by_role("button", name="返回计划列表", exact=True).click()
            page.get_by_role("button", name="合成骨科门诊", exact=False).filter(has_text=appointment_day).click()

        open_new_case(doctor)
        doctor_panel.locator("summary").first.click()
        link = doctor_panel.locator("#ortho-continuity")
        link.get_by_text("接续原病历", exact=True).click()
        if reader:
            link.get_by_label("原院内随访", exact=True).select_option(visit)
            link.get_by_role("checkbox", name="已核对是同一位患者，并确认这份原随访与本次接诊相关").check()
            attach = link.get_by_role("button", name="确认院内接续", exact=True)
        else:
            link.get_by_label("患者原随访接续码", exact=True).fill(paper_code)
            link.get_by_role("checkbox", name="已对照原件核对患者和原随访").check()
            attach = link.get_by_role("button", name="确认纸面接续", exact=True)
        doctor.evaluate("""() => {
          const original = window.fetch;
          window.fetch = async (...args) => {
            const response = await original(...args);
            if (String(args[0]).endsWith("/previsit/link") && response.ok && !window.lostLinkReceipt) {
              window.lostLinkReceipt = true;
              throw new TypeError("synthetic link receipt loss");
            }
            return response;
          };
        }""")
        attach.click()
        expect(link).to_contain_text("暂时无法收到回执")
        attach.click()
        expect(doctor_panel).to_contain_text("已保存接续关系")
        doctor_panel.get_by_role("button", name="确认发起本次预问诊", exact=True).click()
        expect(doctor_panel).to_contain_text("已发起本次骨科预问诊")

        open_new_case(nurse)
        nurse.get_by_role("button", name="生成患者邀请", exact=True).click()
        next_invite = nurse.get_by_label("患者邀请链接", exact=True).input_value()
        next_phone = sessions.enter_context(browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True))
        next_patient = next_phone.new_page()
        next_patient.goto(next_invite)
        next_panel = next_patient.locator("#orthopedic-previsit")
        next_panel.locator("summary").first.click()
        next_panel.get_by_text("上次复诊确认的事项", exact=True).click()
        expect(next_panel.get_by_text("下次带原件。", exact=True)).to_be_visible()
        next_reason = next_panel.get_by_label("这次复诊最想解决什么？", exact=True)
        expect(next_reason).to_have_value("")
        next_reason.fill("本次正在写的合成问题")
        store.replace(physician, fresh, 1, False, {**plan, "appointment": appointment_day,
                      "instruction": "合成安排更新。"}, authority)
        next_patient.get_by_role("button", name="更新计划", exact=True).click()
        expect(next_reason).to_have_value("本次正在写的合成问题")
        assert fresh != visit


def test_home_and_assistant_resume_the_current_draft_without_losing_local_edits(browser, started_previsit):
    store, _, _, invite = started_previsit
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 740}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        requests = []
        page.on("request", lambda request: requests.append(request) if "/previsit" in request.url else None)
        page.goto(origin + "/preparation#invite=" + invite)
        home = page.locator("#patient-home-action")
        panel = page.locator("#orthopedic-previsit")
        first = home.get_by_role("link", name="开始填写诊前资料")
        expect(first).to_be_visible(timeout=3000)
        assert not requests
        first.click()
        reason = panel.locator('[name="reason"]')
        expect(reason).to_be_focused()
        assert len(requests) == 1
        reason.fill("想整理这次复诊资料")
        panel.get_by_role("button", name="保存草稿").click()
        expect(home.get_by_role("link", name="继续填写诊前资料")).to_be_visible(timeout=3000)
        expect(home).to_contain_text("哪些变化")
        page.reload()
        page.get_by_role("button", name="今天先做什么", exact=True).click()
        answer = page.locator("#personal-answer")
        expect(answer).to_contain_text("哪些变化")
        answer.get_by_role("link", name="继续填写诊前资料").click()
        changes = panel.locator('[name="changes"]')
        expect(changes).to_be_focused()
        expect(reason).to_have_value("想整理这次复诊资料")
        changes.fill("今天暂时没有新的变化")
        panel.locator("summary").first.click()
        home.get_by_role("link", name="继续填写诊前资料").click()
        daily = panel.locator('[name="daily"]')
        expect(daily).to_be_focused()
        expect(changes).to_have_value("今天暂时没有新的变化")
        daily.fill("照常出门")
        panel.get_by_role("button", name="保存草稿").click()
        check = home.get_by_role("link", name="核对诊前资料")
        expect(check).to_be_visible(timeout=3000)
        expect(answer).to_contain_text("请核对")
        check.click()
        submit = panel.get_by_role("button", name="提交给医生", exact=True)
        expect(submit).to_be_focused()
        assert not any(req.url.endswith("/previsit/submit") for req in requests)
        submit.click()
        expect(home).to_be_hidden(timeout=3000)
        expect(answer).not_to_contain_text("核对诊前资料")
        assert sum(req.url.endswith("/previsit/submit") for req in requests) == 1
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_assistant_opens_previsit_started_since_patient_page_loaded(browser, planned_previsit):
    store, doctor, route, invite = planned_previsit
    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        page = context.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        agenda = page.get_by_role("button", name="今天先做什么", exact=True)
        expect(agenda).to_be_visible()
        expect(page.get_by_text("骨科预问诊", exact=True)).to_have_count(0)
        page.route("**/cadence", lambda poll: poll.abort())
        start_previsit(doctor, route)

        agenda.click()
        answer = page.locator("#personal-answer")
        answer.get_by_role("link", name="开始填写诊前资料", exact=True).click()
        expect(page.get_by_label("这次复诊最想解决什么？", exact=True)).to_be_focused(timeout=3000)


def test_assistant_shows_saved_previsit_urgent_notice_with_a_calendar_question(browser, started_previsit):
    store, doctor, route, invite = started_previsit
    with TestClient(doctor.app, base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        command(patient, route, "save", patient.get(route).json(),
                data={"reason": "合成草稿：我现在喘不上气。"}).raise_for_status()

    with voice_browser_server(store.path, None) as origin, browser.new_context() as context:
        page = context.new_page()
        page.goto(origin + "/preparation#invite=" + invite)
        page.get_by_label("我想问", exact=True).fill("今天先做什么？我昨天的近况是几点提交的？")
        page.get_by_role("button", name="提问", exact=True).click()
        alert = page.get_by_role("alert").filter(has_text=URGENT_NOTICE)
        expect(alert).to_be_visible(timeout=3000)
        expect(alert.get_by_role("link", name="拨打 120", exact=True)).to_have_attribute("href", "tel:120")
