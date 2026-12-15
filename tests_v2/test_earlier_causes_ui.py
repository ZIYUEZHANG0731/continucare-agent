"""The terminal distinguishes cumulative lookup diagnostics from patient votes."""

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import capture, voice_browser_server
from test_earlier_learning import _lookup
from test_learning_causes import _miss, _verify
from test_tool_learning import _feedback
from test_tool_learning import clinic as clinic  # noqa: PLC0414


@pytest.mark.parametrize(("width", "stop"), [(1024, "source"), (320, "patient")])
def test_terminal_shows_distinct_causes_without_inferring_the_last_pause(browser, clinic, width, stop):
    store, learning, terminal, patient = clinic
    _verify(learning, terminal, patient)
    _, access = store.issue_staff("合成审核人", "terminal")
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": width, "height": 830},
    ) as desk:
        page = desk.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + "/preparation")
        expect(page).to_have_url(origin + "/preparation")
        expect(page).to_have_title("ContinuCare · 院外随访")
        page.get_by_label("访问码", exact=True).fill(access)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        panel = page.locator("#terminal-tool-learning")
        summary = panel.locator("summary")
        expect(summary).to_be_visible()
        page.on("console", lambda item: errors.append(item.text) if item.type == "error" else None)
        summary.click()
        row = panel.get_by_role("listitem").filter(has_text="补查本次较早回复")
        expect(row).to_contain_text("已验证")
        causes = row.get_by_role("region", name="补查情况")
        expect(causes).to_have_count(0)

        case = patient()
        for cause in ("reading", "reading", "uncertain", "unavailable"):
            _miss(learning, case, cause)
        _miss(learning, patient(), "reading")
        row.get_by_role("button", name="审核并启用").click()
        expect(row).to_contain_text("已启用 · 本轮成功 3，失败 0")
        expect(causes).to_be_visible()
        expect(causes).to_contain_text("同一人可计入多项")
        expect(causes.locator("dt")).to_have_text([
            "未找到对应材料", "已找到材料，答复未对上或核验有分歧", "证据待核实", "核验服务暂不可用",
        ])
        expect(causes.locator("dd")).to_have_text(["0 人", "2 人", "1 人", "1 人"])
        expect(row).to_contain_text("未找到对应材料或患者反馈“还没解决”时才会自动暂停")
        expect(row.get_by_role("button", name="暂停策略")).to_be_visible()

        for _ in range(2):
            _miss(learning, patient(), "uncertain", selected=False)
        if stop == "source":
            _miss(learning, case, "source", selected=False)
        else:
            _feedback(learning, case, _lookup(learning, case, selected=False), False)
        summary.click()
        expect(row).to_have_count(0)
        summary.click()
        expect(row).to_contain_text("已暂停 · 本轮成功 0，失败 0")
        expect(row).to_contain_text("上次由系统自动暂停。")
        expect(row).to_contain_text("患者累计反馈 · 已解决 3，未解决 " + ("1" if stop == "patient" else "0"))
        expect(causes.locator("dd")).to_have_text([
            "1 人" if stop == "source" else "0 人", "2 人", "3 人", "1 人",
        ])
        expect(row.get_by_role("button")).to_have_count(0)
        expect(panel).not_to_contain_text("合成待核对原文")
        expect(panel).not_to_contain_text(case[1])
        row.evaluate("node => node.scrollIntoView({block:'center'})")
        expect(causes).to_be_in_viewport(ratio=1)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert causes.locator("dd").evaluate_all(
            "counts => counts.every(n => n.getBoundingClientRect().right === counts[0].getBoundingClientRect().right)"
        )
        assert not errors
        capture(page, f"earlier-causes-{width}", full_page=False)
