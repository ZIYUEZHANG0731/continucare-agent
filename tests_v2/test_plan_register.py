from datetime import timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_team import reassign
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, hospital_bundle, send

from continucare_v2.discharge import hospital_namespace, read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day

ROUTE = "/api/team/plan-register"


@pytest.fixture
def desk(tmp_path):
    store = PilotStore(tmp_path / "synthetic-register.sqlite")
    staff = {role: store.issue_staff("合成" + role, role) for role in ("terminal", "doctor", "nurse")}
    doctor = store.login(staff["doctor"][1])
    fields = {
        "kind": "check-appointment",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
        "label": "合成隐私患者",
        "instruction": "合成医嘱原文禁止返回",
        "provenance": "合成原件签名",
        "contact": "010-55550127",
    }
    return store, staff, doctor, fields


def login(client, key):
    assert send(client, "/api/login", {"code": key}).is_success


def test_registry_pagination_and_staff_access_after_handoff_and_withdrawal(desk):
    store, staff, doctor, fields = desk
    visit = store.publish(doctor, fields, uuid4().hex, nurse=staff["nurse"][0])["id"]
    for revision in range(1, 13):
        store.replace(doctor, visit, revision, False, fields)
    app = create_pilot_app(store.path, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as nurse, TestClient(app, base_url=ORIGIN) as terminal:

        def read(client, **params):
            return client.get(ROUTE, params={"number": visit[:12].upper(), **params})

        assert read(nurse).status_code == 401
        login(nurse, staff["nurse"][1])
        login(terminal, staff["terminal"][1])
        first = read(nurse)
        assert first.is_success and first.headers["cache-control"] == "no-store"
        head = first.json()
        assert [x["revision"] for x in head["entries"]] == list(range(13, 3, -1))
        assert head["next_before"] == 4
        assert set(head["entries"][0]) == {"revision", "published_at", "appointment", "source"}
        assert all(
            v not in first.text
            for v in (fields["label"], fields["contact"], fields["instruction"], fields["provenance"])
        )
        store.replace(doctor, visit, 13, False, fields)
        remaining = read(nurse, before=4).json()
        assert remaining["latest_revision"] == 14
        assert [x["revision"] for x in remaining["entries"]] == [3, 2, 1] and remaining["next_before"] is None
        assert read(nurse, source="hospital").json()["entries"] == []
        assert read(nurse, source="other").status_code == 400
        assert read(nurse, before="0").status_code == 400
        assert read(nurse, before="9999999999999999999").status_code == 400
        assert read(nurse, number=visit[:6]).status_code == 400
        new_id, new_key = store.issue_staff("新合成护士", "nurse")
        assert reassign(terminal, visit, "nurse", new_id).is_success
        assert read(nurse, before=4).status_code == 404
        login(nurse, new_key)
        store.withdraw(doctor, visit, 14)
        assert read(nurse).json()["withdrawn"] and read(terminal).json()["withdrawn"]
        store.revoke(new_id)
        assert read(nurse, before=4).status_code == 401


def test_registry_disambiguates_only_visible_numbers_and_filters_each_revision(desk):
    store, staff, doctor, fields = desk
    common = "abcdef123456"
    outer_id = common + "1" * 20
    inner_id = common + "2" * 20
    with stub_api(lambda *_: (200, hospital_bundle(fields["appointment"]))) as origin:
        reader = HospitalReader(origin)
        ns = hospital_namespace(origin)
        authority = read_visit(reader, "TEST-A")
        for role in ("doctor", "nurse"):
            store.set_hospital_scope(staff[role][0], ns, "TEST-A", "合成隐私患者")
        with patch("continucare_v2.pilot_store.uuid4", side_effect=[uuid4(), UUID(hex=outer_id)]):
            store.publish(doctor, fields, uuid4().hex, nurse=staff["nurse"][0])
        with patch("continucare_v2.pilot_store.uuid4", side_effect=[uuid4(), UUID(hex=inner_id)]):
            store.publish(doctor, fields, uuid4().hex, authority, nurse=staff["nurse"][0])
        store.replace(doctor, outer_id, 1, False, fields)
        # Imported older hospital revision with a roster separate from today's manual plan.
        with store.tx(write=True) as db:
            db.execute("INSERT INTO hospital_plan_sources VALUES (?,?,?,?,?)", (outer_id, 1, ns, "TEST-B", "{}"))
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=reader)
        with TestClient(app, base_url=ORIGIN) as client:

            def read(number, source="all"):
                return client.get(ROUTE, params={"number": number, "source": source})

            login(client, staff["terminal"][1])
            assert read(common).status_code == 409
            historical = read(outer_id).json()["entries"]
            assert [(r["revision"], r["source"]) for r in historical] == [(2, "manual"), (1, "hospital")]
            assert "TEST-B" not in str(historical)
            login(client, staff["nurse"][1])
            assert read(common).status_code == 409
            assert read(outer_id, "hospital").json()["entries"] == []
            store.set_hospital_scope(staff["nurse"][0], ns, "TEST-B", "合成历史授权")
            assert [r["revision"] for r in read(outer_id, "hospital").json()["entries"]] == [1]
            store.set_hospital_scope(staff["nurse"][0], ns, "TEST-A", "")
            assert read(common).json()["visit"] == outer_id
            assert read(inner_id).status_code == 404
        other = create_pilot_app(store.path, origin=ORIGIN, hospital=HospitalReader("http://127.0.0.1:19877"))
        with TestClient(other, base_url=ORIGIN) as terminal:
            login(terminal, staff["terminal"][1])
            assert terminal.get(ROUTE, params={"number": inner_id}).status_code == 404
            assert terminal.get(ROUTE, params={"number": common, "source": "hospital"}).json()["entries"] == []


