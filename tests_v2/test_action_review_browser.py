"""The same material can have several separately signed instructions."""

import pytest
import test_earlier_ui
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import capture, voice_browser_server
from test_earlier_learning import _lookup
from test_patient_resolution_ui import MOBILE
from test_tool_learning import _feedback
from test_tool_learning import clinic as clinic  # noqa: PLC0414

from continucare_v2.tool_learning import ACTION_RULE

REPLIES = ("本次复诊请带上转诊单。", "请核对预约时间。", "复诊前请上传转诊单。")
QUESTION = "这次复诊我要带转诊单吗？"
signed_clinic = test_earlier_ui.clinic


@pytest.mark.parametrize("signed_clinic", [REPLIES], indirect=True)
def test_patient_checks_an_earlier_action_and_confirms_the_signed_reply(browser, signed_clinic):
    origin, invite, _, _ = signed_clinic
    with browser.new_context(**MOBILE) as phone:
        page = phone.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        _, review, result = test_earlier_ui.ask_review(page, origin, invite, QUESTION)
        expect(page).to_have_url(origin + "/preparation")
        expect(page).to_have_title("ContinuCare · 院外随访")
        page.on("console", lambda item: errors.append(item.text) if item.type == "error" else None)
        offer, = (row for row in result["offers"] if row["tool"] == "earlier")
        assert offer["failed"] == "action_gap"
        expect(review).to_contain_text(REPLIES[-1])
        expect(review).not_to_contain_text(REPLIES[0])
        with page.expect_response("**/ask-plan") as retried:
            review.get_by_role("button", name=test_earlier_ui.EARLIER).tap()
        assert retried.value.request.post_data_json["preparation_retry"] == offer["retry"]
        earlier = review.locator("section").filter(has_text="本次较早的医护回复")
        expect(earlier.get_by_role("heading")).to_be_focused()
        expect(earlier).to_contain_text(REPLIES[0])
        expect(earlier).to_contain_text("合成签发医生")
        expect(review).to_contain_text("最近两条医护回复")
        review.get_by_role("button", name="解决了", exact=True).tap()
        expect(review).to_contain_text("已收到你的反馈")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
        capture(page, "action-gap-confirmed", full_page=False)


@pytest.mark.parametrize(("width", "third", "coverage", "stop"), [
    (1024, ("referral", "carry"), "材料 2 类，操作 1 类", "source"),
    (320, ("identity", "submit"), "材料 1 类，操作 2 类", "patient"),
])
def test_terminal_checks_coverage_and_keeps_older_rule_separate(browser, clinic, width, third, coverage, stop):
    store, learning, _, patient = clinic

    def vote(example, helpful=True):
        case = patient()
        with store.tx(write=True) as db:
            learning.observe(db, *case, *ACTION_RULE, True, namespace="", selected=True, action_example=example)
            ticket = learning.feedback_basis(db, *case, namespace="", rule=ACTION_RULE)
        _feedback(learning, case, ticket, helpful, context="")

    for example in (("identity", "carry"), ("identity", "carry"), third):
        vote(example)
    old = patient()
    _feedback(learning, old, _lookup(learning, old), True)
    _, access = store.issue_staff("合成审核人", "terminal")
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": width, "height": 830},
    ) as desk:
        page = desk.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + "/preparation")
        expect(page).to_have_title("ContinuCare · 院外随访")
        expect(page).to_have_url(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(access)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        panel = page.locator("#terminal-tool-learning")
        summary = panel.locator("summary")
        expect(summary).to_be_visible()
        page.on("console", lambda item: errors.append(item.text) if item.type == "error" else None)
        summary.click()
        rows = panel.get_by_role("listitem").filter(has_text=test_earlier_ui.EARLIER)
        previous = rows.filter(has_text="最近两条回复未回答准备问题")
        row = rows.filter(has_text="未说明所问操作")
        expect(previous).to_contain_text("未找到对应材料或患者反馈")
        expect(previous).not_to_contain_text("连续成功覆盖")
        expect(row).to_contain_text("等待新病例验证 · 本轮成功 3")
        expect(row).to_contain_text("最近连续成功 3 次")
        expect(row).to_contain_text(coverage)
        expect(row).to_contain_text("两项都须达到 2 类才可启用")
        expect(row).to_contain_text("补查后仍未说明所问操作或患者反馈“还没解决”时才会自动暂停")
        expect(row).not_to_contain_text("未找到对应材料")
        expect(row.get_by_role("button")).to_have_count(0)

        vote(("referral", "submit"))
        summary.click()
        expect(row).to_have_count(0)
        summary.click()
        expect(row).to_contain_text("已验证 · 本轮成功 4，失败 0")
        expect(row).to_contain_text("材料 2 类，操作 2 类")
        row.get_by_role("button", name="审核并启用").click()
        expect(row).to_contain_text("已启用 · 本轮成功 4，失败 0")
        expect(row.get_by_role("button", name="暂停策略")).to_be_visible()
        row.evaluate("node => node.scrollIntoView({block:'center'})")
        expect(row).to_be_in_viewport(ratio=1)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if stop == "patient":
            vote(("referral", "submit"), helpful=False)
        else:
            case = patient()
            with store.tx(write=True) as db:
                learning.observe(db, *case, *ACTION_RULE, False, namespace="", cause="source")
        summary.click()
        expect(row).to_have_count(0)
        summary.click()
        expect(row).to_contain_text("已暂停 · 本轮成功 0，失败 0")
        expect(row).to_contain_text("上次由系统自动暂停")
        expect(row).to_contain_text("材料 0 类，操作 0 类")
        expect(row).to_contain_text("患者累计反馈 · 已解决 4，未解决 " + ("1" if stop == "patient" else "0"))
        expect(row.get_by_role("button")).to_have_count(0)
        expect(previous).to_contain_text("患者累计反馈 · 已解决 1，未解决 0")
        row.evaluate("node => node.scrollIntoView({block:'center'})")
        expect(row).to_be_in_viewport(ratio=1)
        assert not errors
        capture(page, f"action-gap-paused-{width}", full_page=False)
