"""The patient chooses whether to read older replies or edit their question."""

from functools import partial

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import capture, voice_browser_server
from test_patient_question_history import answer, ask, publish
from test_patient_resolution_ui import MOBILE, PROMPT

from continucare_v2 import pilot
from continucare_v2.answer_resolution import ACTION_REVIEW, RELATION
from continucare_v2.pilot_store import PilotStore
from continucare_v2.preparation_semantics import INTERPRET
from continucare_v2.reply_recovery import NEXT
from continucare_v2.timeline_workspace import PROMPT as PLAN

QUESTION = "我复诊还要带护照吗？"
REPLIES = ("复诊请带上护照。", "复诊请带上医保卡。", "复诊请带上门诊病历。")
DRAFT = "我正在编辑的另一个问题"
EARLIER = "补查本次较早回复"


class Reader:
    action = "earlier"

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        assert isinstance(observations, dict)
        if prompt == PLAN:
            return {"tool": next(iter(observations["required"]), "finish")}
        if prompt == INTERPRET:
            return {"intent": "requirements"}
        if prompt in (RELATION, ACTION_REVIEW):
            return {"decision": "supported" if observations["document_match"] == "full" else "unsupported"}
        assert prompt == NEXT
        return {"action": self.action}


@pytest.fixture
def clinic(tmp_path, monkeypatch, request):
    store = PilotStore(tmp_path / "earlier.sqlite")
    _, terminal = store.issue_staff("合成审核人", "terminal")
    visit, invite, doctor, nurse, *_ = publish(store)
    assert visit and invite
    patient = store.login(invite, role="patient")
    for reply in getattr(request, "param", REPLIES):
        ask(store, patient, visit, "复诊要带哪些资料？")
        answer(store, doctor, nurse, visit, reply)
    reader = Reader()
    monkeypatch.setattr(pilot, "create_pilot_app", partial(
        pilot.create_pilot_app, timeline_planner=reader, timeline_interpreter=reader, timeline_reviewer=reader,
    ))
    with voice_browser_server(store.path, None) as origin:
        yield origin, invite, terminal, reader


def ask_review(page, origin, invite, question):
    page.goto(origin + "/preparation#invite=" + invite)
    field = page.locator("#guide-question")
    field.fill(question)
    with page.expect_response("**/ask-plan") as first:
        page.locator("#guide-ask-local").tap()
    return field, page.locator("#personal-answer .preparation-review"), first.value.json()["preparation"]


def test_earlier_reply_preserves_originals_and_terminal_only_sees_totals(browser, clinic):
    origin, invite, terminal, _ = clinic
    with browser.new_context(**MOBILE) as phone:
        page = phone.new_page()
        field, review, result = ask_review(page, origin, invite, QUESTION)
        offer, = (row for row in result["offers"] if row["tool"] == "earlier")
        assert offer["failed"] == "replies_gap"
        expect(review).to_contain_text("没有回答材料准备问题")
        expect(review).not_to_contain_text(REPLIES[0])
        expect(review).not_to_contain_text(PROMPT)
        expect(review.get_by_role("button", name="补充问题")).to_have_count(0)
        expect(review.get_by_role("button", name="补查近期近况")).to_have_count(0)
        field.fill(DRAFT)
        with page.expect_response("**/ask-plan") as retried:
            review.get_by_role("button", name=EARLIER).tap()
        assert retried.value.request.post_data_json == {
            "question": QUESTION, "revision": "1", "preparation_retry": offer["retry"],
        }
        expect(review).to_contain_text("已按你的选择补查")
        expect(review).to_contain_text("最近两条医护回复")
        for reply in REPLIES:
            expect(review.get_by_text(reply, exact=True)).to_have_count(1)
        earlier = review.locator("section").filter(has_text="本次较早的医护回复")
        expect(earlier.get_by_role("heading")).to_be_focused()
        expect(earlier).to_contain_text("有具体指引")
        expect(earlier).to_contain_text(REPLIES[0])
        expect(earlier).to_contain_text("合成签发医生")
        expect(review.get_by_role("button")).to_have_count(2)
        expect(field).to_have_value(DRAFT)
        expect(earlier).to_be_in_viewport(ratio=1)
        capture(page, "earlier-reply", full_page=False)
        with page.expect_response("**/timeline/feedback") as receipt:
            review.get_by_role("button", name="解决了", exact=True).tap()
        assert receipt.value.request.post_data_json["question"] == QUESTION
        assert receipt.value.json() == {"helpful": True}
        expect(review).to_contain_text("已收到你的反馈")
        expect(field).to_have_value(DRAFT)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    with browser.new_context(viewport={"width": 1024, "height": 760}) as staff:
        desk = staff.new_page()
        desk.goto(origin + "/preparation")
        desk.get_by_label("访问码", exact=True).fill(terminal)
        desk.get_by_role("button", name="进入工作区", exact=True).click()
        panel = desk.locator("#terminal-tool-learning")
        panel.locator("summary").click()
        row = panel.locator("li").filter(has_text=EARLIER)
        expect(row).to_contain_text("最近两条回复未回答准备问题")
        expect(row).to_contain_text("患者累计反馈 · 已解决 1，未解决 0")
        expect(row.get_by_role("button", name="审核并启用")).to_have_count(0)
        for private in (QUESTION, *REPLIES, DRAFT):
            expect(panel).not_to_contain_text(private)
        row.evaluate("node => node.scrollIntoView({block:'center'})")
        capture(desk, "earlier-terminal", full_page=False)


