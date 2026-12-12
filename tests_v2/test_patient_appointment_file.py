import re
from datetime import timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_handoff_review import stub_api
from test_patient_discharge import hospital_bundle

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot_store import PilotStore, local_day


@pytest.fixture
def travel_case(tmp_path, request):
    source_kind = request.param
    store = PilotStore(tmp_path / "appointment-file.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成回访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=4)).isoformat()
    original_fields = {"kind": "check-appointment", "label": "合成病例隐私标签",
                       "contact": "010-55550123", "appointment": day, "provenance": "合成医护署名记录"}
    place = "门诊西楼　挂号大厅"
    instruction = "另外带上合成私人交代。"
    reads = {"status": 200, "before": None}

    def hospital(_method, _path, _body, _headers):
        if reads["before"]:
            reads["before"]()
        code = reads["status"]
        return code, hospital_bundle(day) if code == 200 else {}

    with stub_api(hospital) as upstream:
        bound = None
        reader = None
        if source_kind == "his":
            for account in (doctor_id, nurse_id):
                store.set_hospital_scope(account, hospital_namespace(upstream), "TEST-A", "合成病例隐私标签")
            reader = HospitalReader(upstream)
            bound = read_visit(reader, "TEST-A")
            place = bound["slot"]["place"]
        elif source_kind == "signed":
            instruction = "报到时间：09:40\n到诊地点：" + place + "\n" + instruction
        else:
            instruction = "到诊地点：" + place + "\n" + instruction
        fields = {**original_fields, "instruction": instruction}
        visit = store.publish(doctor, fields, uuid4().hex, bound, nurse=nurse_id)["id"]
        assert visit
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)

        def revise():
            store.replace(doctor, visit, 1, False, {**fields, "instruction": instruction + "\n新版合成交代。"}, bound)

        with voice_browser_server(store.path, None, hospital=reader) as address:
            yield {"origin": address, "invite": invite, "visit": visit, "day": day,
                   "place": place, "reads": reads, "revise": revise}


def visit_page(context, case):
    page = context.new_page()
    page.goto(case["origin"] + "/preparation#invite=" + case["invite"])
    expect(page.get_by_role("region", name="本次复诊安排")).to_be_visible()
    return page


@pytest.mark.parametrize("travel_case", ["his", "signed", "incomplete"], indirect=True)
def test_only_complete_verified_travel_details_download_as_a_minimal_offline_file(browser, travel_case, request):
    kind = request.node.callspec.params["travel_case"]
    width = 320 if kind == "his" else 390
    with browser.new_context(viewport={"width": width, "height": 844}, has_touch=True, accept_downloads=True) as phone:
        page = visit_page(phone, travel_case)
        save = page.get_by_role("button", name="下载到院信息", exact=True)
        if kind == "incomplete":
            expect(save).to_have_count(0)
            return
        actual = []
        page.on("download", lambda download: actual.append(download.suggested_filename))
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("另一段合成近况草稿。")
        with (
            page.expect_response("**/appointment?revision=1") as checked,
            page.expect_download() as downloaded,
        ):
            save.click()
        assert checked.value.ok and checked.value.headers["cache-control"] == "no-store"
        value = downloaded.value
        assert value.suggested_filename == "复诊到院信息.txt"
        assert value.failure() is None and actual == [value.suggested_filename]
        phone.set_offline(True)
        contents = Path(value.path()).read_text(encoding="utf-8")
        phone.set_offline(False)
        assert "日期　" + travel_case["day"] in contents
        assert "报到时间　09:40（上海时间）" in contents
        assert "到诊地点　" + travel_case["place"] in contents
        assert re.search(r"核对时间　\d{4}-\d{2}-\d{2} \d{2}:\d{2}（上海时间）", contents)
        assert "依据　" + ("医院预约" if kind == "his" else "医护已确认的安排") in contents
        assert "出发前请重新核对最新安排" in contents
        for withheld in (travel_case["visit"], travel_case["invite"], "TEST-A", "010-55550123", "私人交代", "隐私标签"):
            assert withheld not in contents
        expect(draft).to_have_value("另一段合成近况草稿。")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        capture(page, "patient-can-take-minimum-arrival-info-offline-" + kind, full_page=False)
        if kind == "his":
            travel_case["reads"]["status"] = 503
            with page.expect_response("**/appointment?revision=1"):
                save.click()
            expect(page.locator("#appointment-download-status")).to_have_text("暂时无法核对医院预约。本次没有下载。")
            expect(save).to_be_hidden()
            expect(page.locator('[data-appointment="time"]')).to_be_hidden()
            expect(draft).to_have_value("另一段合成近况草稿。")
            assert actual == [value.suggested_filename]
            capture(page, "patient-no-old-file-after-hospital-outage", full_page=False)


