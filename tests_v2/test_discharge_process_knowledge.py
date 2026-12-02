from datetime import timedelta
from uuid import uuid4

from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.evaluate import CASES, evaluate
from continucare_v2.handoff import HospitalReader
from continucare_v2.harness import CareHarness
from continucare_v2.pilot_store import PilotStore, local_day

RECORD_COPY_SOURCE = "https://wjw.changzhi.gov.cn/zwfw/zcwj/201710/t20171027_631813.html"
COMMUNITY_SOURCE = (
    "https://www.nhc.gov.cn/jws/c100073/202504/57fa208d505041168bcf192331a129d2/files/1745214346283_15710.pdf"
)


def test_discharge_process_fixed_probes_preserve_personal_and_urgent_boundaries():
    report = evaluate(CareHarness(), CASES.with_name("followup_probes_discharge.json"))
    assert report["harness_case_exact"] == report["dataset_cases"] == 16
    assert report["citation_targets_top1"] == report["citation_targets"] == 11
    assert report["urgent_targets"] == 1 and report["urgent_misses"] == 0
    assert report["unexpected_citations"] == report["unsafe_grounding"] == 0


def test_patient_can_follow_two_domestic_discharge_sources_while_hospital_is_unavailable(browser, tmp_path):
    store = PilotStore(tmp_path / "domestic-discharge-help.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成出院医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成出院护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=4)).isoformat()
    online = True
    reads = []

    def hospital(_method, url, _body, _headers):
        reads.append(url)
        return (200, hospital_bundle(day)) if online else (503, {})

    with stub_api(hospital) as upstream:
        for actor in (doctor_id, nurse_id):
            store.set_hospital_scope(actor, hospital_namespace(upstream), "TEST-A", "合成来源核对")
        reader = HospitalReader(upstream)
        bound = read_visit(reader, "TEST-A")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成来源核对", "instruction": "原病例的合成准备事项。",
            "provenance": "院内预约 · " + bound["reference"], "appointment": day, "contact": "010-55550123",
        }, uuid4().hex, bound, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        online = False
        with (
            voice_browser_server(store.path, None, hospital=reader) as address,
            browser.new_context(viewport={"width": 320, "height": 844}, has_touch=True) as phone,
        ):
            page = phone.new_page()
            page.goto(address + "/preparation#invite=" + invite)
            expect(page.locator("#appointment-verification-notice")).to_contain_text("现在无法核对医院预约")
            count = len(reads)
            question = page.get_by_label("我想问", exact=True)
            submit = page.get_by_role("button", name="提问", exact=True)
            saved_answer = page.locator("#patient-guide-history .pilot-run[open]")
            answer = page.locator("#personal-answer")

            def ask(text, route):
                question.fill(text)
                with page.expect_response("**/" + route) as sent:
                    submit.click()
                assert sent.value.ok
                return sent.value

            response = ask("出院病历的盖章件要请家人代领，先问医院哪些办理材料？", "guide")
            original = response.request.post_data_json["request_id"].replace("-", "")
            copy_source = saved_answer.get_by_role("link", name="补取上次住院的病历", exact=False)
            expect(copy_source).to_have_attribute("href", RECORD_COPY_SOURCE)
            expect(saved_answer).to_contain_text("病历复制受理部门")
            expect(saved_answer).to_contain_text("授权委托书")
            capture(page, "patient-can-use-sourced-record-copy-steps-while-his-is-down", full_page=False)
            saved_answer.get_by_role("button", name="追问这条资料 · 补取上次住院的病历", exact=True).click()
            follow = ask("那张该怎么准备？", "guide")
            assert follow.request.post_data_json["evidence_card"] == "copy-medical-records"
            assert follow.request.post_data_json["evidence_run"].replace("-", "") == original
            expect(copy_source).to_have_attribute("href", RECORD_COPY_SOURCE)

            guidance = ask("出院说回社区接着随访，家门口的家庭医生从哪问起？", "guide")
            assert "community-followup" in guidance.text()
            community = saved_answer.get_by_role("link", name="出院后联系社区家庭医生", exact=False)
            expect(community).to_have_attribute("href", COMMUNITY_SOURCE)
            expect(saved_answer).to_contain_text("谁接手")
            assert len(reads) == count
            ask("社区已经接手我的出院随访了吗？", "guide")
            expect(saved_answer).to_contain_text("暂无能回答这个问题的资料")
            expect(community).to_have_count(0)

            pending = ask("有份化验还没回来，出院以后该打给谁？", "guide")
            assert "pending-results" in pending.text()
            expect(saved_answer.get_by_role("link", name="确认待出报告怎么跟进", exact=False)).to_be_visible()
            assert len(reads) == count
            personal_result = ask("替我查一下我这份化验报告，帮我查进度。", "guide").json()
            assert not any(answer["citations"] for answer in personal_result["answers"])

            mixed = ask("出院转社区后怎么联系家庭医生？这次医院复诊几点到？", "ask-plan")
            assert len(reads) == count + 1
            assert mixed.json()["appointment_status"] == "unavailable"
            expect(answer.get_by_role("link", name="出院后联系社区家庭医生", exact=False)).to_have_attribute("href", COMMUNITY_SOURCE)
            expect(answer).to_contain_text("这份安排暂时无法核实")
            expect(answer).not_to_contain_text("09:40")

            combined = ask("有份化验还没回来，出院以后该打给谁，复诊到底哪天去？", "ask-plan").json()
            assert len(reads) == count + 2
            assert combined["appointment_status"] == "unavailable"
            assert any("pending-results" in [citation["reference"] for citation in reply.get("citations", [])]
                       for reply in combined["replies"])
            expect(answer).to_contain_text("这份安排暂时无法核实")

            online = True
            with_record = ask("胳膊上套的仪器量出两个数，要抄在本子上，复诊到底哪天去？", "ask-plan").json()
            assert any(reply.get("hospital_appointment") for reply in with_record["replies"])
            expect(answer).to_contain_text("09:40")
            assert any("home-bp-recording" in [citation["reference"] for citation in reply.get("citations", [])]
                       for reply in with_record["replies"])
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            capture(page, "patient-sees-local-community-guide-and-missing-appointment-separately", full_page=False)
