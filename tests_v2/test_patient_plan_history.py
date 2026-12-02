from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

import httpx
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import live_url, voice_browser_server
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, hospital_bundle, send

from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day


def plan(offset, **fields):
    return {"kind": "check-appointment", "label": "合成既往日期随访", "instruction": "合成准备事项。",
            "provenance": "合成签发说明占位", "contact": "合成随访电话",
            "appointment": (local_day() + timedelta(days=offset)).isoformat(), **fields}


def staff(store):
    doctor_id, doctor_code = store.issue_staff("合成签发医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成随访护士", "nurse")
    return doctor_id, nurse_id, store.login(doctor_code), store.login(nurse_code)


def test_phone_reads_only_the_prior_version_it_was_shown(tmp_path, browser):
    store = PilotStore(tmp_path / "synthetic-plan-history.sqlite")
    _, nurse_id, doctor, nurse = staff(store)
    never_invited, original, not_opened, current = [plan(offset) for offset in (3, 5, 7, 9)]
    visit = store.publish(doctor, never_invited, uuid4().hex, nurse=nurse_id)["id"]
    store.replace(doctor, visit, 1, False, original)
    invite = store.release_invitation(nurse, visit, 2, uuid4().hex)
    path = "/api/visits/" + visit
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 160}, has_touch=True, device_scale_factor=2) as device,
    ):
        phone = device.new_page()
        phone.goto(address + "/preparation#invite=" + invite)
        date = phone.locator('[data-appointment="day"] time')
        expect(date).to_have_attribute("datetime", original["appointment"])
        expect(date).not_to_be_in_viewport()
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_plan_displays").fetchone()[0] == 0
        with phone.expect_response(lambda response: response.url.endswith("/plan-history")
                                   and response.request.method == "POST") as first:
            date.scroll_into_view_if_needed()
        assert first.value.status == 204
        phone.set_viewport_size({"width": 320, "height": 680})
        assert first.value.request.post_data_json.keys() == {"revision", "proof"}
        original_slot = phone.get_by_role("region", name="本次复诊安排", exact=True)
        expect(original_slot.locator('[data-appointment="day"] time')).to_have_attribute("datetime", original["appointment"])
        expect(original_slot.locator('[data-appointment="time"]')).to_have_text("待核对")
        expect(original_slot.locator('[data-appointment="place"]')).to_have_text("待核对")

        with store.tx() as db:
            signed_at = db.execute("SELECT published_at FROM plans WHERE visit_id=? AND revision=2", (visit,)).fetchone()[0]
        endpoint = address + path + "/plan-history"
        retry = device.request.post(endpoint, data=first.value.request.post_data_json, headers={"Origin": address})
        assert retry.status == 204
        opener = phone.get_by_role("button", name="查看此前签发的日期", exact=True)
        opener.tap()
        history = phone.locator("#patient-plan-history")
        heading = history.get_by_role("heading", name="此前显示的复诊日期")
        expect(heading).to_be_focused()
        expect(history.get_by_role("status")).to_have_text("这个入口暂无可核对的既往日期记录。")
        history.get_by_role("button", name="返回本次复诊", exact=True).tap()
        expect(original_slot.get_by_role("heading")).to_be_focused()

        store.replace(doctor, visit, 2, False, not_opened)
        store.replace(doctor, visit, 3, False, current)
        stale = device.request.post(endpoint, data=first.value.request.post_data_json, headers={"Origin": address})
        assert stale.status == 204
        phone.get_by_role("button", name="更新计划", exact=True).tap()
        expect(original_slot.locator('[data-appointment="day"] time')).to_have_attribute("datetime", current["appointment"])
        assert phone.evaluate("document.documentElement.scrollWidth === innerWidth")

        phone.evaluate("""() => {
          const connection = window.fetch;
          window.fetch = (url, options) => {
            if (!url.endsWith("/plan-history?revision=4")) return connection(url, options);
            window.fetch = connection;
            return Promise.resolve(new Response("{}", {status: 503}));
          };
        }""")
        opener.tap()
        expect(history.get_by_role("status")).to_contain_text("暂时读不到既往日期")
        history.get_by_role("button", name="返回本次复诊").tap()
        expect(original_slot.get_by_role("heading")).to_be_focused()

        with phone.expect_response("**/plan-history?revision=4") as loaded:
            opener.tap()
        assert loaded.value.json() == {
            "entries": [{"revision": 2, "appointment": original["appointment"], "published_at": signed_at, "source": "manual"}],
        }
        expect(heading).to_be_focused()
        expect(history.get_by_role("listitem")).to_have_count(1)
        expect(history.locator(f"time[datetime='{original['appointment']}']")).to_have_text(original["appointment"])
        expect(history.locator(f"time[datetime='{signed_at}']")).to_be_visible()
        expect(history).to_contain_text("原随访计划第 2 版")
        expect(history).to_contain_text("签发时间（上海时间）")
        expect(history).to_contain_text("本地录入")
        expect(history).to_contain_text("出行前请核对本次复诊安排")
        for forbidden in ("到诊地点", "报到时间", "已取消", original["provenance"], not_opened["appointment"],
                          never_invited["appointment"], current["appointment"]):
            expect(history).not_to_contain_text(forbidden)
        history.get_by_role("button", name="返回本次复诊", exact=True).tap()
        expect(original_slot.get_by_role("heading")).to_be_focused()
        expect(history.get_by_role("listitem")).to_have_count(0)
        with store.tx() as db:
            assert db.execute(
                "SELECT count(*) FROM followup_plan_displays WHERE visit_id=? AND revision=2", (visit,),
            ).fetchone()[0] == 1