@pytest.mark.parametrize("travel_case", ["his"], indirect=True)
@pytest.mark.parametrize("during", ["hospital", "browser"])
def test_replacing_the_signed_plan_discards_an_inflight_travel_file(browser, travel_case, during):
    with browser.new_context(viewport={"width": 320, "height": 844}, has_touch=True, accept_downloads=True) as phone:
        page = visit_page(phone, travel_case)
        save = page.get_by_role("button", name="下载到院信息", exact=True)
        expect(save).to_be_visible()
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("继续填写另一段合成近况。")
        downloads = []
        page.on("download", lambda fired: downloads.append(fired))
        if during == "hospital":
            entered, release = Event(), Event()

            def pause():
                entered.set()
                assert release.wait(4)

            travel_case["reads"]["before"] = pause
            with page.expect_response("**/appointment?revision=1") as stale:
                save.click()
                try:
                    assert entered.wait(4)
                    travel_case["revise"]()
                finally:
                    release.set()
            assert stale.value.status == 409
            expect(page.locator("#appointment-download-status")).to_contain_text("本次没有下载")
        else:
            page.evaluate("""() => {
              const fetchNow = window.fetch;
              window.fetch = async (url, options) => {
                const result = await fetchNow(url, options);
                if (!url.endsWith('/appointment?revision=1') || !result.ok) return result;
                window.fetch = fetchNow;
                return new Promise(resolve => {
                  window.releaseVerifiedDownload = () => {
                    resolve(result);
                    setTimeout(() => document.documentElement.dataset.saveResponseReleased = 'true', 0);
                  };
                  document.documentElement.dataset.saveResponseHeld = 'true';
                });
              };
            }""")
            save.click()
            expect(page.locator("html")).to_have_attribute("data-save-response-held", "true")
            draft.focus()
            travel_case["revise"]()
            expect(page.locator("#appointment-download-status")).to_contain_text("本次没有下载", timeout=8500)
            expect(save).to_be_hidden()
            page.evaluate("window.releaseVerifiedDownload()")
            expect(page.locator("html")).to_have_attribute("data-save-response-released", "true")
            expect(draft).to_be_focused()
        expect(draft).to_have_value("继续填写另一段合成近况。")
        assert not downloads


def install_clipboard_probe(page):
    page.evaluate("""() => {
      window.syntheticClipboard = { writes: [], reject: false, hold: false };
      window.ClipboardItem = class { constructor(content) { this.content = content; } };
      Object.defineProperty(navigator, "clipboard", { value: {
        async write(items) {
          const contents = await items[0].content["text/plain"];
          if (window.syntheticClipboard.hold) await new Promise(resolve => {
            window.releaseClipboard = resolve;
            document.documentElement.dataset.clipboardWaiting = "1";
          });
          if (window.syntheticClipboard.reject) throw new Error("合成平台不允许复制");
          window.syntheticClipboard.writes.push(await contents.text());
        },
      } });
    }""")


