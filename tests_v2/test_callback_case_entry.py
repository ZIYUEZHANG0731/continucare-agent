from contextlib import ExitStack
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared scenario clock


class Case:
    def __init__(self, store, scheduler, fields, day, doctor, nurse, nurse_id, label):
        self.label = label
        self.id = store.publish(doctor, {
            "kind": "check-appointment", "label": label, "instruction": "这是一份合成随访安排。",
            "contact": "010-55550123", "provenance": "合成登记",
            "appointment": (day + timedelta(days=7)).isoformat(),
        }, uuid4().hex, nurse=nurse_id)["id"]
        scheduler.sign(doctor, self.id, fields)
        self.invite = store.release_invitation(nurse, self.id, 1, uuid4().hex)
        self.booking = ""

    @property
    def reference(self):
        return self.id[:12].upper()


def staff(page, origin, code):
    page.goto(origin + "/preparation")
    page.get_by_label("访问码", exact=True).fill(code)
    page.get_by_role("button", name="进入工作区", exact=True).click()


def open_case(page, case):
    page.get_by_role("button", name=case.label, exact=False).click()
    expect(page.get_by_role("heading", name=case.label, exact=True)).to_be_visible()


@pytest.fixture
def callback_scene(cadence, browser):
    fields, move, scheduler = cadence
    store = scheduler.store
    first_day = move(0, 8).date()
    _, doctor_key = store.issue_staff("合成台账医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成台账护士", "nurse")
    _, desk_key = store.issue_staff("合成院内终端", "terminal")
    successor_id, _ = store.issue_staff("合成接班护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    cases = [
        Case(store, scheduler, fields, first_day, doctor, nurse, nurse_id, label)
        for label in ("合成晨间回拨患者", "合成傍晚回拨患者")
    ]
    move(0, 17)
    for case in cases:
        task, = scheduler.status(nurse, case.id)["tasks"]
        scheduler.act(nurse, case.id, task["id"], "no_answer", uuid4().hex, "", task["basis"])

    with voice_browser_server(store.path, None) as origin, ExitStack() as sessions:
        def room(width=320, height=740):
            context = sessions.enter_context(browser.new_context(
                viewport={"width": width, "height": height}, locale="zh-CN",
                has_touch=width < 600, timezone_id="Asia/Shanghai",
            ))
            return context.new_page()

        mobile_nurse = room()
        staff(mobile_nurse, origin, nurse_key)
        for index, case in enumerate(cases):
            if index:
                mobile_nurse.get_by_role("button", name="返回计划列表", exact=True).click()
            open_case(mobile_nurse, case)
            callback = mobile_nurse.get_by_role("region", name="请电话核对近况", exact=True)
            callback.get_by_text("安排下次回拨", exact=True).click()
            callback.get_by_label("回拨时间（上海时间）", exact=True).fill(
                first_day.isoformat() + f"T18:{15 + index * 10}"
            )
            with mobile_nurse.expect_response("**/cadence/callback") as saved:
                callback.get_by_role("button", name="保存回拨时间", exact=True).click()
            assert saved.value.ok
            case.booking = saved.value.request.post_data_json["request_id"]

        # Record a genuine patient update through the normal phone form after the original booking date.
        phone = room(390)
        now = move(1, 9, 8)
        phone.clock.set_fixed_time(now)
        phone.goto(origin + "/preparation#invite=" + cases[0].invite)
        expect(phone.get_by_role("heading", name=cases[0].label, exact=True)).to_be_visible()
        expect(phone.get_by_text("查看本例的回拨登记", exact=True)).to_have_count(0)
        phone.get_by_label("想告诉护士的变化", exact=True).fill("合成随访近况。")
        with phone.expect_response("**/checkins") as sent:
            phone.get_by_role("button", name="提交近况", exact=True).click()
        assert sent.value.ok and sent.value.request.post_data_json["body"] == "合成随访近况。"
        capture(phone, "callback-case-patient-submitted-normal-report", full_page=False)

        yield origin, first_day.isoformat(), now, successor_id, cases, (nurse_key, doctor_key, desk_key), room


def search_terminal(page, reference):
    page.get_by_label("随访编号", exact=True).fill(reference)
    page.get_by_role("button", name="查找", exact=True).click()
    expect(page.get_by_role("heading", name="查找结果", exact=False)).to_be_focused()


def original_booking(root, day, case, time):
    title = root.get_by_role("heading", name=day + " 的原预约回拨", exact=True)
    expect(title).to_be_focused()
    evidence = root.get_by_text("原预约编号 " + case.booking, exact=False).locator("..")
    expect(evidence).to_contain_text(time)
    expect(evidence).to_contain_text("登记时的签发计划 · 第 1 版")
    expect(evidence).to_contain_text("合成台账护士")
    return evidence