def test_hospital_projection_issues_receipts_only_when_date_is_available(tmp_path):
    store = PilotStore(tmp_path / "synthetic-his-plan-history.sqlite")
    doctor_id, nurse_id, doctor, nurse = staff(store)
    first, visible, current = [plan(offset) for offset in (3, 5, 7)]
    live_day = first["appointment"]
    replies = 0

    def upstream(*_args):
        nonlocal replies
        replies += 1
        return 200, hospital_bundle(live_day)

    with stub_api(upstream) as origin:
        reader = HospitalReader(origin)
        authority = read_visit(reader, "TEST-A")
        for actor in (doctor_id, nurse_id):
            store.set_hospital_scope(actor, authority["namespace"], "TEST-A", first["label"])
        visit = store.publish(doctor, first, uuid4().hex, authority, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=reader)
        path = "/api/visits/" + visit
        endpoint = path + "/plan-history"
        with TestClient(app, base_url=ORIGIN) as patient:
            assert send(patient, "/api/invite", {"code": invite}).is_success
            live_day = visible["appointment"]
            opening = patient.get(path, headers={"X-Continu-View": "patient-opening"}).json()
            assert opening["appointment_status"] == "checking" and "plan_display_proof" not in opening
            changed = patient.get(path + "/appointment?revision=1").json()
            assert changed["appointment_status"] == "changed" and "verified_plan" not in changed
            assert send(patient, endpoint, {"revision": "1", "proof": "0" * 64}).status_code == 409

            store.replace(doctor, visit, 1, False, visible, read_visit(reader, "TEST-A"))
            response = patient.get(path + "/appointment?revision=2")
            verified = response.json()["verified_plan"]
            assert verified["slot"]["day"] == visible["appointment"]
            read_count = replies
            receipt = send(patient, endpoint, {"revision": "2", "proof": verified["plan_display_proof"]})
            assert receipt.status_code == 204 and replies == read_count

            live_day = current["appointment"]
            store.replace(doctor, visit, 2, False, current, read_visit(reader, "TEST-A"))
            history = patient.get(endpoint, params={"revision": 3})
            assert history.is_success and history.headers["Cache-Control"] == "no-store"
            assert len(history.json()["entries"]) == 1
            entry = history.json()["entries"][0]
            assert entry.keys() == {"revision", "appointment", "published_at", "source"}
            assert entry["revision"] == 2
            assert entry["appointment"] == visible["appointment"] and entry["source"] == "hospital"
            store.set_hospital_scope(nurse_id, authority["namespace"], "TEST-A", "")
            hidden = patient.get(endpoint, params={"revision": 3})
            assert hidden.is_success and hidden.json() == {"entries": []}


