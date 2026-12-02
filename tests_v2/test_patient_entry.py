import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from datetime import timedelta
from threading import Thread
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared scenario clock
from uvicorn import Config, Server

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError


def team_case(store, starts, scheduler=None, schedule=None):
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "验收用随访",
        "instruction": "这是一份合成安排。", "contact": "010-55550123", "provenance": "合成安排",
        "appointment": (starts + timedelta(days=7)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    if scheduler:
        scheduler.sign(doctor, visit, schedule)
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    with store.tx() as db:
        patient = db.execute("SELECT patient_id FROM visits WHERE id=?", (visit,)).fetchone()[0]
    return visit, patient, invitation, nurse, nurse_key, doctor_id


@pytest.mark.parametrize("recovery", ["button", "reload", "changed-account"])
def test_redeemed_invite_recovers_without_reusing_code_or_another_patient(browser, cadence, monkeypatch, recovery):
    _, _, scheduler = cadence
    store = scheduler.store
    _, primary, invite, _, _, _ = team_case(store, local_day())
    _, _, other_invite, _, _, _ = team_case(store, local_day())
    blocked = True
    original = PilotStore.overview

    def overview(self, token):
        if self.session_account(token) == primary and blocked:
            raise WorkflowError(503, "合成首次工作区读取中断")
        return original(self, token)

    monkeypatch.setattr(PilotStore, "overview", overview)
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 568}, is_mobile=True, has_touch=True,
    ) as phone:
        page = phone.new_page()
        admissions = []
        page.on("request", lambda request: admissions.append(request.url)
                if request.url.endswith("/api/invite") else None)
        with page.expect_response("**/api/invite") as admitted:
            page.goto(origin + "/preparation#invite=" + invite)
        assert admitted.value.ok
        heading = page.get_by_role("heading", name="打开我的随访", exact=True)
        retry = page.get_by_role("button", name="重新读取随访", exact=True)
        expect(heading).to_be_focused()
        expect(page.get_by_text("医院入口已验证", exact=False)).to_be_visible()
        assert page.url == origin + "/preparation"
        if recovery == "reload":
            page.reload()
            expect(retry).to_be_enabled()
            expect(heading).to_be_focused()
        if recovery == "changed-account":
            assert phone.request.post(origin + "/api/invite", data={"code": other_invite},
                                      headers={"Origin": origin}).ok
            with page.expect_response("**/api/visits") as rejected:
                retry.click()
            assert rejected.value.status == 401
            expect(page.get_by_text("当前登录已变更", exact=False)).to_be_visible()
            expect(page.get_by_role("heading", name="验收用随访", exact=True)).to_have_count(0)
        else:
            retry.click()
            expect(retry).to_be_enabled()
            expect(heading).to_be_focused()
            blocked = False
            retry.click()
            expect(page.get_by_role("heading", name="验收用随访", exact=True)).to_be_focused()
        assert len(admissions) == 1
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


def test_patient_retries_when_both_initial_followup_reads_are_unavailable(browser, cadence, monkeypatch):
    _, _, scheduler = cadence
    store = scheduler.store
    visit, _, invite, _, _, _ = team_case(store, local_day())
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    blocked = False
    original_checkins = PilotStore.checkins
    original_cadence = FollowupCadence.status

    def read_checkins(self, token, identifier, **kwargs):
        if identifier == visit and blocked:
            raise WorkflowError(503, "合成临时中断")
        return original_checkins(self, token, identifier, **kwargs)

    def read_cadence(self, token, identifier, *args, **kwargs):
        if identifier == visit and blocked:
            raise WorkflowError(503, "合成备用随访读取中断")
        return original_cadence(self, token, identifier, *args, **kwargs)

    monkeypatch.setattr(PilotStore, "checkins", read_checkins)
    monkeypatch.setattr(FollowupCadence, "status", read_cadence)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 568}, is_mobile=True, has_touch=True) as phone,
        browser.new_context() as office,
    ):
        page = phone.new_page()
        opening = address + "/preparation"
        patient_heading = page.get_by_role("heading", name="打开我的随访", exact=True)
        retry = page.get_by_role("button", name="重新读取随访", exact=True)
        visit_heading = page.get_by_role("heading", name="验收用随访", exact=True)
        for attempt in ("invite", "refresh"):
            blocked = True
            if attempt == "invite":
                page.goto(opening + "#invite=" + invite)
            else:
                page.reload()
            expect(patient_heading).to_be_visible()
            expect(patient_heading).to_be_focused()
            expect(retry).to_be_visible()
            expect(page.get_by_role("heading", name="为患者安排复诊")).to_have_count(0)
            expect(page.get_by_role("heading", name="待处理随访")).to_have_count(0)
            assert not page.url.endswith("#invite=" + invite)
            if attempt == "invite":
                desk = office.new_page()
                desk.goto(address + "/preparation")
                desk.get_by_label("访问码", exact=True).fill(terminal_key)
                desk.get_by_role("button", name="进入工作区", exact=True).click()
                expect(desk.get_by_text("已收到患者端打开请求", exact=True)).to_be_visible()
                expect(visit_heading).to_have_count(0)
            blocked = False
            retry.click()
            expect(visit_heading).to_be_focused()
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