def test_read_original_callback_from_selected_case_and_keep_global_register(callback_scene, browser):
    origin, day, now, _, cases, keys, room = callback_scene
    first, other = cases
    for role, width, key in zip(("nurse", "doctor", "terminal"), (320, 1280, 320), keys, strict=True):
        page = room(width, 450 if width == 320 else 820)
        page.clock.set_fixed_time(now)
        unexpected = []
        page.on("pageerror", lambda problem, errors=unexpected: errors.append(str(problem)))
        staff(page, origin, key)
        requests = []
        page.on("request", lambda request, reads=requests: reads.append(request.url)
                if "/callback-register?" in request.url or "/plan-register?" in request.url else None)
        label = "查看本例的回拨登记"
        if role == "terminal":
            # Both rows in the work queue, and even a uniquely matching partial search,
            # leave the global lookup as the entry point.
            expect(page.get_by_text(label, exact=True)).to_have_count(0)
            search_terminal(page, first.reference[:6])
            expect(page.get_by_text(label, exact=True)).to_have_count(0)
            search_terminal(page, "随访编号 " + first.reference[:6] + "-" + first.reference[6:])
            region = page.get_by_role("region", name="随访运营", exact=True)
            row = region.get_by_role("listitem").filter(has_text=first.reference)
            expect(row.get_by_text(label, exact=True)).to_have_count(1)
        else:
            open_case(page, first)
            if role == "nurse":
                expect(page.get_by_text("合成随访近况。", exact=True)).to_be_visible()
            row = page.locator("main")
        requests.clear()
        snapshot = row.aria_snapshot()
        assert snapshot.count(label) == 1
        if role != "terminal":
            assert snapshot.index(first.label) < snapshot.index(label) < snapshot.index("本次复诊")
        print(browser.browser_type.name, role, "discovery", [
            line.strip() for line in snapshot.splitlines()
            if label in line or ("heading" in line and first.label in line) or "随访编号 " + first.reference in line
        ])
        trigger = row.get_by_text(label, exact=True)
        trigger.scroll_into_view_if_needed()
        capture(page, "direct-" + role + "-discovery", full_page=False)
        trigger.focus()
        page.keyboard.press("Enter")
        date = row.get_by_label("原预约日期（北京时间）", exact=True)
        expect(date).to_be_visible()
        page.keyboard.press("Tab")
        expect(date).to_be_focused()
        assert date.input_value() == now.date().isoformat()
        assert not requests
        date.fill(day)
        submit = row.get_by_role("button", name="核对原预约回拨", exact=True)
        with page.expect_response("**/api/team/callback-register?*") as received:
            submit.press("Enter")
        assert received.value.ok and received.value.json()["visit"] == first.id
        evidence = original_booking(row, day, first, "18:15")
        expect(row.get_by_text(other.booking, exact=False)).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        inspector = evidence.get_by_text("核对登记人员编号", exact=True)
        inspector.scroll_into_view_if_needed()
        assert inspector.evaluate("""node => {
            const rect = node.getBoundingClientRect();
            const target = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
            return node.contains(target);
        }""")
        assert len(requests) == 1 and "/callback-register?" in requests[0]
        assert not unexpected
        print(browser.browser_type.name, role, 3, [label, "输入原预约日期", "核对原预约回拨"],
              evidence.inner_text().splitlines()[:4])
        capture(page, "direct-" + role + "-original-booking", full_page=False)

        if role == "terminal":
            page.get_by_text("计划签发登记", exact=True).click()
            page.get_by_label("随访编号（12 位或完整编号）").fill(other.reference)
            page.get_by_role("button", name="查询签发记录", exact=True).click()
            expect(page.get_by_role("heading", name="随访 " + other.reference + " 的签发记录")).to_be_visible()
            global_panel = page.locator("details").filter(
                has=page.get_by_text("计划签发登记", exact=True)
            )
            global_panel.get_by_text(label, exact=True).click()
            global_date = global_panel.get_by_label("原预约日期（北京时间）", exact=True)
            global_date.fill(day)
            global_panel.get_by_role("button", name="核对原预约回拨", exact=True).click()
            original_booking(global_panel, day, other, "18:25")
            expect(row.get_by_role("listitem").filter(has_text=first.booking)).to_be_visible()
            dates = page.get_by_label("原预约日期（北京时间）", exact=True)
            assert len(set(dates.evaluate_all("inputs => inputs.map(input => input.id)"))) == 2
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def register_in(root, day):
    root.get_by_text("查看本例的回拨登记", exact=True).click()
    root.get_by_label("原预约日期（北京时间）", exact=True).fill(day)
    root.get_by_role("button", name="核对原预约回拨", exact=True).click()


