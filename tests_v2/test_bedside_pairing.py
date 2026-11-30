import base64
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from playwright.sync_api import expect, sync_playwright
from starlette.testclient import TestClient
from test_browser import capture
from test_first_invitation import bedside_case as bedside_case  # noqa: PLC0414 — shared synthetic hospital case
from test_patient_entry import https_pilot

from continucare_v2 import pilot_bedside
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import FollowupCadence
from continucare_v2.pilot_store import PilotStore

ORIGIN = "https://continu-clinic.test"


@pytest.fixture
def qr_tokens(monkeypatch):
    tokens = []
    original = pilot_bedside.BedsideAccess.create

    def remember(self, *args):
        token, expires = original(self, *args)
        tokens.append(token)
        return token, expires

    monkeypatch.setattr(pilot_bedside.BedsideAccess, "create", remember)
    return tokens


def post(client, path, fields):
    return client.post(path, json=fields, headers={"Origin": str(client.base_url).rstrip("/")})


def scan_fields(code):
    return {"code": code, "scan": secrets.token_urlsafe(32)}


def mint_invitation(nurse, case):
    assert post(nurse, "/api/login", {"code": case["nurse"]}).status_code == 200
    case["hospital"]["status"] = 503
    path = "/api/visits/" + case["visit"]
    attempt = str(uuid4())
    issued = post(nurse, path + "/deliver", {"revision": "1", "first_only": "1", "request_id": attempt})
    assert issued.status_code == 200
    return path + "/bedside-code", {"revision": "1", "invitation": attempt}, issued.json()["access_code"]


def test_qr_is_one_use_and_keeps_original_invitation_and_existing_accounts(bedside_case, qr_tokens):
    case = bedside_case
    app = create_pilot_app(case["store"].path, origin=ORIGIN, hospital=case["reader"])
    with (
        TestClient(app, base_url=ORIGIN) as nurse,
        TestClient(app, base_url=ORIGIN) as phone,
        TestClient(app, base_url=ORIGIN) as other_phone,
        TestClient(app, base_url=ORIGIN) as original_invite_phone,
    ):
        path, fields, invite = mint_invitation(nurse, case)
        overview = nurse.get("/api/visits").json()
        assert overview["bedside_qr"] is True
        assert post(phone, path, fields).status_code == 401
        assert post(nurse, path, {**fields, "invitation": uuid4().hex}).status_code == 409
        qr = post(nurse, path, fields)
        assert qr.status_code == 201 and qr.headers["cache-control"] == "no-store"
        assert 1 <= qr.json()["valid_for"] <= 90
        assert set(qr.json()) == {"png", "expires_at", "valid_for"}
        assert base64.b64decode(qr.json()["png"], validate=True)[:8] == b"\x89PNG\r\n\x1a\n"
        assert len(qr_tokens) == 1 and qr_tokens[-1] != invite
        scans = [scan_fields(qr_tokens[-1]), scan_fields(qr_tokens[-1])]
        scan = scans[0]
        assert nurse.post("/api/bedside-invite", json=scan, headers={"Origin": "https://wrong.test"}).status_code == 403
        assert post(nurse, "/api/bedside-invite", scan).status_code == 409
        assert nurse.get("/api/visits").json()["actor"] == overview["actor"]

        with ThreadPoolExecutor() as pool:
            results = list(pool.map(lambda client, scanned: post(client, "/api/bedside-invite", scanned),
                                    (phone, other_phone), scans))
        assert sorted(response.status_code for response in results) == [200, 401]
        winner, other = (phone, other_phone) if results[0].is_success else (other_phone, phone)
        scan, lost_scan = scans if results[0].is_success else list(reversed(scans))
        accepted = winner.get("/api/visits").json()
        assert accepted["actor"]["role"] == "patient" and accepted["bedside_qr"] is False
        assert accepted["visits"][0]["id"] == case["visit"]
        session_before = winner.cookies.get("__Host-continucare")
        assert post(winner, "/api/bedside-invite", scan).status_code == 200
        assert winner.cookies.get("__Host-continucare") == session_before
        assert post(other, "/api/bedside-invite", lost_scan).status_code == 401
        assert post(original_invite_phone, "/api/invite", {"code": invite}).status_code == 200
        assert post(original_invite_phone, "/api/bedside-invite", lost_scan).status_code == 401
        assert post(winner, path, fields).status_code == 403
        assert post(nurse, path, fields).status_code == 201
        assert post(other, "/api/bedside-invite", lost_scan).status_code == 401
        assert winner.get("/api/visits").json()["actor"] == accepted["actor"]