def test_register_excludes_patient_and_legacy_records_and_marks_a_stopped_backup(desk, tmp_path):
    store, staff, doctor, fields = desk
    visit = store.publish(doctor, fields, uuid4().hex, nurse=staff["nurse"][0])["id"]
    invitation = store.release_invitation(store.login(staff["nurse"][1]), visit, 1, uuid4().hex)
    _, legacy_key = store.coordinator("合成旧协调员")
    legacy_case = store.publish(store.login(legacy_key), fields, uuid4().hex)["id"]
    with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as client:
        login(client, staff["doctor"][1])
        assert client.get(ROUTE, params={"number": visit}).is_success
        assert send(client, "/api/invite", {"code": invitation}).is_success
        assert client.get(ROUTE, params={"number": visit}).status_code == 403
        login(client, legacy_key)
        assert client.get(ROUTE, params={"number": legacy_case}).status_code == 403
        login(client, staff["terminal"][1])
        assert client.get(ROUTE, params={"number": legacy_case}).status_code == 404
    backup = tmp_path / "synthetic-backup.sqlite"
    store.backup(backup)
    recovered = PilotStore(backup)
    _, terminal_key = recovered.issue_staff("合成恢复终端", "terminal")
    with TestClient(create_pilot_app(backup, origin=ORIGIN), base_url=ORIGIN) as client:
        login(client, terminal_key)
        row = client.get(ROUTE, params={"number": visit}).json()
        assert row["backup_stopped"] and row["withdrawn"] and row["entries"][0]["revision"] == 1


def test_plan_register_on_nurse_and_terminal_desks(desk, browser):
    store, staff, doctor, fields = desk
    visit = store.publish(doctor, fields, uuid4().hex, nurse=staff["nurse"][0])["id"]
    store.replace(doctor, visit, 1, False, fields)
    store.withdraw(doctor, visit, 2)
    with voice_browser_server(store.path, None) as origin:
        for role in ("nurse", "terminal"):
            with browser.new_context(viewport={"width": 390, "height": 810}) as ctx:
                page = ctx.new_page()
                page.goto(origin + "/preparation")
                page.get_by_label("访问码", exact=True).fill(staff[role][1])
                page.get_by_role("button", name="进入工作区", exact=True).click()
                panel = page.locator("details").filter(has=page.locator("summary", has_text="计划签发登记"))
                panel.locator("summary").click()
                panel.get_by_label("随访编号（12 位或完整编号）").fill(visit[:12].upper())
                panel.get_by_role("button", name="查询签发记录").click()
                expect(panel.get_by_text("第 1 版 · 本地录入", exact=True)).to_be_visible()
                expect(panel.get_by_text("最新签发为第 2 版 · 计划已撤下")).to_be_visible()
                panel.get_by_label("签发来源").select_option("hospital")
                expect(panel.get_by_text("第 1 版 · 本地录入", exact=True)).to_have_count(0)
                panel.get_by_role("button", name="查询签发记录").click()
                expect(panel.get_by_text("所选来源没有可查看的签发记录。")).to_be_visible()
                panel.locator("summary").click()
                expect(panel.get_by_text("所选来源没有可查看的签发记录。")).to_have_count(0)


def test_register_removes_displayed_history_on_nurse_transfer(desk, browser):
    store, staff, doctor, fields = desk
    visit = store.publish(doctor, fields, uuid4().hex, nurse=staff["nurse"][0])["id"]
    new_id, _ = store.issue_staff("下一班合成护士", "nurse")
    with voice_browser_server(store.path, None) as origin, browser.new_context() as ctx:
        page = ctx.new_page()
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(staff["nurse"][1])
        page.get_by_role("button", name="进入工作区", exact=True).click()
        panel = page.locator("details").filter(has=page.locator("summary", has_text="计划签发登记"))
        panel.locator("summary").click()
        panel.get_by_label("随访编号（12 位或完整编号）").fill(visit[:12])
        panel.get_by_role("button", name="查询签发记录").click()
        old_row = panel.get_by_text("第 1 版 · 本地录入", exact=True)
        expect(old_row).to_be_visible()
        with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as terminal:
            login(terminal, staff["terminal"][1])
            assert reassign(terminal, visit, "nurse", new_id).is_success
        expect(panel.get_by_text("随访归属或院内名册有更新，请重新查询。")).to_be_visible(timeout=10000)
        expect(old_row).to_have_count(0)
        with page.expect_response(lambda res: ROUTE in res.url) as response:
            panel.get_by_role("button", name="查询签发记录").click()
        assert response.value.status == 404
