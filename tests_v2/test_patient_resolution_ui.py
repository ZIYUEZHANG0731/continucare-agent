"""Phone users see the source and can rate a supplement once, from either entry point."""

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import capture, voice_browser_server
from test_patient_plan_history import plan
from test_patient_question_history import answer, ask, publish

from continucare_v2.pilot_store import PilotStore

QUESTION = "帮我看看复诊清单，资料还缺什么？"
SIGNED = "这次复诊请带上出院小结和医保卡。"
PROMPT = "补查的回复解决问题了吗？"
MOBILE = {"viewport": {"width": 360, "height": 760}, "has_touch": True}


def seed(store, message):
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    store.replace(doctor, visit, 1, False, plan(6))
    patient = store.login(invite, role="patient")
    ask(store, patient, visit, "复诊要备哪些文件？")
    answer(store, doctor, nurse, visit, message)
    return invite


def supplement(page, origin, invite, *, timeline):
    page.goto(origin + "/preparation#invite=" + invite)
    if timeline:
        page.get_by_role("button", name="一键整理复诊要点").tap()
        result = page.locator("#patient-timeline .timeline-brief")
    else:
        page.locator("#guide-question").fill(QUESTION)
        page.locator("#guide-ask-local").tap()
        result = page.locator("#personal-answer .preparation-review")
    expect(result).not_to_contain_text(PROMPT)
    result.get_by_role("button", name="补查医护回复").tap()
    expect(result).to_contain_text("已按你的选择补查")
    return result


def test_mobile_feedback_preserves_originals_and_terminal_only_shows_totals(browser, tmp_path):
    store = PilotStore(tmp_path / "phone.sqlite")
    _, terminal = store.issue_staff("合成审核人", "terminal")
    invites = [seed(store, SIGNED) for _ in range(2)]
    with voice_browser_server(store.path, None) as origin:
        for timeline, invite in zip((False, True), invites, strict=True):
            with browser.new_context(**MOBILE) as ctx:
                page = ctx.new_page()
                votes = []
                page.on("request", lambda req, votes=votes: votes.append(req.post_data_json)
                        if req.url.endswith("/timeline/feedback") else None)
                result = supplement(page, origin, invite, timeline=timeline)
                expect(result).to_contain_text("有具体指引")
                expect(result).to_contain_text("不能据此判断材料是否齐全")
                expect(result).to_contain_text(SIGNED)
                expect(result).to_contain_text(PROMPT)
                if not timeline:
                    page.locator("#guide-question").fill("我改了输入框，这不是原问题")
                choice = "还没解决" if timeline else "解决了"
                action = result.get_by_role("button", name=choice, exact=True)
                action.evaluate("node => node.scrollIntoView({block:'center'})")
                capture(page, "resolution-timeline" if timeline else "resolution-question", full_page=False)
                action.tap()
                expect(result).to_contain_text("已收到你的反馈")
                expect(result).to_contain_text(SIGNED)
                expect(result.get_by_role("button", name="还没解决")).to_have_count(0)
                expect(result.get_by_role("button", name="解决了", exact=True)).to_have_count(0)
                vote, = votes
                assert len(vote["basis"]) == 64
                assert vote == {"revision": "2", "basis": vote["basis"], "result": "no" if timeline else "yes",
                                **({} if timeline else {"question": QUESTION})}
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        with browser.new_context(viewport={"width": 720, "height": 685}) as ctx:
            page = ctx.new_page()
            page.goto(origin + "/preparation")
            page.get_by_label("访问码", exact=True).fill(terminal)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            panel = page.locator("#terminal-tool-learning")
            panel.locator("summary").click()
            row = panel.locator("li").filter(has_text="核对医护回复")
            expect(row).to_contain_text("患者累计反馈 · 已解决 1，未解决 1")
            expect(row).to_contain_text("本轮成功 1，失败 1")
            expect(panel).not_to_contain_text(SIGNED)
            expect(panel).not_to_contain_text(QUESTION)
            panel.evaluate("node => node.scrollIntoView({block:'start'})")
            capture(page, "resolution-terminal", full_page=False)


@pytest.mark.parametrize(("message", "note"), [
    ("留言已收到，明早给您回电。", "没有回答材料准备问题"),
    ("检查报告要不要带，仍待确认。", "还需向医护确认"),
])
def test_unresolved_supplements_keep_the_original_without_feedback(browser, tmp_path, message, note):
    store = PilotStore(tmp_path / "pending.sqlite")
    invite = seed(store, message)
    with voice_browser_server(store.path, None) as origin, browser.new_context(**MOBILE) as ctx:
        page = ctx.new_page()
        result = supplement(page, origin, invite, timeline=False)
        expect(result).to_contain_text(message)
        expect(result).to_contain_text(note)
        expect(result).not_to_contain_text(PROMPT)
        expect(result.get_by_role("button", name="还没解决")).to_have_count(0)


def delay_receipt(page, *, lose=False):
    # Only the delivery to the page is interrupted. The server handles the real POST.
    page.evaluate("""lose => {
      const send = window.fetch;
      const delay = new Promise(resolve => { window.releaseFeedback = resolve; });
      window.fetch = async (url, options) => {
        const response = await send(url, options);
        if (url.endsWith("/timeline/feedback") && response.ok) {
          window.fetch = send;
          if (lose) throw new TypeError("synthetic lost receipt");
          await delay;
        }
        return response;
      };
    }""", lose)


def test_lost_feedback_receipt_then_stale_retry_cannot_change_the_vote(browser, tmp_path):
    store = PilotStore(tmp_path / "retry.sqlite")
    invite = seed(store, SIGNED)
    with voice_browser_server(store.path, None) as origin, browser.new_context(**MOBILE) as ctx:
        page = ctx.new_page()
        result = supplement(page, origin, invite, timeline=True)

        delay_receipt(page, lose=True)
        result.get_by_role("button", name="解决了", exact=True).tap()
        expect(result).to_contain_text("未能确认反馈是否送达")
        with page.expect_response("**/timeline/feedback") as retried:
            result.get_by_role("button", name="解决了", exact=True).tap()
        assert retried.value.status == 409
        expect(result).to_contain_text("已反馈或已更新")
        expect(result.get_by_role("button", name="还没解决")).to_have_count(0)
        expect(result).to_contain_text(SIGNED)
        capture(page, "resolution-stale", full_page=False)


def test_pending_feedback_disables_both_choices_and_does_not_overwrite_next_lookup(browser, tmp_path):
    store = PilotStore(tmp_path / "delayed.sqlite")
    invite = seed(store, SIGNED)
    with voice_browser_server(store.path, None) as origin, browser.new_context(**MOBILE) as ctx:
        page = ctx.new_page()
        result = supplement(page, origin, invite, timeline=True)
        delay_receipt(page)
        sent = []
        page.on("request", lambda req: sent.append(req.url) if req.url.endswith("/timeline/feedback") else None)
        yes = result.get_by_role("button", name="解决了", exact=True)
        with page.expect_response("**/timeline/feedback") as submitted:
            yes.tap()
        assert submitted.value.status == 200
        expect(yes).to_be_disabled()
        no = result.get_by_role("button", name="还没解决", exact=True)
        expect(no).to_be_disabled()
        no.evaluate("button => button.click()")
        page.get_by_role("button", name="核对近况和回复", exact=True).tap()
        expect(result).to_contain_text("最近的近况")
        expect(result).not_to_contain_text(PROMPT)
        page.evaluate("() => window.releaseFeedback()")
        assert len(sent) == 1
        expect(result).to_contain_text(SIGNED)
        expect(result).not_to_contain_text("已收到你的反馈")