def test_expired_session_can_reopen_current_hospital_invitation_after_a_disconnect(browser, cadence):
    schedule, move, scheduler = cadence
    store = scheduler.store
    visit, patient, invite, _, nurse_key, _ = team_case(store, local_day(), scheduler, schedule)
    move(0, 9, 30)
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 320, "height": 568}, is_mobile=True, has_touch=True, locale="zh-CN",
    ) as phone:
        page = phone.new_page()
        opening = address + "/preparation"
        reminder = opening + "?entry=check-in"
        hospital_message = opening + "#invite=" + invite
        page.goto(hospital_message)
        expect(page.get_by_role("heading", name="验收用随访")).to_be_visible()
        with store.tx(write=True) as db:
            db.execute("UPDATE account_sessions SET expires=0 WHERE account_id=?", (patient,))
        move(1, 9, 30)
        page.goto(reminder)
        expect(page.get_by_role("heading", name="查看签到提醒")).to_be_focused()
        expect(page.get_by_text("找不到时", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="使用通行密钥")).to_have_count(0)
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_label("访问码", exact=True).press("Enter")
        expect(page.get_by_role("alert")).to_contain_text("访问码无效")
        expect(page.get_by_text("合成护士", exact=True)).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        capture(page, "patient-reminder-entry-on-narrow-phone", full_page=False)

        page.goto(hospital_message + "&wrong=1")  # A malformed fragment is known to have no invitation.
        expect(page.get_by_text("这份邀请已失效", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="重试打开医院邀请")).to_have_count(0)
        page.add_init_script("""(() => {
          const fetchLive = window.fetch;
          window.fetch = (url, options) => url === "/api/invite"
            ? Promise.reject(new TypeError("synthetic connection interruption"))
            : fetchLive(url, options);
          window.resumeSyntheticInvitation = () => { window.fetch = fetchLive; };
        })();""")
        from_message = opening + "?source=message"
        page.goto(from_message + "#invite=" + invite)
        expect(page.get_by_text("医院邀请暂时没能打开", exact=False)).to_be_visible()
        expect(page.get_by_text("验收用随访", exact=True)).to_have_count(0)
        assert page.url == from_message
        page.evaluate("window.resumeSyntheticInvitation()")
        with page.expect_response("**/api/invite") as recovered:
            page.get_by_role("button", name="重试打开医院邀请").click()
        assert recovered.value.status == 200
        expect(page.get_by_role("heading", name="今天怎么样？")).to_be_visible()
        page.goto(reminder + "&visit=" + visit)
        expect(page.get_by_role("heading", name="今天怎么样？")).to_be_focused()
        capture(page, "patient-reminder-lands-on-current-checkin", full_page=False)
        keeper = phone.new_page()
        keeper.goto(opening)
        expect(keeper.get_by_role("heading", name="验收用随访")).to_be_visible()
        page.evaluate("window.resumeSyntheticInvitation()")
        page.goto(opening + "#invite=" + "x" * 43)
        expect(page.get_by_text("这份邀请已失效", exact=False)).to_be_visible()
        expect(page.get_by_text("验收用随访", exact=True)).to_have_count(0)
        assert keeper.request.get(address + "/api/visits").json()["actor"]["id"] == patient


