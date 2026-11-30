import json
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_team import team as team  # noqa: PLC0414 — shared synthetic hospital fixture
from test_patient_discharge import send
from test_patient_entry import team_case

from continucare_v2.harness import CareHarness
from continucare_v2.knowledge import PACK
from continucare_v2.pilot_store import PilotStore, local_day


def test_frozen_home_blood_pressure_education_and_unsafe_or_out_of_scope_controls():
    cases = json.loads(Path(PACK).with_name("home_bp_probes.json").read_text(encoding="utf-8"))
    for case in cases:
        result = CareHarness().inquire(case["question"], allow_model=False, current=date(2026, 11, 29))
        if result["notice"]:
            assert case["decision"] == "urgent"
            continue
        answer = result["answers"][0]
        assert answer["decision"] == case["decision"], case["question"]
        if case.get("card"):
            assert answer["citations"][0]["id"] == case["card"], case["question"]
        if case["decision"] != "grounded":
            assert not answer["citations"]

    checked = {
        "我的家庭血压记录157/91，偏高吗？": "care",
        "家庭血压记录157/91，这是高血压吗？": "care",
        "家庭血压记录157/91，需要马上去医院吗？": "care",
        "我孕早期在家量血压怎么记？": "unsupported",
        "我怀着孩子，家里量血压怎么记录？": "unsupported",
        "现在还没满18周岁，在家量血压怎么记？": "unsupported",
    }
    for question, decision in checked.items():
        answer = CareHarness().inquire(question, allow_model=False, current=date(2026, 11, 29))["answers"][0]
        assert answer["decision"] == decision and not answer["citations"]

def test_patient_can_keep_using_verified_blood_pressure_education_during_his_failure(team):
    patient, nurse, _, _, path, _, _, source = team
    source["available"] = False
    reads = source["appointment_reads"]
    question = "家里量血压时手臂怎么放？"
    before = send(patient, path + "/ask-plan", {"question": question, "revision": "1"})
    assert before.json() == {"answer": None}
    request_id = uuid4().hex
    payload = {"mode": "local", "revision": "1", "question": question, "request_id": request_id}
    primary = send(patient, path + "/guide", payload).json()["answers"][0]["citations"][0]
    assert primary["reference"] == "home-bp-recording" and "国家卫生健康委" in primary["publisher"]
    assert primary["section"].startswith("第 5 节")
    assert primary["url"].startswith("https://www.nhc.gov.cn/") and primary["url"].endswith(".pdf")
    assert source["appointment_reads"] == reads
    assert send(nurse, path + "/guide", payload).status_code == 403
    followup = send(patient, path + "/guide", {
        **payload, "question": "那要怎么记录？", "request_id": uuid4().hex,
        "evidence_run": request_id, "evidence_card": primary["reference"],
    }).json()["answers"][0]["citations"]
    assert followup and followup[0]["url"] == primary["url"]
    safe = send(patient, path + "/guide", {
        **payload, "question": "刚测完 154/91，正常吗？", "request_id": uuid4().hex,
    }).json()["answers"][0]
    assert safe["can_ask_staff"] and not safe["citations"]


