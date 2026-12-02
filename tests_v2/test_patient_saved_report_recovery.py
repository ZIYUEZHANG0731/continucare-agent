import json

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared real browser fixture
from test_browser import voice_browser_server
from test_patient_entry import team_case
from test_reopened_report_receipt import pause_before_delivery

from continucare_v2.pilot_store import PilotStore, local_day

ORIGINAL = "第一位合成患者明确保留的近况草稿。"
REPLACED = "另一台设备重新保存的合成近况。"


def _note(page):
    return page.get_by_label("想告诉护士的变化", exact=True)


def _feedback(page):
    return page.get_by_role("region", name="本次近况提交", exact=True)


def _enter(page, origin, invitation):
    page.set_default_timeout(8_000)
    page.goto(origin + "/preparation#invite=" + invitation)
    expect(_note(page)).to_be_visible()


def _save(page, body):
    _note(page).fill(body)
    page.get_by_role("button", name="保存草稿", exact=True).click()
    expect(page.get_by_text("草稿已保存到随访账号", exact=False)).to_be_visible()


def _unknown_submission(page):
    pause_before_delivery(page)
    page.get_by_role("button", name="提交近况", exact=True).click()
    expect(_feedback(page)).to_contain_text("提交结果待确认")
    return page.evaluate("window.syntheticDelayedReport")


def _show_recovery(page):
    page.reload()
    expect(_feedback(page)).to_contain_text("暂未查到这次提交")
    expect(_feedback(page)).to_contain_text("未保存的改动需要重新填写")


def _open_saved(page):
    return _feedback(page).get_by_role("button", name="结束这次提交并打开已保存草稿", exact=True)


def _confirm_draft_not_in_web_storage(page, *texts):
    assert not page.evaluate("""texts => [localStorage, sessionStorage].some(storage =>
      Object.values(storage).some(value => texts.some(text => value.includes(text))))""", list(texts))


@pytest.mark.parametrize("change", ["replace", "remove"])
def test_recovery_rechecks_the_saved_draft_before_opening_it(browser, tmp_path, change):
    store = PilotStore(tmp_path / "changed-draft.sqlite")
    visit, _, invite, nurse, *_ = team_case(store, local_day())
    assert isinstance(visit, str)
    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 710}, has_touch=True) as first,
        browser.new_context(viewport={"width": 390, "height": 790}, has_touch=True) as second,
    ):
        recovering = first.new_page()
        _enter(recovering, origin, invite)
        _save(recovering, ORIGINAL)
        previous = _unknown_submission(recovering)
        request_id = json.loads(previous["options"]["body"])["request_id"]
        _show_recovery(recovering)
        expect(_note(recovering)).to_have_value("")

        other = second.new_page()
        _enter(other, origin, invite)
        other.get_by_role("button", name="继续上次草稿", exact=True).click()
        expect(_note(other)).to_have_value(ORIGINAL)
        if change == "replace":
            _save(other, REPLACED)
        else:
            _note(other).fill(ORIGINAL + " 这一段仍在编辑。")
            other.get_by_role("button", name="核对已保存草稿", exact=True).click()
            other.once("dialog", lambda dialog: dialog.accept())
            other.get_by_role("button", name="移除已保存草稿", exact=True).click()
            expect(other.get_by_text("已移除账号中的草稿。", exact=True)).to_be_visible()

        recovering.bring_to_front()
        with recovering.expect_response("**/checkin-receipt") as closed, recovering.expect_response("**/report-draft") as reread:
            _open_saved(recovering).click()
        assert closed.value.request.post_data_json == {"request_id": request_id, "action": "finish"}
        assert closed.value.json() == {"state": "closed"}
        assert reread.value.request.method == "GET" and reread.value.json()["generation"] == 2
        expect(_note(recovering)).to_have_value("")
        if change == "replace":
            expect(recovering.get_by_text("已保存的草稿有更新。请核对后选择是否继续。", exact=True)).to_be_focused()
            expect(recovering.get_by_text(REPLACED, exact=True)).to_be_visible()
            recovering.get_by_role("button", name="继续这份草稿", exact=True).click()
            expect(_note(recovering)).to_have_value(REPLACED)
        else:
            expect(recovering.get_by_text("当前没有已保存的草稿。", exact=True)).to_be_focused()
            expect(recovering.get_by_text(ORIGINAL, exact=True)).to_have_count(0)
            _note(recovering).fill(REPLACED)
        assert not store.checkins(nurse, visit)["entries"]
        with recovering.expect_response("**/checkins") as submitted:
            recovering.get_by_role("button", name="提交近况", exact=True).click()
        assert submitted.value.status == 201
        data = submitted.value.request.post_data_json
        assert data["body"] == REPLACED and data["request_id"] != request_id
        assert data.get("draft_generation") == ("2" if change == "replace" else None)
        assert [row["body"] for row in store.checkins(nurse, visit)["entries"]] == [REPLACED]
        _confirm_draft_not_in_web_storage(recovering, ORIGINAL, REPLACED)