@pytest.mark.parametrize("existing_session", [False, True], ids=["new-device", "borrowed-device"])
@pytest.mark.parametrize("mode", ["invite", "bedside"])
def test_reloading_an_interrupted_hospital_invite_keeps_the_patient_entry(browser, cadence, existing_session, mode):
    schedule, move, scheduler = cadence
    store = scheduler.store
    visit, patient_id, invite, nurse, _, _ = team_case(store, local_day(), scheduler, schedule)
    _, other_patient, other_invite, _, _, _ = team_case(store, local_day())
    move(0, 9, 30)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    original = store.record_checkin(patient, visit, 1, "same", "前一天的合成记录。", uuid4().hex)
    move(1, 9, 30)
    assert scheduler.status(patient, visit)["today"]["stage"] == "due"
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 568}, is_mobile=True, has_touch=True,
    ) as phone:
        if existing_session:
            admitted = phone.request.post(origin + "/api/invite", data={"code": other_invite},
                                          headers={"Origin": origin})
            assert admitted.ok and admitted.json()["account"] == other_patient
        page = phone.new_page()
        opening = origin + "/preparation?source=message"
        patient_entry = page.get_by_role("heading", name="查看我的复诊安排", exact=True)
        gate = "**/api/invite" if mode == "invite" else "**/api/bedside-invite"
        opening_code = invite if mode == "invite" else "Q" * 43
        interruptions = []

        def interrupt(route):
            interruptions.append(route.request.url)
            route.abort("internetdisconnected")

        page.route(gate, interrupt)
        page.goto(opening + "#" + mode + "=" + opening_code)
        retry = "重试打开医院邀请" if mode == "invite" else "重试扫码入口"
        expect(page.get_by_role("button", name=retry, exact=True)).to_be_visible()
        page.reload()
        expect(patient_entry).to_be_focused(timeout=2_500)
        recovery = "请从医院发给你的消息重新打开随访邀请" if mode == "invite" else "请让护士重新显示床边二维码"
        expect(page.get_by_role("status").filter(has_text=recovery)).to_be_visible()
        expect(page.get_by_role("heading", name="验收用随访")).to_have_count(0)
        expect(page.get_by_text("输入随访协调员或站点管理员", exact=False)).to_have_count(0)
        assert page.url == opening and len(interruptions) == 1
        assert opening_code not in page.evaluate("JSON.stringify(history.state)")
        page.unroute(gate, interrupt)
        with page.expect_response("**/api/invite") as recovered:
            page.goto(opening + "#invite=" + invite)
        assert recovered.value.ok and recovered.value.json()["account"] == patient_id
        expect(page.get_by_role("heading", name="今天怎么样？")).to_be_visible(timeout=2_500)
        today = page.locator("#scheduled-checkin-form")
        today.locator("select").select_option("same")
        with page.expect_response("**/cadence/report") as reported:
            today.get_by_role("button", name="确认签到", exact=True).click()
        assert reported.value.ok
        assert {item["id"] for item in store.checkins(nurse, visit)["entries"]} == {original, reported.value.json()["id"]}
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