def test_qr_expires_and_cannot_outlive_grant_replacement_or_backup(bedside_case, qr_tokens, monkeypatch, tmp_path):
    case = bedside_case
    now = int(datetime.now(UTC).timestamp())
    monkeypatch.setattr(pilot_bedside, "time", lambda: now)
    app = create_pilot_app(case["store"].path, origin=ORIGIN, hospital=case["reader"])
    with TestClient(app, base_url=ORIGIN) as nurse, TestClient(app, base_url=ORIGIN) as phone:
        path, fields, _ = mint_invitation(nurse, case)
        assert post(nurse, path, fields).status_code == 201
        first = qr_tokens[-1]
        now += 90
        assert post(phone, "/api/bedside-invite", scan_fields(first)).status_code == 401
        FollowupCadence(case["store"]).tick(datetime.fromtimestamp(now, UTC))
        with case["store"].tx() as db:
            assert db.execute("SELECT count(*) FROM followup_bedside_codes").fetchone()[0] == 0

        assert post(nurse, path, fields).status_code == 201
        code_before = qr_tokens[-1]
        case["store"].set_hospital_scope(case["doctor_id"], case["namespace"], "TEST-A", "")
        assert post(phone, "/api/bedside-invite", scan_fields(code_before)).status_code == 401
        case["store"].set_hospital_scope(case["doctor_id"], case["namespace"], "TEST-A", "恢复合成授权")
        assert post(phone, "/api/bedside-invite", scan_fields(code_before)).status_code == 401
        assert post(nurse, path, fields).status_code == 201
        archived = tmp_path / "sanitized-backup.sqlite"
        case["store"].backup(archived)
        with PilotStore(archived).tx() as db:
            assert db.execute("SELECT count(*) FROM followup_bedside_codes").fetchone()[0] == 0
        case["hospital"]["status"] = 200
        assert post(nurse, path.rsplit("/", 1)[0] + "/deliver", {"revision": "1", "request_id": uuid4().hex}).status_code == 200
        assert post(phone, "/api/bedside-invite", scan_fields(qr_tokens[-1])).status_code == 401
        assert post(nurse, path, fields).status_code == 409


@pytest.mark.parametrize("origin", ["http://127.0.0.1", "https://ward.localhost", "https://127.0.0.2"])
def test_non_shareable_addresses_do_not_offer_bedside_qr(tmp_path, origin):
    app = create_pilot_app(tmp_path / "no-bedside.sqlite", origin=origin)
    _, key = PilotStore(tmp_path / "no-bedside.sqlite").issue_staff("合成护士", "nurse")
    with TestClient(app, base_url=origin) as nurse:
        assert post(nurse, "/api/login", {"code": key}).status_code == 200
        assert nurse.get("/api/visits").json()["bedside_qr"] is False
        assert post(nurse, "/api/bedside-invite", scan_fields("A" * 43)).status_code == 401


@pytest.mark.parametrize("origin", ["https://[::ffff:127.0.0.1]", "https://[::]", "https://127.1", "https://127.0.0.01", "https://127.0.0.0x1"])
def test_alternate_loopback_spellings_are_unshareable(tmp_path, origin):
    assert not pilot_bedside.BedsideAccess(PilotStore(tmp_path / "short.sqlite"), origin).ready


def test_cookieless_retry_after_committed_claim_restores_only_the_same_scan(bedside_case, qr_tokens):
    case = bedside_case
    app = create_pilot_app(case["store"].path, origin=ORIGIN, hospital=case["reader"])
    with (
        TestClient(app, base_url=ORIGIN) as nurse,
        TestClient(app, base_url=ORIGIN) as interrupted,
        TestClient(app, base_url=ORIGIN) as next_phone,
    ):
        path, fields, _ = mint_invitation(nurse, case)
        assert post(nurse, path, fields).status_code == 201
        scan = scan_fields(qr_tokens[-1])
        response = post(interrupted, "/api/bedside-invite", scan)
        assert response.status_code == 200
        original = interrupted.cookies.get("__Host-continucare")
        interrupted.cookies.clear()
        assert post(next_phone, "/api/bedside-invite", scan_fields(qr_tokens[-1])).status_code == 401
        assert post(interrupted, "/api/bedside-invite", scan).status_code == 200
        assert interrupted.cookies.get("__Host-continucare") != original
        assert next_phone.get("/api/visits", headers={"Cookie": "__Host-continucare=" + original}).status_code == 401
        assert post(next_phone, "/api/bedside-invite", scan).status_code == 401
        assert post(interrupted, "/api/bedside-invite", scan).status_code == 200
        assert post(interrupted, "/api/logout", {}).status_code == 200
        assert post(interrupted, "/api/bedside-invite", scan).status_code == 401


