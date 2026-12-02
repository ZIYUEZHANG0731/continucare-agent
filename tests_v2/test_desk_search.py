from contextlib import ExitStack
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414 — repository browser fixture
from test_browser import live_url
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day

SEARCH = "/api/team/desk-search"


@pytest.fixture
def desk(tmp_path):
    store = PilotStore(tmp_path / "search.sqlite")
    roles = {role: store.issue_staff("合成" + role, kind) for role, kind in (
        ("doctor", "doctor"), ("nurse", "nurse"), ("relief", "nurse"), ("terminal", "terminal"),
    )}
    sessions = {role: store.login(secret) for role, (_, secret) in roles.items()}
    appointment = (local_day() + timedelta(days=2)).isoformat()
    fields = {"appointment": appointment, "kind": "check-appointment", "instruction": "合成计划原文",
              "provenance": "合成签署", "contact": "010-55550127"}
    cases = []
    for number in range(43):
        plan = store.publish(sessions["doctor"], {**fields, "label": f"合成病例 山田Ｃａｆé {number:02}"},
                             uuid4().hex, nurse=roles["nurse"][0])
        cases.append(plan["id"])
    return store, roles, sessions, fields, cases


def lookup(client, q, page="1", **extra):
    return send(client, SEARCH, {"q": q, "page": page, **extra})


def test_unicode_search_bounds_and_current_assignments(desk):
    store, roles, sessions, fields, cases = desk
    app = create_pilot_app(store.path, origin=ORIGIN)
    with ExitStack() as stack:
        def login(role):
            client = stack.enter_context(TestClient(app, base_url=ORIGIN))
            assert send(client, "/api/login", {"code": roles[role][1]}).status_code == 200
            return client

        doctor, nurse, relief, terminal = [login(role) for role in ("doctor", "nurse", "relief", "terminal")]
        ref = cases[-1][:12].upper()
        initial = lookup(nurse, "山田ＣＡＦＥ\u0301 42")
        assert initial.status_code == 200
        assert initial.json()["visits"][0]["id"] == cases[-1]
        assert lookup(nurse, "山田ＣＡＦＥ\u0301 42", validator=initial.headers["etag"]).status_code == 204
        for q in ("", "中" * 81):
            assert lookup(nurse, q).status_code == 400
        for page in ("0", "9999999", "-2"):
            assert lookup(nurse, "山田", page=page).status_code == 400
        assert lookup(nurse, "山田", preserved="bad-id").status_code == 400
        assert lookup(nurse, "山田", preserved=cases[0] + "," + cases[0]).status_code == 400
        assert lookup(doctor, "查无匹配").json()["total"] == 0
        assert lookup(terminal, "山田").json()["total"] == 0
        order = lookup(terminal, "随访编号 " + ref[:4] + "-" + ref[4:]).json()
        assert order["visits"][0]["id"] == cases[-1]
        assert "label" not in order["visits"][0]
        assert fields["instruction"] not in str(order)
        assert lookup(relief, ref).json()["total"] == 0

        transfer = {"visit": cases[-1], "nurse": roles["relief"][0], "request_id": uuid4().hex,
                    "basis": order["visits"][0]["nurse_basis"]}
        assert send(terminal, "/api/terminal/reassign", transfer).status_code == 200
        changed = lookup(nurse, "山田ＣＡＦＥ\u0301 42", validator=initial.headers["etag"])
        assert changed.status_code == 200 and changed.json()["total"] == 0
        assert lookup(relief, ref).json()["visits"][0]["id"] == cases[-1]
        assert lookup(doctor, ref).json()["visits"][0]["id"] == cases[-1]
        store.terminal_revoke(sessions["terminal"], roles["relief"][0])
        assert lookup(relief, ref).status_code == 401
        assert lookup(terminal, ref).json()["visits"][0]["owner_unavailable"]

        closed = cases[0]
        store.withdraw(sessions["doctor"], closed, 1)
        old = lookup(doctor, closed).json()["visits"]
        assert old[0]["id"] == closed and old[0]["stopped"]
        assert lookup(terminal, closed).json()["total"] == 0
        history = terminal.get("/api/team/plan-register", params={"number": closed})
        assert history.status_code == 200 and history.json()["withdrawn"]
        assert [entry["revision"] for entry in history.json()["entries"]] == [1]


