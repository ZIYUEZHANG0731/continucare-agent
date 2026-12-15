"""A patient's nonempty report can still leave their preparation question unanswered."""

from uuid import uuid4

from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import capture, voice_browser_server
from test_patient_question_history import answer, ask, publish
from test_patient_resolution_ui import MOBILE, PROMPT

from continucare_v2.pilot_store import PilotStore

QUESTION = "帮我对照一下我报过的近况，复诊材料还缺哪些？"
REPORT = "今天在小区花园看了会儿书。"
REPLIES = ("复诊请带上门诊病历。", "复诊请带上检查报告。", "复诊请带上预约单。")


def test_patients_supplement_unresolved_reports_before_terminal_counts_success(browser, tmp_path):
    store = PilotStore(tmp_path / "semantic-recovery.sqlite")
    _, terminal = store.issue_staff("合成审核人", "terminal")
    with voice_browser_server(store.path, None) as origin:
        for signed in REPLIES:
            visit, invite, doctor, nurse, *_ = publish(store)
            assert visit and invite
            patient = store.login(invite, role="patient")
            store.record_checkin(patient, visit, 1, "same", REPORT, uuid4().hex)
            ask(store, patient, visit, "复诊时要带哪些资料？")
            answer(store, doctor, nurse, visit, signed)
            with browser.new_context(**MOBILE) as phone:
                page = phone.new_page()
                page.goto(origin + "/preparation#invite=" + invite)
                page.locator("#guide-question").fill(QUESTION)
                with page.expect_response("**/ask-plan") as first:
                    page.locator("#guide-ask-local").tap()
                offer, = first.value.json()["preparation"]["offers"]
                assert (offer["failed"], offer["tool"]) == ("reports_unresolved", "replies")
                result = page.locator("#personal-answer .preparation-review")
                expect(result).to_contain_text(REPORT)
                expect(result).to_contain_text("没有回答材料准备问题")
                expect(result).not_to_contain_text(signed)
                expect(result).not_to_contain_text(PROMPT)

                result.get_by_role("button", name="补查医护回复").tap()
                expect(result).to_contain_text("已按你的选择补查")
                expect(result).to_contain_text(REPORT)
                expect(result).to_contain_text(signed)
                expect(result).to_contain_text("合成签发医生")
                expect(result).to_contain_text(PROMPT)
                yes = result.get_by_role("button", name="解决了", exact=True)
                if signed == REPLIES[0]:
                    result.get_by_text(REPORT, exact=True).evaluate("node => node.scrollIntoView({block:'center'})")
                    capture(page, "semantic-recovery-patient", full_page=False)
                with page.expect_response("**/timeline/feedback") as vote:
                    yes.tap()
                assert vote.value.json() == {"helpful": True}
                expect(result).to_contain_text("已收到你的反馈")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        with browser.new_context(viewport={"width": 720, "height": 685}) as staff:
            desk = staff.new_page()
            desk.goto(origin + "/preparation")
            desk.get_by_label("访问码", exact=True).fill(terminal)
            desk.get_by_role("button", name="进入工作区", exact=True).click()
            panel = desk.locator("#terminal-tool-learning")
            panel.locator("summary").click()
            row = panel.locator("li").filter(has_text="核对医护回复")
            expect(row).to_have_count(1)
            expect(row).to_contain_text("近况未回答准备问题")
            expect(row).to_contain_text("本轮成功 3，失败 0")
            expect(row).to_contain_text("患者累计反馈 · 已解决 3，未解决 0")
            expect(row).to_contain_text("本轮待反馈 0")
            expect(row.get_by_role("button", name="审核并启用")).to_be_visible()
            for private in (QUESTION, REPORT, *REPLIES):
                expect(panel).not_to_contain_text(private)
            panel.evaluate("node => node.scrollIntoView({block:'start'})")
            capture(desk, "semantic-recovery-terminal", full_page=False)