def test_phone_records_measured_values_in_editable_draft_then_nurse_reads_exact_report(tmp_path, browser):
    store = PilotStore(tmp_path / "bp-report.sqlite")
    visit, _, invite, _, nurse_key, _ = team_case(store, local_day())
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as phone,
        browser.new_context(viewport={"width": 390, "height": 844}) as clinic,
    ):
        patient = phone.new_page()
        writes = []
        patient.on("request", lambda sent: writes.append(sent.url)
                   if sent.method == "POST" and sent.url.endswith("/checkins") else None)
        patient.goto(address + "/preparation#invite=" + invite)
        body = patient.get_by_label("想告诉护士的变化", exact=True)
        body.fill("最近在家记录了血压。")
        question = patient.get_by_label("我想问", exact=True)
        question.fill("家里测出的血压怎么记给护士看？")
        patient.get_by_role("button", name="提问", exact=True).click()
        card = patient.get_by_role("link", name="家庭自测血压怎样记录 · 国家卫生健康委")
        expect(card).to_be_visible()
        patient.get_by_role("button", name="把自测血压加到近况", exact=True).click()
        high = patient.get_by_label("高压（收缩压）", exact=True)
        low = patient.get_by_label("低压（舒张压）", exact=True)
        expect(high).to_be_focused()
        high.fill("１２６")
        low.fill("78")
        patient.get_by_role("button", name="填入当前时间").click()
        when = patient.get_by_label("测量时间（北京时间）").input_value()
        assert when and "T" in when
        assert patient.evaluate("document.documentElement.scrollWidth <= innerWidth")
        patient.evaluate("document.documentElement.style.fontSize='200%'")
        assert patient.evaluate("document.documentElement.scrollWidth <= innerWidth")
        patient.evaluate("document.documentElement.style.fontSize=''")
        capture(patient, "sourced-reading-in-the-mobile-measurement-editor", full_page=False)
        patient.get_by_role("button", name="加到近况草稿").click()
        expect(body).to_be_focused()
        inserted = f"家庭自测血压 {when.replace('T', ' ')}（北京时间）\n高压 126 mmHg，低压 78 mmHg"
        expect(body).to_have_value("最近在家记录了血压。\n\n" + inserted)
        assert not writes
        with patient.expect_response(lambda res: res.request.method == "POST" and res.url.endswith("/checkins")) as sent:
            patient.get_by_role("button", name="提交近况", exact=True).click()
        assert sent.value.ok
        assert sent.value.request.post_data_json["body"].endswith(inserted)
        assert len(writes) == 1
        expect(patient.locator("#checkin-history")).to_contain_text("高压 126 mmHg，低压 78 mmHg")

        nurse = clinic.new_page()
        nurse.goto(address + "/preparation?visit=" + visit)
        nurse.get_by_label("访问码", exact=True).fill(nurse_key)
        nurse.get_by_role("button", name="进入工作区").click()
        submitted = nurse.get_by_role("region", name="近况记录")
        expect(submitted).to_contain_text("家庭自测血压")
        expect(submitted).to_contain_text("高压 126 mmHg，低压 78 mmHg")
        capture(nurse, "nurse-sees-original-uninterpreted-typed-home-measurements", full_page=False)


def test_measurement_values_survive_a_new_signed_revision_without_being_sent(tmp_path, browser):
    store = PilotStore(tmp_path / "bp-revision.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    fields = {"kind": "check-appointment", "instruction": "原合成提示。", "provenance": "合成出院计划",
              "appointment": (local_day() + timedelta(days=4)).isoformat(), "contact": "010-55550123"}
    visit = store.publish(doctor, {**fields, "label": "合成读数换版病例"}, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    owner = store.login(invite, role="patient")
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 780}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        area = page.get_by_role("region", name="近况记录")
        area.get_by_text("记录一次自测血压", exact=True).click()
        high = area.get_by_label("高压（收缩压）", exact=True)
        low = area.get_by_label("低压（舒张压）", exact=True)
        high.fill("126")
        low.fill("78")
        high.focus()
        assert not store.checkins(owner, visit)["entries"]
        store.replace(doctor, visit, 1, False, {**fields, "instruction": "更新后的合成提示。"})
        gate = area.locator("#home-bp-panel").get_by_role("status")
        expect(gate).to_contain_text("已保留你填的读数", timeout=8500)
        expect(gate).to_be_focused()
        expect(area.get_by_role("button", name="加到近况草稿")).to_be_disabled()
        area.get_by_role("button", name="打开最新随访安排").click()
        expect(high).to_have_value("126")
        expect(low).to_have_value("78")
        expect(area.get_by_role("button", name="加到近况草稿")).to_be_enabled()
        assert not store.checkins(owner, visit)["entries"]