@pytest.mark.parametrize(("passkeys", "stops"), [
    pytest.param(False, False, id="nurse-fallback"),
    pytest.param(True, False, id="device-verification"),
    pytest.param(True, True, id="plan-withdrawn"),
])
def test_bedside_scan_in_mobile_browser_with_real_tls(bedside_case, qr_tokens, tmp_path, passkeys, stops):
    if os.environ.get("CONTINUCARE_V2_BROWSER_ENGINE") == "webkit":
        pytest.skip("Uses Chromium's loopback-only host resolution for the synthetic TLS hostname")
    if passkeys:
        pytest.importorskip("webauthn")
    case = bedside_case
    case["hospital"]["status"] = 503
    with (
        https_pilot(case["store"], tmp_path, host="continu-clinic.test", patient_passkeys=passkeys, hospital=case["reader"]) as origin,
        sync_playwright() as playwright,
        playwright.chromium.launch(args=["--host-resolver-rules=MAP continu-clinic.test 127.0.0.1"]) as browser,
        browser.new_context(viewport={"width": 390, "height": 740}, has_touch=True, ignore_https_errors=True) as station,
        browser.new_context(viewport={"width": 320, "height": 620}, has_touch=True, ignore_https_errors=True) as phone,
    ):
        nurse = station.new_page()
        nurse.goto(origin + "/preparation")
        nurse.get_by_label("访问码", exact=True).fill(case["nurse"])
        nurse.get_by_role("button", name="进入工作区").click()
        nurse.get_by_label("患者姓名或随访编号").fill(case["visit"][:12])
        nurse.get_by_role("button", name="查找").click()
        nurse.get_by_role("button", name="合成床边随访", exact=False).click()
        with nurse.expect_response("**/deliver") as released:
            nurse.get_by_role("button", name="生成随访入口").click()
        normal_invitation = released.value.json()["access_code"]
        reveal = nurse.get_by_role("button", name="显示床边扫码入口")
        expect(nurse.get_by_label("患者邀请链接")).to_be_hidden()
        nurse.get_by_text("查看患者访问码", exact=True).click()
        expect(nurse.locator("#invite-receipt code")).not_to_be_empty()
        reveal.click()
        image = nurse.get_by_role("img", name="打开此患者随访的一次性二维码")
        expect(image).to_be_visible()
        expect(nurse.locator("#invite-receipt code")).to_be_empty()
        expect(nurse.get_by_label("患者邀请链接")).to_have_value("")
        expect(nurse.get_by_text("查看患者访问码", exact=True)).to_be_hidden()
        assert image.evaluate("image => image.src.startsWith('blob:') && image.decode().then(() => image.naturalWidth >= 192)")
        assert nurse.evaluate("document.documentElement.scrollWidth === innerWidth")
        qr_entry = origin + "/preparation#bedside=" + qr_tokens[-1]
        patient = phone.new_page()
        redemptions = []
        enrollments = []
        patient.on("request", lambda request: redemptions.append(request.url)
                   if request.url.endswith("/api/bedside-invite") else None)
        patient.on("request", lambda request: enrollments.append(request.url)
                   if "/passkeys/enroll/" in request.url else None)

        def interrupt_workspace(route):
            route.fulfill(status=503, json={"error": "合成床边首开中断"})

        patient.route("**/api/visits", interrupt_workspace)
        with patient.expect_response("**/api/bedside-invite") as opened:
            patient.goto(qr_entry)
        assert opened.value.status == 200 and patient.url == origin + "/preparation"
        retry = patient.get_by_role("button", name="重新读取随访", exact=True)
        returning = patient.get_by_role("region", name="下次怎么进入", exact=True)
        expect(retry).to_be_visible()
        expect(returning).to_have_count(0)
        expect(patient.get_by_text("医院入口已验证", exact=False)).to_be_visible()
        patient.reload()
        expect(retry).to_be_visible()
        patient.unroute("**/api/visits", interrupt_workspace)
        retry.click()
        assert len(redemptions) == 1
        expect(patient.locator("#appointment-verification-notice")).to_contain_text("现在无法核对医院预约")
        expect(patient.get_by_role("heading", name="合成床边随访")).to_be_visible()
        expect(returning).to_be_visible(timeout=2500)
        expect(returning).to_contain_text("请问随访护士怎样保留一份医院邀请")
        assert returning.bounding_box()["y"] < 420
        capture(patient, "bedside-return-options-" + ("with-passkeys" if passkeys else "with-invitation"), full_page=False)
        assert qr_tokens[-1] not in patient.evaluate("JSON.stringify(history.state)")
        assert not enrollments
        patient.reload()
        expect(returning).to_be_visible()
        assert len(redemptions) == 1
        other_tab = phone.new_page()
        other_tab.goto(origin + "/preparation")
        expect(other_tab.get_by_role("heading", name="合成床边随访")).to_be_visible()
        expect(other_tab.get_by_role("region", name="下次怎么进入")).to_have_count(0)
        other_tab.close()
        patient.bring_to_front()
        if stops:
            returning.get_by_role("button", name="知道了", exact=True).focus()
            case["store"].withdraw(case["doctor_session"], case["visit"], 1)
            expect(patient.get_by_role("heading", name="当前计划已停止使用", exact=True)).to_be_focused(timeout=9500)
            expect(returning).to_have_count(0)
            expect(patient.get_by_text("下次如何进入", exact=True)).to_have_count(1)
            capture(patient, "bedside-return-options-dismissed-after-withdrawal", full_page=False)
            assert len(redemptions) == 1 and not enrollments
            return
        if passkeys:
            devtools = phone.new_cdp_session(patient)
            devtools.send("WebAuthn.enable")
            auth = devtools.send("WebAuthn.addVirtualAuthenticator", {"options": {
                "protocol": "ctap2", "transport": "internal", "hasResidentKey": True, "hasUserVerification": True,
                "isUserVerified": True, "automaticPresenceSimulation": True,
            }})["authenticatorId"]
            returning.get_by_text("用手机解锁方式进入", exact=True).click()
            expect(returning.get_by_role("button", name="设置通行密钥", exact=True)).to_be_visible()
            assert not enrollments
            with patient.expect_response("**/passkeys/enroll/finish") as enrolled:
                returning.get_by_role("button", name="设置通行密钥", exact=True).click()
            assert enrolled.value.ok
            assert devtools.send("WebAuthn.getCredentials", {"authenticatorId": auth})["credentials"][0]["isResidentCredential"]
            expect(returning).to_contain_text("已设置。下次验证后可以继续查看随访。")
        else:
            expect(returning).not_to_contain_text("用手机解锁方式进入")
        returning.get_by_role("button", name="知道了", exact=True).click()
        expect(returning).to_have_count(0)
        patient.reload()
        expect(patient.get_by_role("heading", name="合成床边随访")).to_be_visible()
        expect(returning).to_have_count(0)
        original_actor = patient.evaluate("async () => (await (await fetch('/api/visits')).json()).actor.id")
        with case["store"].tx(write=True) as database:
            database.execute("UPDATE account_sessions SET expires=0 WHERE account_id=?", (original_actor,))
        if passkeys:
            patient.goto(origin + "/preparation?entry=check-in")
            expect(patient.get_by_role("heading", name="查看签到提醒")).to_be_visible()
            with patient.expect_response("**/passkeys/enter/finish") as returned:
                patient.get_by_role("button", name="使用通行密钥", exact=True).click()
            assert returned.value.ok and returned.value.json()["account"] == original_actor
        else:
            patient.goto(origin + "/preparation#invite=" + normal_invitation)
        expect(patient.get_by_role("heading", name="合成床边随访")).to_be_visible()
        expect(returning).to_have_count(0)
        assert len(redemptions) == 1
        assert patient.evaluate("async () => (await (await fetch('/api/visits')).json()).actor.id") == original_actor
        nurse.get_by_role("button", name="收起二维码").click()
        expect(image).to_have_count(0)
        expect(reveal).to_be_focused()
        reveal.click()
        expect(image).to_be_visible()
        nurse.evaluate("code => location.hash = 'bedside=' + code", qr_tokens[-1])
        expect(nurse.get_by_text("此设备已登录另一个账号", exact=False)).to_be_visible()
        expect(nurse.get_by_role("button", name="返回原工作区")).to_be_visible()
        nurse.get_by_role("button", name="返回原工作区").click()
        expect(nurse.get_by_role("heading", name="合成床边随访")).to_be_visible()
        expect(nurse.get_by_role("region", name="下次怎么进入")).to_have_count(0)
        expect(image).to_have_count(0)
