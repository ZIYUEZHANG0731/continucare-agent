from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import live_url
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day


def publish(store, doctor, nurse, label):
    return store.publish(doctor, {
        "kind": "check-appointment", "label": label, "instruction": "合成随访安排",
        "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (local_day() + timedelta(days=2)).isoformat(),
    }, uuid4().hex, nurse=nurse)["id"]


@pytest.fixture
def burst(tmp_path):
    store = PilotStore(tmp_path / "queue.sqlite")
    roles = {"doctor": ("合成主诊医生", "doctor"), "nurse": ("合成首班护士", "nurse"),
             "backup": ("合成接班护士", "nurse"), "departed": ("合成离岗医生", "doctor"),
             "terminal": ("合成医院终端", "terminal")}
    staff = {key: store.issue_staff(name, role) for key, (name, role) in roles.items()}
    sessions = {key: store.login(code) for key, (_, code) in staff.items()}
    visits = [
        publish(store, sessions["doctor"], staff["nurse"][0], f"合成随访患者{index:02}")
        for index in range(48)
    ]
    for index, visit in enumerate(visits):
        invite = store.release_invitation(sessions["nurse"], visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        store.detail(patient, visit)
        visits[index] = (visit, patient)

    def send_report(index):
        visit, patient = visits[index]
        request_id = uuid4().hex
        args = patient, visit, 1, "worse" if index >= 28 else "same", "合成近况原文", request_id
        report = store.record_checkin(*args)
        assert store.record_checkin(*args) == report
        if index < 24:
            store.refer_checkin(sessions["nurse"], visit, report)
        return report

    with ThreadPoolExecutor(max_workers=16) as pool:
        reports = list(pool.map(send_report, range(44)))
    assert len(set(reports)) == 44
    unavailable = publish(store, sessions["departed"], staff["nurse"][0], "合成当前无医生")
    store.terminal_revoke(sessions["terminal"], staff["departed"][0])
    return store, staff, sessions, visits, unavailable


def test_peak_workbench_keeps_case_scope_and_conditional_reads(burst):
    store, staff, _, visits, unavailable = burst
    app = create_pilot_app(store.path, origin=ORIGIN)
    with ExitStack() as clients:
        def login(role):
            api = clients.enter_context(TestClient(app, base_url=ORIGIN))
            assert send(api, "/api/login", {"code": staff[role][1]}).is_success
            return api

        doctor, nurse, backup, terminal = (login(role) for role in ("doctor", "nurse", "backup", "terminal"))
        paths = ((doctor, "/api/visits"), (nurse, "/api/visits"), (terminal, "/api/terminal"))
        snapshots = [api.get(path) for api, path in paths]
        for (api, path), original in zip(paths, snapshots, strict=True):
            empty = api.get(path, headers={"If-None-Match": original.headers["etag"]})
            assert empty.status_code == 304 and not empty.content
        doctors, nurses, ops = (response.json()["visits"] for response in snapshots)
        assert len(doctors) == 48 and len(nurses) == len(ops) == 49
        assert sum(row["queue_lane"] == "pending" for row in doctors) == 24
        assert sum(row["queue_lane"] == "priority" for row in nurses) == 16
        assert sum(row["unread_checkins"] for row in nurses) == 20
        assert ops[0]["id"] == unavailable and ops[0]["queue_lane"] == "priority"
        assert "合成近况原文" not in snapshots[2].text

        visit = visits[30][0]
        row = next(row for row in ops if row["id"] == visit)
        args = {"visit": visit, "nurse": staff["backup"][0], "basis": row["nurse_basis"], "request_id": uuid4().hex}
        for _ in range(2):
            assert send(terminal, "/api/terminal/reassign", args).is_success
        updated = nurse.get("/api/visits", headers={"If-None-Match": snapshots[1].headers["etag"]})
        assert updated.status_code == 200
        assert visit not in {row["id"] for row in updated.json()["visits"]}
        incoming = backup.get("/api/visits").json()["visits"]
        assert [(row["id"], row["queue_lane"], row["unread_checkins"]) for row in incoming] == [(visit, "priority", 1)]
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins").fetchone()[0] == 44
            assert db.execute("SELECT count(*) FROM followup_staff_transfers").fetchone()[0] == 1


def test_staff_peak_views_page_and_search_all_cases(burst, browser):
    store, staff, sessions, visits, unavailable = burst
    with live_url(store.path, "--pilot") as address, ExitStack() as contexts:
        def open_desk(role, width):
            context = contexts.enter_context(browser.new_context(viewport={"width": width, "height": 825}))
            page = context.new_page()
            page.goto(address + "/preparation")
            page.get_by_label("访问码", exact=True).fill(staff[role][1])
            page.get_by_role("button", name="进入工作区", exact=True).click()
            return page

        doctor, nurse, terminal = (open_desk(role, width)
                                   for role, width in (("doctor", 390), ("nurse", 360), ("terminal", 1200)))
        for page, role, total in ((doctor, "doctor", 48), (nurse, "nurse", 49), (terminal, "terminal", 49)):
            queue = page.get_by_role("region", name="随访运营" if role == "terminal" else "患者队列")
            cards = queue.locator("ol > li.care-message" if role == "terminal" else ".pilot-visit-button")
            found = set()
            for count in (20, 20, total - 40):
                expect(cards).to_have_count(count)
                keys = cards.evaluate_all("""rows => rows.map(row => row.querySelector('strong[id]')?.id
                    || row.childNodes[0].textContent)""")
                assert len(set(keys)) == count and not found.intersection(keys)
                found.update(keys)
                next_page = queue.get_by_role("button", name="下一页", exact=True)
                if count < 20:
                    expect(next_page).to_be_disabled()
                else:
                    next_page.click()
            assert len(found) == total
            query = visits[-1][0][:12].upper() if role == "terminal" else "合成随访患者47"
            page.get_by_role("searchbox").fill(query)
            page.get_by_role("button", name="查找", exact=True).click()
            expect(cards).to_have_count(1)
            expect(cards.first).to_contain_text(query)
            page.get_by_role("button", name="清除查找", exact=True).click()

        nurse.get_by_role("button", name="优先处理 · 16 例", exact=True).click()
        expect(nurse.get_by_role("region", name="患者队列").locator(".pilot-visit-button")).to_have_count(16)
        nurse.get_by_role("button", name="暂无待办 · 28 例", exact=True).click()
        visit, patient = visits[-1]
        store.record_checkin(patient, visit, 1, "worse", "高峰期间新增的合成近况", uuid4().hex)
        expect(nurse.get_by_text("筛选外有新待办。", exact=True)).to_be_visible(timeout=12000)
        nurse.get_by_role("button", name="查看筛选外待办").click()
        expect(nurse.get_by_role("button", name="优先处理 · 17 例", exact=True)).to_be_visible()
        nurse.get_by_role("button", name="优先处理 · 17 例", exact=True).click()
        expect(nurse.get_by_role("button", name="合成随访患者47", exact=False)).to_be_visible()
        doctor.get_by_role("button", name="常规待办 · 24 例", exact=True).click()
        pagination = doctor.get_by_role("navigation", name="随访分页")
        expect(pagination).to_contain_text("共 24 例")
        pagination.get_by_role("button", name="下一页").click()
        page_two = doctor.get_by_role("region", name="患者队列").locator(".pilot-visit-button")
        retained = page_two.all_text_contents()
        assert len(retained) == 4
        first = store.overview(sessions["doctor"])["visits"][0]
        doctor.bring_to_front()
        store.reply_checkin(sessions["doctor"], first["id"], first["doctor_work"]["report"]["id"], "合成已签复核")
        expect(pagination.get_by_text("有更新，当前翻页顺序已保留。", exact=False)).to_be_visible(timeout=12000)
        assert page_two.all_text_contents() == retained
        doctor.get_by_role("button", name="立即更新").click()
        expect(pagination).to_contain_text("共 23 例")
        expect(page_two).to_have_count(3)
        terminal.get_by_label("按负责医生查看").select_option(staff["departed"][0])
        expect(terminal.get_by_role("region", name="随访运营").get_by_role("listitem")).to_have_count(1)
        expect(terminal.get_by_text(unavailable[:12].upper(), exact=False)).to_be_visible()
        terminal.bring_to_front()
        visit, patient = visits[-2]
        store.record_checkin(patient, visit, 1, "same", "另一名医生所负责患者的合成近况", uuid4().hex)
        expect(terminal.get_by_text("筛选外有新待办。", exact=True)).to_be_visible(timeout=12000)
        queue = terminal.get_by_role("region", name="随访运营")
        queue.get_by_text("交接给另一位医生", exact=True).click()
        queue.get_by_label("接手医生").select_option(staff["doctor"][0])
        queue.get_by_role("button", name="确认交接医生").click()
        receipt = queue.locator("#verified-terminal-handoff")
        expect(receipt).to_be_focused()
        expect(receipt).to_contain_text("当前负责医生是 合成主诊医生")
        expect(queue.get_by_role("listitem")).to_have_count(0)


def test_busy_writer_returns_retryable_receipt_and_keeps_same_submission(tmp_path, monkeypatch):
    store = PilotStore(tmp_path / "busy.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    visit = publish(store, store.login(doctor_key), nurse_id, "合成患者")
    invite = store.release_invitation(store.login(nurse_key), visit, 1, uuid4().hex)
    app = create_pilot_app(store.path, origin=ORIGIN)
    normal = PilotStore.tx

    @contextmanager
    def quick_tx(self, *, write=False, timeout=0.01):
        with normal(self, write=write, timeout=timeout) as db:
            yield db

    with TestClient(app, base_url=ORIGIN, raise_server_exceptions=False) as patient:
        assert send(patient, "/api/invite", {"code": invite}).is_success
        monkeypatch.setattr(PilotStore, "tx", quick_tx)
        path = "/api/visits/" + visit + "/checkins"
        payload = {"revision": "1", "trend": "same", "body": "合成近况", "request_id": uuid4().hex}
        with normal(store, write=True):
            busy = send(patient, path, payload)
        assert busy.status_code == 503 and busy.json()["code"] == "storage_busy"
        assert busy.headers["retry-after"] == "1"
        saved, replay = send(patient, path, payload), send(patient, path, payload)
        assert saved.status_code == replay.status_code == 201 and saved.json() == replay.json()
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins").fetchone()[0] == 1