def test_late_draft_response_cannot_fill_another_case(browser, tmp_path):
    store = PilotStore(tmp_path / "switched-draft.sqlite")
    original_visit, _, original_invite, original_nurse, *_ = team_case(store, local_day())
    other_visit, _, other_invite, other_nurse, *_ = team_case(store, local_day())
    assert isinstance(original_visit, str) and isinstance(other_visit, str)
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 710}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        _enter(page, origin, original_invite)
        _save(page, ORIGINAL)
        _unknown_submission(page)
        _show_recovery(page)
        page.evaluate("""oldVisit => {
          const send = window.fetch;
          let received;
          window.originalDraftArrived = new Promise(resolve => { received = resolve; });
          window.fetch = async (url, options) => {
            const result = await send(url, options);
            if (url === "/api/visits/" + oldVisit + "/report-draft" && !options?.method && result.ok) {
              const saved = await result.clone().json();
              const pending = new Promise(resolve => { window.releaseOriginalDraft = resolve; });
              received(saved.draft.body);
              await pending;
            }
            return result;
          };
        }""", original_visit)
        _open_saved(page).click()
        expect(page.get_by_text("正在核对已保存的草稿…", exact=True)).to_be_visible()
        assert page.evaluate("() => window.originalDraftArrived") == ORIGINAL

        other = phone.new_page()
        with page.expect_response("**/api/visits/" + other_visit + "/checkins") as settled:
            _enter(other, origin, other_invite)
        assert settled.value.ok
        page.bring_to_front()
        expect(page.get_by_text("正在核对已保存的草稿…", exact=True)).to_have_count(0)
        _note(page).fill(REPLACED)
        page.evaluate("""async () => {
          window.releaseOriginalDraft();
          await new Promise(requestAnimationFrame);
          await new Promise(requestAnimationFrame);
        }""")
        expect(_note(page)).to_have_value(REPLACED)
        expect(_feedback(page)).to_have_count(0)
        expect(page.get_by_text(ORIGINAL, exact=True)).to_have_count(0)
        _confirm_draft_not_in_web_storage(page, ORIGINAL, REPLACED)
        assert not store.checkins(original_nurse, original_visit)["entries"]
        assert not store.checkins(other_nurse, other_visit)["entries"]


@pytest.mark.parametrize("old_outcome", ["closed", "recorded"])
def test_recovery_respects_the_old_request_terminal_state(browser, tmp_path, old_outcome):
    store = PilotStore(tmp_path / "receipt-terminal-state.sqlite")
    visit, _, invite, nurse, *_ = team_case(store, local_day())
    assert isinstance(visit, str)
    with voice_browser_server(store.path, None) as origin, browser.new_context() as phone:
        page = phone.new_page()
        _enter(page, origin, invite)
        _save(page, ORIGINAL)
        previous = _unknown_submission(page)
        request_id = json.loads(previous["options"]["body"])["request_id"]
        if old_outcome == "closed":
            receipt = page.request.post(origin + "/api/visits/" + visit + "/checkin-receipt",
                                        data={"request_id": request_id, "action": "finish"}, headers={"Origin": origin})
            assert receipt.json() == {"state": "closed"}
            page.reload()
            expect(_feedback(page)).to_contain_text("上次提交已结束")
            _feedback(page).get_by_role("button", name="打开已保存草稿", exact=True).click()
            expect(_note(page)).to_have_value(ORIGINAL)
            assert not store.checkins(nurse, visit)["entries"]
        else:
            _show_recovery(page)
            arrived = page.evaluate("""async ({url, options}) => {
              const saved = await fetch(url, options);
              return {status: saved.status, id: (await saved.json()).id};
            }""", previous)
            assert arrived["status"] == 201
            with page.expect_response("**/checkin-receipt") as confirmed:
                _open_saved(page).click()
            assert confirmed.value.request.post_data_json == {"request_id": request_id, "action": "finish"}
            assert confirmed.value.json()["state"] == "recorded"
            expect(_feedback(page)).to_contain_text("上次提交已记录")
            expect(_note(page)).to_have_value("")
            _feedback(page).get_by_role("button", name="查看这条近况", exact=True).click()
            expect(page.locator("#checkin-" + arrived["id"])).to_be_focused()
            assert [row["id"] for row in store.checkins(nurse, visit)["entries"]] == [arrived["id"]]