@pytest.mark.parametrize(("action", "question", "prompt"), [
    ("document", "复诊那份还要带吗？", "你想核对哪份材料？"),
    ("task", "我复诊的护照呢？", "你想确认什么？"),
])
def test_clarification_restores_question_unless_edited_and_never_submits(browser, clinic, action, question, prompt):
    origin, invite, _, reader = clinic
    reader.action = action
    with browser.new_context(**MOBILE) as phone:
        page = phone.new_page()
        requests = []
        page.on("request", lambda r: requests.append(r.url.rsplit("/", 1)[-1]) if r.url.endswith(
            ("/ask-plan", "/guide", "/action", "/timeline/feedback", "/question-answer-open")) else None)
        field, review, result = ask_review(page, origin, invite, question)
        assert result["clarify"] == action
        expect(review).to_contain_text(prompt)
        expect(review).not_to_contain_text(PROMPT)
        expect(review).not_to_contain_text(REPLIES[0])
        expect(review.get_by_role("button")).to_have_count(1)
        expect(page.locator("#personal-answer").get_by_role("button", name="整理给护士")).to_have_count(0)
        edit = review.get_by_role("button", name="补充问题")
        edit.evaluate("node => node.scrollIntoView({block:'center'})")
        capture(page, "earlier-clarify-" + action, full_page=False)
        edit.tap()
        expect(field).to_be_focused()
        expect(field).to_have_value(question)
        field.fill(DRAFT)
        edit.tap()
        expect(field).to_be_focused()
        expect(field).to_have_value(DRAFT)
        field.fill("")
        edit.tap()
        expect(field).to_be_focused()
        expect(field).to_have_value(question)
        assert requests == ["ask-plan"]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_finish_leaves_recent_replies_without_asking_or_offering_older_records(browser, clinic):
    origin, invite, _, reader = clinic
    reader.action = "finish"
    with browser.new_context(**MOBILE) as phone:
        page = phone.new_page()
        _, review, _ = ask_review(page, origin, invite, QUESTION)
        expect(review).to_contain_text(REPLIES[1])
        expect(review).to_contain_text(REPLIES[2])
        expect(review).not_to_contain_text(REPLIES[0])
        expect(review).not_to_contain_text(PROMPT)
        for name in (EARLIER, "补充问题"):
            expect(review.get_by_role("button", name=name)).to_have_count(0)


@pytest.mark.parametrize("clinic", [
    (*REPLIES, "本次不用带护照。"),
    (REPLIES[0], "原来要求带护照的通知已撤销。", *REPLIES[1:]),
], indirect=True, ids=["opposing", "withdrawn"])
def test_conflict_keeps_both_groups_with_one_warning_and_no_vote(browser, clinic):
    origin, invite, _, _ = clinic
    with browser.new_context(**MOBILE) as phone:
        page = phone.new_page()
        _, review, result = ask_review(page, origin, invite, QUESTION)
        expect(review.get_by_text("最近两条医护回复")).to_have_count(1)
        expect(review.get_by_text("本次较早的医护回复")).to_have_count(1)
        expect(review.get_by_text("要求不一致")).to_have_count(1)
        expect(review).to_contain_text("请先向医护确认")
        expect(review).not_to_contain_text(PROMPT)
        expect(review.get_by_role("button")).to_have_count(0)
        for step in result["steps"]:
            if step["tool"] in {"replies", "earlier"}:
                for item in step["items"]:
                    expect(review.get_by_text(item["text"], exact=True)).to_have_count(1)
        expect(review.get_by_text(REPLIES[0], exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