@contextmanager
def https_pilot(store, path, *, host="passkey.localhost", patient_passkeys=True, **options):
    if not shutil.which("openssl"):
        pytest.skip("TLS browser fixture requires the openssl executable")
    cert, key = path / "synthetic.crt", path / "synthetic.key"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=" + host, "-addext", "subjectAltName=DNS:" + host,
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"https://{host}:{listener.getsockname()[1]}"
        app = create_pilot_app(store.path, origin=address, patient_passkeys=patient_passkeys, **options)
        server = Server(Config(app, log_level="warning", ssl_certfile=cert, ssl_keyfile=key))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield address
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def test_passkey_real_browser_ceremony_on_the_next_reminder(browser, cadence, tmp_path):
    pytest.importorskip("webauthn")
    if browser.browser_type.name != "chromium":
        pytest.skip("The Chromium virtual platform authenticator provides an actual WebAuthn ceremony")
    schedule, move, scheduler = cadence
    store = scheduler.store
    visit, patient, invite, nurse, _, _ = team_case(store, local_day(), scheduler, schedule)
    move(0, 9, 30)
    with https_pilot(store, tmp_path) as address, browser.new_context(
        viewport={"width": 320, "height": 568}, has_touch=True, ignore_https_errors=True, locale="zh-CN",
    ) as phone:
        page = phone.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        devtools = phone.new_cdp_session(page)
        devtools.send("WebAuthn.enable")
        authenticator = devtools.send("WebAuthn.addVirtualAuthenticator", {"options": {
            "protocol": "ctap2", "transport": "internal", "hasResidentKey": True,
            "hasUserVerification": True, "isUserVerified": True, "automaticPresenceSimulation": True,
        }})["authenticatorId"]
        page.goto(address + "/preparation#invite=" + invite)
        expect(page.get_by_role("heading", name="验收用随访")).to_be_visible()
        page.get_by_text("下次如何进入", exact=True).click()
        with page.expect_response("**/passkeys/enroll/finish") as enrollment:
            page.get_by_role("button", name="设置通行密钥").click()
        assert enrollment.value.status == 200
        expect(page.get_by_text("已设置。下次验证后可以继续查看随访。")).to_be_focused()
        assert devtools.send("WebAuthn.getCredentials", {"authenticatorId": authenticator})["credentials"][0]["isResidentCredential"]
        with store.tx(write=True) as db:
            db.execute("UPDATE account_sessions SET expires=0 WHERE account_id=?", (patient,))
        move(1, 9, 30)
        reminder = address + "/preparation?entry=check-in"
        page.goto(reminder)
        expect(page.get_by_role("heading", name="查看签到提醒")).to_be_focused()
        expect(page.get_by_text("验收用随访")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        control = page.get_by_role("button", name="使用通行密钥")
        assert control.bounding_box()["height"] >= 44
        page.evaluate("""() => {
          const original = navigator.credentials.get.bind(navigator.credentials);
          navigator.credentials.get = options => {
            navigator.credentials.get = original;
            return Promise.reject(new DOMException("Synthetic cancellation", "NotAllowedError"));
          };
        }""")
        control.click()
        expect(page.get_by_role("status")).to_contain_text("没有完成验证")
        expect(control).to_be_focused()
        capture(page, "patient-passkey-cancellation-keeps-alternative", full_page=False)
        with page.expect_response("**/passkeys/enter/finish") as entered:
            control.click()
        assert entered.value.status == 200 and entered.value.json()["account"] == patient
        expect(page.get_by_role("heading", name="今天怎么样？")).to_be_focused()
        capture(page, "patient-passkey-return-to-today", full_page=False)
        replay = entered.value.request
        cookie = replay.all_headers()["cookie"]
        proof = replay.post_data_json
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM account_sessions WHERE account_id=? AND expires>0", (patient,)).fetchone()[0] == 1
        with sync_https_requests(store, address) as request:
            repeated = request.post("/api/passkeys/enter/finish", json=proof, headers={"Cookie": cookie, "Origin": address})
            assert repeated.status_code == 401

        restored = tmp_path / "restored.sqlite"
        store.backup(restored)
        with PilotStore(restored).tx() as db:
            assert db.execute("SELECT count(*) FROM patient_passkeys").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM passkey_challenges").fetchone()[0] == 0
        new_invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        assert new_invite
        page.goto(reminder)
        with page.expect_response("**/passkeys/enter/finish") as rejected:
            control.click()
        assert rejected.value.status == 401
        expect(page.get_by_role("alert")).to_contain_text("请重试，或打开医院最近发给你的随访邀请")
        assert not errors
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM account_sessions WHERE account_id=?", (patient,)).fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM patient_passkeys WHERE account_id=?", (patient,)).fetchone()[0] == 0


def sync_https_requests(store, address):
    return TestClient(create_pilot_app(store.path, origin=address, patient_passkeys=True), base_url=address)


def test_patient_passkey_eligibility_and_enrollment_scrubbing(tmp_path):
    pytest.importorskip("webauthn")
    store = PilotStore(tmp_path / "keys.sqlite")
    visit, patient, invite, nurse, nurse_key, _ = team_case(store, local_day())
    origin = "https://keys.example.test"
    with sync_https_requests(store, origin) as client:
        foreign_origin = "https://other.example.test"
        bases = {"Origin": origin}
        assert client.post("/api/passkeys/enter/options", json={}, headers={"Origin": foreign_origin}).status_code == 403
        login = client.post("/api/login", json={"code": nurse_key}, headers=bases)
        assert login.status_code == 200
        assert client.post("/api/passkeys/enroll/options", json={}, headers=bases).status_code == 403
        assert client.post("/api/passkeys/enter/options", json={}, headers=bases).status_code == 409
        assert client.post("/api/invite", json={"code": invite}, headers=bases).status_code == 200
        options = client.post("/api/passkeys/enroll/options", json={}, headers=bases)
        assert options.status_code == 200
        assert options.json()["user"]["displayName"] == "随访账户"
        assert "Secure" in options.headers["Set-Cookie"] and "HttpOnly" in options.headers["Set-Cookie"]
        assert store.release_invitation(nurse, visit, 1, uuid4().hex)
        assert client.post("/api/passkeys/enroll/finish", json={"credential": "{}"}, headers=bases).status_code == 422
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM passkey_challenges").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM patient_passkeys").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM account_sessions WHERE account_id=?", (patient,)).fetchone()[0] == 0
