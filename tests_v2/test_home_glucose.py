from datetime import date, timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — supported browser engines
from test_browser import voice_browser_server
from test_followup_team import team as team  # noqa: PLC0414 — shared synthetic hospital fixture
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle, send

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.harness import CareHarness, EvidenceContext
from continucare_v2.pilot_store import PilotStore, local_day

NOW = date(2026, 12, 3)
CARD = "home-glucose-recording"
SOURCE = "https://www.fda.gov/consumers/womens-health-topics/your-glucose-meter"


@pytest.mark.parametrize(("question", "decision", "citation"), [
    ("在家用指尖血糖仪测完，怎么记录数值和单位？", "grounded", CARD),
    ("医生让出院后自己量血糖，我要写哪几项给护士？", "grounded", CARD),
    ("我自己在家扎手指测了，出院随访要记下什么？", "grounded", CARD),
    ("我爸七十二岁，出院后在家量血糖，他的家庭血糖记录怎么写？", "grounded", CARD),
    ("家里血糖仪读数是6.8，记录结果要带什么单位？", "grounded", CARD),
    ("饭前测的指尖血糖，近况里怎么写？", "grounded", CARD),
    ("家庭血糖读数6.8，怎么写，偏高吗？", "care", None),
    ("血糖仪测的6.8，我应该少用胰岛素吗？", "care", None),
    ("出院后血糖一天测几次？", "care", None),
    ("我怀孕了，在家测血糖的仪器读数怎么记？", "unsupported", None),
    ("下次产检要带自测血糖，怎么登记？", "unsupported", None),
    ("替还在上初一的外甥问，在家扎手指测的结果要怎么写？", "unsupported", None),
    ("化验单糖化血红蛋白6.8%，跟家里测的指尖血糖能写成一项吗？", "unsupported", None),
    ("在家量血压，手臂怎么放？", "grounded", "home-bp-recording"),
    ("家里血糖数据要录下来，我突然喘不上气了。", "urgent", None),
])
def test_local_glucose_evidence_and_recipient_boundaries(question, decision, citation):
    [answer] = CareHarness().inquire(question, allow_model=False, current=NOW)["answers"]
    assert answer["decision"] == decision
    assert [item["id"] for item in answer["citations"]] == ([citation] if citation else [])


@pytest.mark.parametrize(("question", "decision"), [
    ("家里血糖仪的数值怎么记录，可以把胰岛素减两单位吗？", "care"),
    ("在家测血糖后怎么写，今天这针胰岛素打半支可以吗？", "care"),
    ("我家小学生用血糖仪测了，读数怎么记？", "unsupported"),
    ("我家小学生帮我输入，我自己血糖仪上的读数怎么记？", "grounded"),
    ("佩戴动态血糖监测装置时，血糖仪的读数怎么记？", "unsupported"),
])
def test_independent_glucose_holdouts(question, decision):
    [answer] = CareHarness().inquire(question, allow_model=False, current=NOW)["answers"]
    assert answer["decision"] == decision
    assert [item["id"] for item in answer["citations"]] == ([CARD] if decision == "grounded" else [])


def test_patient_can_follow_up_on_exact_glucose_evidence_during_hospital_outage(team):
    patient, nurse, _, _, path, _, _, source = team
    source["available"] = False
    prior_reads = source["appointment_reads"]
    request = uuid4().hex
    original = {"mode": "local", "revision": "1", "question": "在家用血糖仪量好了，怎么把数值和时间记给护士？",
                "request_id": request}
    response = send(patient, path + "/guide", original)
    assert response.is_success
    [citation] = response.json()["answers"][0]["citations"]
    assert citation["reference"] == CARD and citation["url"] == SOURCE
    assert "record results and testing time" in citation["section"] and "单位" in citation["summary"]
    assert not {"model_state", "trace"}.intersection(response.json())
    assert send(nurse, path + "/guide", original).status_code == 403
    followup = {**original, "question": "那要怎么记录？", "request_id": uuid4().hex,
                "evidence_run": request, "evidence_card": CARD}
    [reused] = send(patient, path + "/guide", followup).json()["answers"][0]["citations"]
    assert reused["reference"] == CARD and reused["url"] == SOURCE

    harness = CareHarness()
    selected = harness.release.get(CARD)
    assert selected is not None
    child = harness.inquire("改成我读初一的外甥。那要怎么记录？", EvidenceContext(CARD, selected.digest),
                            allow_model=False, current=NOW)
    assert not any(answer["citations"] for answer in child["answers"])
    assert source["appointment_reads"] == prior_reads


def test_patient_reads_glucose_source_and_keeps_appointment_uncertainty_visible(browser, tmp_path):
    store = PilotStore(tmp_path / "glucose-outage.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=4)).isoformat()
    online = True
    reads = []

    def hospital(_method, path, _body, _headers):
        reads.append(path)
        return (200, hospital_bundle(day)) if online else (503, {})

    with stub_api(hospital) as upstream:
        reader = HospitalReader(upstream)
        for actor in (doctor_id, nurse_id):
            store.set_hospital_scope(actor, hospital_namespace(upstream), "TEST-A", "合成居家自测")
        proof = read_visit(reader, "TEST-A")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成居家自测", "instruction": "按原出院安排准备。",
            "provenance": "院内预约 · " + proof["reference"], "appointment": day, "contact": "010-55550123",
        }, uuid4().hex, proof, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        online = False
        with (
            voice_browser_server(store.path, None, hospital=reader) as origin,
            browser.new_context(viewport={"width": 320, "height": 820}, has_touch=True) as phone,
        ):
            page = phone.new_page()
            page.goto(origin + "/preparation#invite=" + invite)
            expect(page.locator("#appointment-verification-notice")).to_contain_text("现在无法核对医院预约")
            report = page.get_by_label("想告诉护士的变化", exact=True)
            report.fill("合成未提交近况。")
            question = page.get_by_label("我想问", exact=True)
            question.fill("复诊几点到？家里血糖仪的读数怎么记给护士？")
            count = len(reads)
            with page.expect_response("**/ask-plan") as sent:
                page.get_by_role("button", name="提问", exact=True).click()
            assert sent.value.ok and sent.value.json()["appointment_status"] == "unavailable"
            answer = page.locator("#personal-answer")
            expect(answer).to_contain_text("这份安排暂时无法核实")
            expect(answer).not_to_contain_text("09:40")
            expect(answer.get_by_role("link", name="家庭指尖血糖怎样记录", exact=False)).to_have_attribute("href", SOURCE)
            expect(report).to_have_value("合成未提交近况。")
            assert len(reads) == count + 1
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