def test_search_page_pins_eligible_cases_and_counts_all_matches(desk):
    store, roles, sessions, fields, _ = desk
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as api:
        assert send(api, "/api/login", {"code": roles["doctor"][1]}).status_code == 200
        pages = [lookup(api, "合成病例", str(page)).json() for page in (1, 2, 3)]
        visited = [row["id"] for page in pages for row in page["visits"]]
        assert len(set(visited)) == len(visited) == 43
        assert [len(page["visits"]) for page in pages] == [20, 20, 3]
        assert all(page["pages"] == 3 and page["total"] == 43 for page in pages)
        assert len({page["order"] for page in pages}) == 1

        moved = pages[0]["visits"][0]["id"]
        store.replace(sessions["doctor"], moved, 1, False, {
            **fields, "appointment": (local_day() + timedelta(days=5)).isoformat(),
        })
        preserved = [row["id"] for row in pages[1]["visits"]]
        kept = lookup(api, "合成病例", "2", preserved=",".join(preserved)).json()
        assert [row["id"] for row in kept["visits"]] == preserved
        assert kept["order_changed"] and kept["order"] != pages[1]["order"]

        store.terminal_reassign(sessions["terminal"], preserved[0], "nurse", roles["relief"][0], "1:0", uuid4().hex)
        assert send(api, "/api/login", {"code": roles["nurse"][1]}).status_code == 200
        current = lookup(api, "合成病例", "2", preserved=",".join(preserved)).json()
        assert current["total"] == 42 and current["order_changed"]
        assert [row["id"] for row in current["visits"]] == preserved[1:]


def test_staff_search_polls_without_loading_desk_and_removes_transferred_row(desk, browser):
    store, roles, sessions, _, cases = desk
    with live_url(store.path, "--pilot") as address, browser.new_context(viewport={"width": 390, "height": 825}) as context:
        page = context.new_page()
        page.goto(address + "/preparation")
        page.get_by_label("访问码", exact=True).fill(roles["nurse"][1])
        page.get_by_role("button", name="进入工作区", exact=True).click()
        queue = page.get_by_role("region", name="患者队列")
        expect(queue).to_be_visible()
        requests = []
        page.on("request", lambda request: requests.append((request.method, request.url.removeprefix(address))))
        page.get_by_role("searchbox").fill("山田ＣＡＦＥ\u0301 42")
        page.get_by_role("button", name="查找", exact=True).click()
        expect(queue.get_by_role("button", name="合成病例 山田Ｃａｆé 42", exact=False)).to_be_visible()
        # A poll already in flight may have read the old assignment before the handoff commits.
        responses = []
        page.on("response", lambda item: responses.append(item) if item.url.endswith(SEARCH) else None)
        store.terminal_reassign(sessions["terminal"], cases[-1], "nurse", roles["relief"][0], "1:0", uuid4().hex)
        expect(queue.get_by_text("当前授权范围内没有匹配的随访。", exact=True)).to_be_visible(timeout=12000)
        assert any(item.request.method == "POST" and item.status == 200 and item.json()["total"] == 0 for item in responses)
        assert ("GET", "/api/visits") not in requests
        assert not any("山田" in url or cases[-1] in url for _, url in requests)
        page.get_by_role("button", name="清除查找", exact=True).click()
        expect(queue.get_by_role("heading", name="患者队列", exact=True)).to_be_visible()