@pytest.mark.parametrize("travel_case", ["his", "signed", "incomplete"], indirect=True)
def test_copy_shares_only_the_currently_verified_place_and_keeps_the_draft(browser, travel_case, request):
    kind = request.node.callspec.params["travel_case"]
    with browser.new_context(viewport={"width": 320, "height": 750}, has_touch=True) as phone:
        page = visit_page(phone, travel_case)
        source = {"his": "已核对院内预约", "signed": "医护已确认", "incomplete": "报到时间待核对"}
        expect(page.locator("#followup-appointment-source")).to_have_text(source[kind])
        install_clipboard_probe(page)
        copy = page.get_by_role("button", name="复制到诊地点", exact=True)
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("写给护士的合成草稿保留。")
        if kind == "incomplete":
            expect(page.locator("[data-followup-slot] [data-appointment=time]")).to_have_text("待核对")
            expect(page.locator("[data-followup-slot] [data-appointment=place]")).to_have_text(travel_case["place"])
            expect(page.get_by_role("button", name="下载到院信息", exact=True)).to_have_count(0)
        with page.expect_response("**/appointment?revision=1") as checked:
            copy.click(timeout=4000)
        assert checked.value.ok and checked.value.headers["cache-control"] == "no-store"
        status = page.locator("#appointment-copy-status")
        expect(status).to_have_text("已复制到诊地点。")
        assert page.evaluate("window.syntheticClipboard.writes") == [travel_case["place"]]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(draft).to_have_value("写给护士的合成草稿保留。")
        if kind == "his":
            travel_case["reads"]["status"] = 503
            with page.expect_response("**/appointment?revision=1"):
                copy.click()
            expect(status).to_have_text("暂时无法核对医院预约。本次没有复制。")
            expect(copy).to_be_hidden()
            assert page.evaluate("window.syntheticClipboard.writes") == [travel_case["place"]]
            expect(draft).to_have_value("写给护士的合成草稿保留。")
        if kind == "signed":
            page.evaluate("Object.assign(window.syntheticClipboard, { reject: true, hold: true })")
            copy.click()
            expect(page.locator("html")).to_have_attribute("data-clipboard-waiting", "1")
            with page.expect_download() as downloaded:
                page.get_by_role("button", name="下载到院信息", exact=True).click()
            assert downloaded.value.suggested_filename == "复诊到院信息.txt"
            page.evaluate("window.releaseClipboard()")
            fallback = page.get_by_role("textbox", name="已核对的到诊地点", exact=True)
            expect(fallback).to_have_value(travel_case["place"])
            expect(status).to_have_text("可以手动复制已核对的地点。")
            expect(draft).to_have_value("写给护士的合成草稿保留。")
            assert page.evaluate("window.syntheticClipboard.writes") == [travel_case["place"]]


@pytest.mark.parametrize("travel_case", ["his"], indirect=True)
def test_copy_discards_the_hospital_place_when_the_signed_plan_changes_during_the_read(browser, travel_case):
    with browser.new_context(viewport={"width": 320, "height": 750}, has_touch=True) as phone:
        page = visit_page(phone, travel_case)
        expect(page.locator("#followup-appointment-source")).to_have_text("已核对院内预约")
        install_clipboard_probe(page)
        entered, release = Event(), Event()

        def pause():
            entered.set()
            assert release.wait(6)

        travel_case["reads"]["before"] = pause
        copy = page.get_by_role("button", name="复制到诊地点", exact=True)
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("等核对地点时继续填写的合成草稿。")
        with page.expect_response("**/appointment?revision=1") as stale:
            copy.click()
            try:
                assert entered.wait(6)
                travel_case["revise"]()
            finally:
                release.set()
        assert stale.value.status == 409
        expect(page.locator("#appointment-copy-status")).to_contain_text("本次没有复制")
        expect(copy).to_be_hidden()
        expect(page.get_by_role("textbox", name="已核对的到诊地点", exact=True)).to_have_count(0)
        assert page.evaluate("window.syntheticClipboard.writes") == []
        expect(draft).to_have_value("等核对地点时继续填写的合成草稿。")


@pytest.mark.parametrize("travel_case", ["signed"], indirect=True)
@pytest.mark.parametrize(("label", "action", "selector"), [
    ("复制到诊地点", "复制", "#appointment-copy-status"),
    ("下载到院信息", "下载", "#appointment-download-status"),
])
def test_travel_actions_show_a_recovery_path_when_the_address_cannot_be_read(browser, travel_case, label, action, selector):
    with browser.new_context(viewport={"width": 320, "height": 750}, has_touch=True) as phone:
        page = visit_page(phone, travel_case)
        install_clipboard_probe(page)
        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = (url, options) => {
            if (!url.endsWith("/appointment?revision=1")) return fetchNow(url, options);
            document.documentElement.dataset.appointmentUnavailable = "1";
            return Promise.resolve(new Response('{"error":"合成不可用"}', {
              status: 403, headers: { "Content-Type": "application/json" },
            }));
          };
        }""")
        button = page.get_by_role("button", name=label, exact=True)
        button.click()
        expect(page.locator("html")).to_have_attribute("data-appointment-unavailable", "1")
        expect(page.locator(selector)).to_have_text("当前无法核对这份预约，请更新计划或联系随访科室。本次没有" + action + "。")
        expect(button).to_be_hidden()
        expect(page.get_by_role("button", name="更新计划", exact=True)).to_be_enabled()
        assert page.evaluate("window.syntheticClipboard.writes") == []