def hold_register(page, case):
    page.evaluate("""visit => {
      const fetchNormally = window.fetch;
      window.heldCallbackReads = [];
      window.fetch = async (url, options) => {
        const receipt = fetchNormally(url, options);
        if (typeof url !== "string" || !url.startsWith("/api/team/callback-register?")
            || new URL(url, location.href).searchParams.get("visit") !== visit) {
          return receipt;
        }
        let release;
        const pending = new Promise(resolve => { release = resolve; });
        const body = receipt.then(response => response.clone().json());
        window.heldCallbackReads.push({ release, body });
        const response = await receipt;
        await pending;
        return response;
      };
    }""", case.id)


def pending_register(page, action, booking):
    with page.expect_response("**/api/team/callback-register?*") as received:
        action()
    expect(page.get_by_text("正在读取原预约回拨…", exact=True)).to_be_visible()
    assert received.value.ok
    assert page.evaluate("async () => (await window.heldCallbackReads[0].body).entries[0].id") == booking


def deliver_register(page):
    page.evaluate("""async () => {
      window.heldCallbackReads.shift().release();
      await new Promise(requestAnimationFrame);
      await new Promise(requestAnimationFrame);
    }""")


@pytest.mark.parametrize("role", ["nurse", "terminal"])
def test_closed_or_replaced_case_ignores_late_original_booking(callback_scene, role):
    origin, day, now, _, cases, keys, room = callback_scene
    first, other = cases
    page = room()
    page.clock.set_fixed_time(now)
    staff(page, origin, keys[0] if role == "nurse" else keys[2])
    if role == "nurse":
        open_case(page, first)
    else:
        search_terminal(page, first.reference)
    hold_register(page, first)
    root = page.locator("main")
    pending_register(page, lambda: register_in(root, day), first.booking)
    trigger = root.get_by_text("查看本例的回拨登记", exact=True)
    trigger.press("Enter")
    expect(root.get_by_label("原预约日期（北京时间）")).to_be_hidden()
    deliver_register(page)
    trigger.press("Enter")
    expect(root.get_by_label("原预约日期（北京时间）")).to_be_visible()
    expect(root.get_by_role("heading", name=day + " 的原预约回拨")).to_have_count(0)
    expect(root.get_by_text(first.booking, exact=False)).to_have_count(0)

    pending_register(page, root.get_by_role("button", name="核对原预约回拨", exact=True).click, first.booking)
    if role == "nurse":
        page.get_by_role("button", name="返回计划列表", exact=True).click()
        open_case(page, other)
    else:
        search_terminal(page, other.id)
        expect(page.get_by_text("随访编号 " + other.reference, exact=False)).to_be_visible()
    deliver_register(page)
    expect(root.get_by_text(first.booking, exact=False)).to_have_count(0)
    register_in(root, day)
    original_booking(root, day, other, "18:25")


def test_transferred_case_rejects_fresh_lookup_and_discards_late_result(callback_scene):
    origin, day, now, successor_id, cases, keys, room = callback_scene
    first, other = cases
    nurse = room()
    nurse.clock.set_fixed_time(now)
    staff(nurse, origin, keys[0])
    open_case(nurse, first)
    desk = room(1280)
    staff(desk, origin, keys[2])
    search_terminal(desk, first.reference)
    region = desk.get_by_role("region", name="随访运营", exact=True)
    row = region.get_by_role("listitem").filter(has_text=first.reference)
    row.get_by_text("交接给另一位护士", exact=True).click()
    row.get_by_label("接手护士", exact=True).select_option(successor_id)
    hold_register(nurse, first)
    pending_register(nurse, lambda: register_in(nurse.locator("main"), day), first.booking)
    with desk.expect_response("**/api/terminal/reassign") as reassigned:
        row.get_by_role("button", name="确认交接", exact=True).click()
    assert reassigned.value.ok
    endpoint = origin + "/api/team/callback-register?visit=" + first.id + "&day=" + day
    assert nurse.request.get(endpoint).status == 404
    nurse.bring_to_front()
    expect(nurse.get_by_role("heading", name="今日随访", exact=True)).to_be_visible(timeout=11000)
    deliver_register(nurse)
    expect(nurse.get_by_text(first.booking, exact=False)).to_have_count(0)
    expect(nurse.get_by_role("button", name=first.label, exact=False)).to_have_count(0)
    open_case(nurse, other)
    register_in(nurse.locator("main"), day)
    original_booking(nurse.locator("main"), day, other, "18:25")