def test_search_pagination_keeps_selected_case_after_new_order(desk, browser):
    store, roles, sessions, fields, _ = desk
    with live_url(store.path, "--pilot") as address, browser.new_context(viewport={"width": 390, "height": 825}) as context:
        page = context.new_page()
        page.goto(address + "/preparation")
        page.get_by_label("访问码", exact=True).fill(roles["doctor"][1])
        page.get_by_role("button", name="进入工作区", exact=True).click()
        queue = page.get_by_role("region", name="患者队列")
        expect(queue).to_be_visible()
        page.get_by_role("searchbox").fill("山田")
        page.get_by_role("button", name="查找", exact=True).click()
        pager = queue.get_by_role("navigation", name="随访分页")
        expect(pager).to_contain_text("第 1/3 页，共 43 例")
        first = store.overview(sessions["doctor"])["visits"][0]["id"]
        pager.get_by_role("button", name="下一页").click()
        expect(pager).to_contain_text("第 2/3 页，共 43 例")
        cards = queue.locator(".pilot-visit-button")
        before = cards.all_text_contents()
        label = cards.first.evaluate("(button) => button.firstChild.textContent")
        requests = []
        page.on("request", lambda request: requests.append((request.method, request.url.removeprefix(address))))
        store.replace(sessions["doctor"], first, 1, False,
                      {**fields, "appointment": (local_day() + timedelta(days=5)).isoformat()})
        expect(pager.get_by_text("有更新，当前翻页顺序已保留。", exact=False)).to_be_visible(timeout=12000)
        assert cards.all_text_contents() == before
        expect(pager.get_by_role("button", name="下一页")).to_be_disabled()
        cards.first.click()
        expect(page.get_by_role("heading", name=label, exact=True)).to_be_visible()
        page.get_by_role("button", name="返回计划列表", exact=True).click()
        expect(pager).to_contain_text("第 2/3 页，共 43 例")
        assert cards.all_text_contents() == before
        assert ("GET", "/api/visits") not in requests
        page.get_by_role("button", name="立即更新", exact=True).click()
        expect(pager.get_by_role("button", name="下一页")).to_be_enabled()


def test_terminal_can_handoff_search_result_and_revoke_receiving_nurse(desk, browser):
    store, roles, _, _, cases = desk
    ref = cases[-1][:12].upper()
    with live_url(store.path, "--pilot") as address, browser.new_context(viewport={"width": 1200, "height": 825}) as context:
        page = context.new_page()
        page.goto(address + "/preparation")
        page.get_by_label("访问码", exact=True).fill(roles["terminal"][1])
        page.get_by_role("button", name="进入工作区", exact=True).click()
        queue = page.get_by_role("region", name="随访运营")
        expect(queue).to_be_visible()
        requests = []
        page.on("request", lambda request: requests.append((request.method, request.url.removeprefix(address))))
        page.get_by_role("searchbox").fill(ref)
        page.get_by_role("button", name="查找", exact=True).click()
        expect(queue.get_by_role("heading", name="查找结果 · 1 例")).to_be_visible()
        queue.get_by_text("交接给另一位护士", exact=True).click()
        queue.get_by_label("接手护士").select_option(roles["relief"][0])
        with page.expect_response(lambda item: item.url.endswith("/api/terminal/reassign")) as handed_off:
            queue.get_by_role("button", name="确认交接", exact=True).click()
        assert handed_off.value.status == 200 and handed_off.value.json() == {"saved": True}
        assigned = queue.locator("#staffing-" + cases[-1])
        expect(assigned).to_contain_text("合成relief")
        expect(assigned).to_be_focused()
        assert requests.count(("POST", SEARCH)) >= 2
        assert ("GET", "/api/terminal") not in requests
        page.get_by_role("button", name="清除查找", exact=True).click()
        roster = page.get_by_role("region", name="医护名册")
        expect(roster).to_be_visible()
        page.once("dialog", lambda dialog: dialog.accept())
        roster.get_by_role("button", name="停用 合成relief", exact=True).click()
        expect(roster.get_by_text("护士 · 已停用", exact=True)).to_be_visible()
        page.get_by_role("searchbox").fill(ref)
        page.get_by_role("button", name="查找", exact=True).click()
        expect(queue.get_by_text("护士需交接", exact=True)).to_be_visible()
