"""Readiness questions use live, authorized records and the standard message workflow."""

import json
from uuid import uuid4

from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_ortho_previsit import command, start_previsit
from test_ortho_previsit import planned_previsit as planned_previsit  # noqa: PLC0414
from test_patient_discharge import ORIGIN, send
from test_timeline_workspace import Script, report

from continucare_v2.pilot import create_pilot_app

QUESTION = "我把资料补了一部分，复诊还有什么没准备好？麻烦请护士帮我确认一下。"


def query(client, route, question=QUESTION):
    return send(client, route + "/ask-plan", {"question": question, "revision": "1"})


def test_compound_review_replans_on_correction_and_only_exports_tool_status(planned_previsit):
    store, doctor, path, invite = planned_previsit
    start_previsit(doctor, path)
    route = path.removesuffix("/previsit")
    planner = Script()
    planner.choices = ["reports", "replies", "agenda", "previous"]
    with TestClient(create_pilot_app(store.path, origin=ORIGIN, timeline_planner=planner), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        command(patient, path, "save", patient.get(path).json(), data={"reason": "合成未公开草稿"}).raise_for_status()
        old = report(patient, route, "合成旧版手提袋")
        send(patient, route + "/checkins/amend", {
            "checkin": old, "previous": "", "trend": "same", "body": "合成更正文件夹", "request_id": uuid4().hex,
        }).raise_for_status()
        result = query(patient, route).raise_for_status().json()
        review = result["preparation"]
        assert review["mode"] == "model" and review["stage"] == "draft"
        assert result["draft"] == QUESTION and not patient.get(route).json()["task"]["events"]
        assert "合成更正文件夹" in str(review) and "合成旧版手提袋" not in str(review)
        assert "合成安排" in str(review) and "合成未公开草稿" not in str(review)
        assert planner.calls[1]["results"] == [{"tool": "reports", "state": "corrected"}]
        assert "reports" in planner.calls[0]["required"]
        sent = json.dumps(planner.calls, ensure_ascii=False)
        assert all(value not in sent for value in (QUESTION, "合成", invite, old, route.split("/")[-1]))
        assert query(doctor, route).status_code == 403


def test_failure_preserves_preparation_and_negation_does_not_draft(planned_previsit):
    store, _, path, invite = planned_previsit
    planner = Script()
    planner.choices = ["offline"]
    with TestClient(create_pilot_app(store.path, origin=ORIGIN, timeline_planner=planner), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        route = path.removesuffix("/previsit")
        result = query(patient, route, "先别给护士发，帮我看看这次复诊的材料还缺啥").raise_for_status().json()
        assert "draft" not in result and result["preparation"]["mode"] == "fallback"
        assert "合成安排" in str(result) and len(planner.calls) == 1
        for text in ("这次复诊要带什么？", "不是问复诊还差什么材料，我想改约。", "上次医生让我复诊带什么？"):
            assert "preparation" not in query(patient, route, text).json()
        assert query(patient, route, QUESTION + "我现在喘不上气。").json()["notice"]
        assert len(planner.calls) == 1


def test_changed_progress_invalidates_preparation_before_delivery(planned_previsit):
    store, doctor, path, invite = planned_previsit
    start_previsit(doctor, path)
    route = path.removesuffix("/previsit")

    class SaveDuringPlanning:
        changed = False

        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            if not self.changed:
                self.changed = True
                command(patient, path, "save", patient.get(path).json(),
                        data={"reason": "合成另一设备刚刚保存"}).raise_for_status()
            return {"tool": observations["required"][0] if observations["required"] else "finish"}

    model = SaveDuringPlanning()
    with TestClient(create_pilot_app(store.path, origin=ORIGIN, timeline_planner=model), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        response = query(patient, route)
        assert model.changed and response.status_code == 409 and "合成安排" not in response.text


def test_mobile_review_preserves_draft_until_patient_confirms(planned_previsit, browser):
    store, doctor, path, invite = planned_previsit
    start_previsit(doctor, path)
    with (voice_browser_server(store.path, None) as address,
          browser.new_context(viewport={"width": 320, "height": 750}, has_touch=True) as ctx):
        page = ctx.new_page()
        writes = []
        page.on("request", lambda req: writes.append(req) if req.url.endswith("/action") else None)
        page.goto(address + "/preparation#invite=" + invite)
        page.locator("#guide-question").fill(QUESTION)
        page.locator("#guide-ask-local").tap()
        result = page.locator("#personal-answer")
        expect(result).to_contain_text("合成安排")
        expect(result.get_by_role("link", name="打开诊前资料")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        result.get_by_role("button", name="整理给护士").tap()
        expect(page.get_by_label("想请护士确认什么？", exact=True)).to_have_value(QUESTION)
        assert not writes
        page.get_by_role("button", name="确认发送", exact=True).tap()
        expect(page.locator("#question-history")).to_contain_text(QUESTION)
        assert len(writes) == 1
        page.locator("#guide-question").fill(QUESTION)
        page.locator("#guide-ask-local").tap()
        expect(result).to_contain_text("已有留言")
        expect(result.get_by_role("button", name="整理给护士")).to_have_count(0)
        assert len(writes) == 1


def test_new_preparation_request_can_follow_a_report_lookup(planned_previsit):
    store, _, path, invite = planned_previsit
    route = path.removesuffix("/previsit")
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        rid = report(patient, route)
        for key in ("report_context", "report_focus"):
            response = send(patient, route + "/ask-plan", {
                "revision": "1", "question": "复诊还缺哪些材料？", key: rid,
            }).raise_for_status().json()
            assert "preparation" in response and "合成安排" in str(response)


def test_time_scoped_queries_do_not_substitute_latest_report_or_preparation(planned_previsit):
    store, _, path, invite = planned_previsit
    route = path.removesuffix("/previsit")
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        report(patient, route, "合成今天近况不许当昨天")
        calls = query(patient, route, "复诊还没到，昨天护士给我打过电话吗？").raise_for_status().json()
        assert "callback_history" in calls and "preparation" not in calls
        response = query(patient, route, "复诊还差什么材料？昨天的近况报了什么？")
        assert "这天没有查到已提交的近况" in response.text and "合成今天近况" not in response.text
        for separator in ("？", "，"):
            assert "scheduled_checkin_days" in query(patient, route, f"复诊清单还差什么{separator}今天签到过吗？").text
        assert "draft" not in query(patient, route, "先 不 要 发 给 护 士，复诊还缺哪些资料？").json()


def test_changed_checklist_rejects_retry_and_preserves_only_current_evidence(planned_previsit):
    store, _, path, invite = planned_previsit
    route = path.removesuffix("/previsit")
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        before = query(patient, route).raise_for_status().json()
        ticket = next(offer["retry"] for offer in before["preparation"]["offers"] if offer["tool"] == "replies")

        def retry(text):
            return send(patient, route + "/ask-plan", {"revision": "1", "question": text, "preparation_retry": ticket})

        assert retry("复诊还缺啥材料？").status_code == 409
        send(patient, route + "/action", {"action": "check", "detail": "place", "version": "0",
                                          "revision": "1", "request_id": uuid4().hex}).raise_for_status()
        assert retry(QUESTION).status_code == 409
        after = query(patient, route).raise_for_status().json()
        assert "全部勾选" in after["answer"] and after["preparation"]["checked"] == ["核对到诊地点"]


def test_saved_previsit_hides_outdated_readiness_prompt(planned_previsit, browser):
    store, doctor, path, invite = planned_previsit
    start_previsit(doctor, path)
    with voice_browser_server(store.path, None) as address, browser.new_context() as ctx:
        page = ctx.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        page.get_by_role("button", name="复诊还缺哪些材料？", exact=True).click()
        result = page.locator("#personal-answer")
        result.get_by_role("link", name="打开诊前资料").click()
        panel = page.locator("#orthopedic-previsit")
        panel.locator('[name="reason"]').fill("最近的安排变了")
        panel.get_by_role("button", name="保存草稿").click()
        expect(page.locator("#patient-home-action")).to_contain_text("继续填写诊前资料")
        expect(result).to_have_count(0, timeout=1500)


def test_checklist_change_removes_previous_answer(planned_previsit, browser):
    store, _, _, invite = planned_previsit
    with voice_browser_server(store.path, None) as address, browser.new_context() as ctx:
        page = ctx.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        ask = page.get_by_role("button", name="复诊还缺哪些材料？", exact=True)
        ask.click()
        result = page.locator("#personal-answer")
        expect(result).to_contain_text("还没勾选")
        box = page.locator("#check-place")
        box.click()
        expect(box).to_be_checked()
        expect(result).to_have_count(0, timeout=1500)
        ask.click()
        expect(result).to_contain_text("全部勾选")


def test_progress_never_swallows_a_separate_lookup_or_medication_problem(planned_previsit):
    store, _, path, invite = planned_previsit
    route = path.removesuffix("/previsit")
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        report(patient, route, "合成原话")
        specific = query(patient, route, "复诊还缺哪些材料？我上次报了什么？")
        assert "checkin_memory" in specific.text and "合成原话" in specific.text
        assert "preparation" not in query(patient, route, "复诊还缺哪些材料？几点到？").json()
        for text in ("复诊还缺哪些材料？我吃错药了。", "复诊前，我的药漏服了，还差什么材料？"):
            answer = query(patient, route, text).raise_for_status()
            assert "medication_quote" in answer.text and "联系开药科室" in answer.text


def test_declining_a_message_skips_draft_and_does_not_require_replies(planned_previsit):
    store, _, path, invite = planned_previsit
    route = path.removesuffix("/previsit")
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        for ending in ("别写草稿。", "不发给护士。", "我只想看看，不留言。", "暂时不要联系护士。"):
            answer = query(patient, route, "复诊还差什么？" + ending).raise_for_status().json()
            assert "draft" not in answer
            assert not any(step["tool"] == "replies" for step in answer["preparation"]["steps"])


def test_readiness_uses_checklist_state_and_distinguishes_place_and_progress(planned_previsit):
    store, _, path, invite = planned_previsit
    route = path.removesuffix("/previsit")
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        report(patient, route, "合成帆布袋")
        for text in ("我给办好的资料打了勾，复诊还要拿哪些？", "要去复查了，清单准备到哪儿了？",
                     "帮我过一遍要带的资料，有落下的没有？", "复诊材料里没收拾好的还有哪几份？"):
            assert query(patient, route, text).json()["preparation"]["checked"] == []
        basic = query(patient, route, "这回复诊的资料齐不齐？").json()["preparation"]
        assert not any(step["tool"] == "replies" for step in basic["steps"])
        result = query(patient, route, "复诊资料还差啥？看看先前报的情况和护士回我的消息。").json()
        assert {step["tool"] for step in result["preparation"]["steps"]} >= {"reports", "replies"}
        for text in ("复诊要带什么材料？", "复诊清单先别帮我核对，我只看几点到。", "我到哪儿领复诊材料？"):
            assert "preparation" not in query(patient, route, text).json()


def test_checklist_progress_is_distinct_from_rescheduling_and_report_changes(planned_previsit):
    store, _, path, invite = planned_previsit
    route = path.removesuffix("/previsit")
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as patient:
        send(patient, "/api/invite", {"code": invite}).raise_for_status()
        report(patient, route, "合成更正标记")
        for text in ("我最近上报的近况想看改好的。复诊的材料哪些没备好？", "出门前看看材料那栏哪些还空着",
                     "清单我有些画掉了，哪些还得准备？", "想看复查清单里的未完成项"):
            assert "preparation" in query(patient, route, text).json()
        for text in ("想改下复诊时间，材料还没备好。", "准备的东西我还缺几样，可以改期吗？"):
            assert "preparation" not in query(patient, route, text).json()