def test_reissued_invitation_and_stopped_backup_do_not_expose_prior_dates(tmp_path):
    source = PilotStore(tmp_path / "source.sqlite")
    _, nurse_id, doctor, nurse = staff(source)
    terminal_id, _ = source.issue_staff("合成终端", "terminal")
    initial, current = plan(4), plan(6)
    visit = source.publish(doctor, initial, uuid4().hex, nurse=nurse_id)["id"]
    # Even before sharing the current invitation there may be a stored signed revision.
    first_invite = source.release_invitation(nurse, visit, 1, uuid4().hex)
    app = create_pilot_app(source.path, origin=ORIGIN)
    path = "/api/visits/" + visit
    endpoint = path + "/plan-history"
    with TestClient(app, base_url=ORIGIN) as patient, TestClient(app, base_url=ORIGIN) as different_session:
        assert send(patient, "/api/invite", {"code": first_invite}).is_success
        proof = patient.get(path, headers={"X-Continu-View": "patient-current-plan"}).json()["plan_display_proof"]
        assert send(different_session, "/api/invite", {"code": first_invite}).is_success
        assert send(different_session, endpoint, {"revision": "1", "proof": proof}).status_code == 409
        # Another process reopening the working database accepts the same server-issued proof.
        with live_url(source.path, "--pilot") as restarted:
            receipt = httpx.post(
                restarted + endpoint, json={"revision": "1", "proof": proof},
                headers={"Origin": restarted}, cookies=dict(patient.cookies),
            )
            assert receipt.status_code == 204
        source.replace(doctor, visit, 1, False, current)
        assert patient.get(endpoint, params={"revision": 2}).json()["entries"]
        other_visit = source.publish(doctor, initial, uuid4().hex, nurse=nurse_id)["id"]
        assert patient.get("/api/visits/" + other_visit + "/plan-history", params={"revision": 1}).status_code == 404
        source.withdraw(doctor, visit, 2)
        assert patient.get(endpoint, params={"revision": 2}).status_code == 409
        assert "plan_display_proof" not in patient.get(path, headers={"X-Continu-View": "patient-current-plan"}).json()

        source.replace(doctor, visit, 2, True, plan(8))
        assert patient.get(endpoint, params={"revision": 3}).json()["entries"]
        display_view = {"X-Continu-View": "patient-current-plan"}
        for _ in range(2):
            proof = patient.get(path, headers=display_view).json()["plan_display_proof"]
            assert send(patient, endpoint, {"revision": "3", "proof": proof}).status_code == 204
            current_invite = source.release_invitation(nurse, visit, 3, uuid4().hex)
            assert patient.get(endpoint, params={"revision": 3}).status_code == 401
            assert send(patient, "/api/invite", {"code": current_invite}).is_success
            assert send(patient, endpoint, {"revision": "3", "proof": proof}).status_code == 409
            assert patient.get(endpoint, params={"revision": 3}).json() == {"entries": []}
            with source.tx() as db:
                assert db.execute("SELECT count(*) FROM followup_plan_displays WHERE visit_id=?", (visit,)).fetchone()[0] == 0
        proof = patient.get(path, headers=display_view).json()["plan_display_proof"]
        assert send(patient, endpoint, {"revision": "3", "proof": proof}).status_code == 204
        with source.tx() as db:
            original_seed = sha256(db.execute("SELECT secret FROM followup_plan_display_seed").fetchone()[0]).digest()
        backup = tmp_path / "backup.sqlite"
        source.backup(backup)
        archived = PilotStore(backup)
        with archived.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_plan_displays WHERE visit_id=?", (visit,)).fetchone()[0] == 0
            restored_seed = sha256(db.execute("SELECT secret FROM followup_plan_display_seed").fetchone()[0]).digest()
        assert original_seed != restored_seed
        recovered_app = create_pilot_app(backup, origin=ORIGIN)
        with TestClient(recovered_app, base_url=ORIGIN) as recovered_patient:
            assert send(recovered_patient, "/api/invite", {"code": current_invite}).status_code == 401
            assert recovered_patient.get(endpoint, params={"revision": 3}).status_code == 401
            archived_terminal = archived.login(archived.rotate_coordinator(terminal_id))
            terminal_case = next(row for row in archived.terminal_status(archived_terminal)["visits"] if row["id"] == visit)
            archived.review_recovery(archived_terminal, visit, terminal_case["recovery"]["basis"], "resume", uuid4().hex)
            with archived.tx() as db:
                recovered_doctor_id = db.execute("SELECT coordinator_id FROM visits WHERE id=?", (visit,)).fetchone()[0]
            restored_doctor = archived.login(archived.rotate_coordinator(recovered_doctor_id))
            restored_nurse = archived.login(archived.rotate_coordinator(nurse_id))
            state = archived.detail(restored_doctor, visit)
            archived.replace(restored_doctor, visit, 3, True, plan(10), recovery_basis=state["recovery"]["basis"])
            invite = archived.release_invitation(restored_nurse, visit, 4, uuid4().hex)
            assert send(recovered_patient, "/api/invite", {"code": invite}).is_success
            assert recovered_patient.get(endpoint, params={"revision": 4}).json() == {"entries": []}


def test_legacy_plan_uses_receipts_instead_of_old_audits_and_limits_history(tmp_path):
    store = PilotStore(tmp_path / "legacy-plan-history.sqlite")
    _, key = store.coordinator("合成随访协调员")
    coordinator = store.login(key)
    schedules = [plan(offset) for offset in range(3, 11)]
    issued = store.publish(coordinator, schedules[0], uuid4().hex)
    path = "/api/visits/" + issued["id"]
    endpoint = path + "/plan-history"
    app = create_pilot_app(store.path, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as patient:
        assert send(patient, "/api/invite", {"code": issued["access_code"]}).is_success
        # Older app clients may have an opened_plan audit but no display receipt.
        assert "plan_display_proof" not in patient.get(path).json()
        store.replace(coordinator, issued["id"], 1, False, schedules[1])
        assert patient.get(endpoint, params={"revision": 2}).json() == {"entries": []}
        for revision in range(2, 8):
            state = patient.get(path, headers={"X-Continu-View": "patient-current-plan"}).json()
            assert send(patient, endpoint, {"revision": str(revision), "proof": state["plan_display_proof"]}).is_success
            store.replace(coordinator, issued["id"], revision, False, schedules[revision])
        entries = patient.get(endpoint, params={"revision": 8}).json()["entries"]
        assert [entry["appointment"] for entry in entries] == [fields["appointment"] for fields in schedules[6:1:-1]]
        renewed = store.reissue(coordinator, issued["id"])
        assert send(patient, "/api/invite", {"code": renewed}).is_success
        assert patient.get(endpoint, params={"revision": 8}).json() == {"entries": []}
