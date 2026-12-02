from datetime import UTC, datetime, timedelta
from uuid import uuid4

from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_first_invitation import bedside_case as bedside_case  # noqa: PLC0414
from test_followup_team import reassign, staffing
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_appointment_notice import AppointmentNotices
from continucare_v2.pilot_store import PilotStore, local_day


def test_paper_notice_survives_shift_and_edits_until_the_signed_version_is_communicated(bedside_case):
    case = bedside_case
    store, visit, hospital = (case[key] for key in ("store", "visit", "hospital"))
    incoming, incoming_key = store.issue_staff("合成接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    store.set_hospital_scope(incoming, case["namespace"], "TEST-A", "合成床边随访")
    app = create_pilot_app(store.path, origin=ORIGIN, hospital=case["reader"])
    detail = "/api/visits/" + visit
    endpoint = detail + "/appointment-notice"

    def fields(client, action, *, cycle="", source="", request_id=None):
        current = client.get(detail).json()
        return {"revision": str(current["revision"]), "assignment": current["reply_draft_scope"],
                "cycle": cycle, "action": action, "source": source, "request_id": request_id or uuid4().hex}

    with (
        TestClient(app, base_url=ORIGIN) as outgoing,
        TestClient(app, base_url=ORIGIN) as nurse,
        TestClient(app, base_url=ORIGIN) as terminal,
    ):
        for client, credential in ((outgoing, case["nurse"]), (nurse, incoming_key), (terminal, terminal_key)):
            assert send(client, "/api/login", {"code": credential}).is_success
        hospital["status"] = 503
        assert not outgoing.get(detail).json().get("appointment_notice")
        assert not staffing(terminal, visit).get("appointment_notice")
        opening = fields(outgoing, "open")
        result = send(outgoing, endpoint, opening)
        assert result.is_success
        cycle = result.json()["cycle"]
        assert cycle == opening["request_id"]
        assert send(outgoing, endpoint, opening).json() == result.json()
        assert send(outgoing, endpoint, fields(outgoing, "open")).status_code == 409
        pending = outgoing.get(detail).json()["appointment_notice"]
        assert pending["cycle"] == cycle and pending["action"] == "open" and pending["author"] == "合成床边护士"
        assert staffing(terminal, visit)["appointment_notice"] == pending
        [queued] = outgoing.get("/api/visits").json()["visits"]
        assert queued["appointment_notice"] == pending and not queued["contact_due"]

        old_attempt = fields(outgoing, "informed", cycle=cycle, source="current")
        assert reassign(terminal, visit, "nurse", incoming).is_success
        assert send(outgoing, endpoint, old_attempt).status_code == 404
        assert nurse.get(detail).json()["appointment_notice"] == pending
        assert staffing(terminal, visit)["nurse"] == "合成接班护士"

        not_reached = fields(nurse, "unreached", cycle=cycle)
        assert send(nurse, endpoint, not_reached).is_success
        turn = staffing(terminal, visit)["appointment_notice"]
        assert turn["cycle"] == cycle and turn["action"] == "unreached" and turn["author"] == "合成接班护士"
        assert nurse.get(detail).json()["appointment_notice"]["cycle"] == cycle

        closure = fields(nurse, "informed", cycle=cycle, source="current")
        assert send(nurse, endpoint, closure).status_code == 409
        hospital.update(status=200, time="11:05")
        assert send(nurse, endpoint, closure).status_code == 409
        hospital["time"] = "09:40"
        assert nurse.get(detail).json()["appointment_notice"]["cycle"] == cycle
        completed = send(nurse, endpoint, closure)
        assert completed.is_success
        hospital["status"] = 503
        assert send(nurse, endpoint, closure).json() == completed.json()
        assert not nurse.get(detail).json().get("appointment_notice")
        assert not staffing(terminal, visit).get("appointment_notice")
        with store.tx() as db:
            actions = db.execute("SELECT action FROM followup_appointment_notice_events WHERE visit_id=? ORDER BY sequence",
                                 (visit,)).fetchall()
            assert [row["action"] for row in actions] == ["open", "unreached", "informed"]
            assert db.execute("SELECT count(*) FROM invitation_requests WHERE visit_id=?", (visit,)).fetchone()[0] == 0




def test_verified_appointment_loses_its_authority_before_notice_write(bedside_case, monkeypatch):
    case = bedside_case
    store, visit = case["store"], case["visit"]
    app = create_pilot_app(store.path, origin=ORIGIN, hospital=case["reader"])
    detail = "/api/visits/" + visit
    endpoint = detail + "/appointment-notice"
    original_record = AppointmentNotices.record

    def after_check(service, token, visit_id, command, *, checked_at=None):
        if checked_at:
            store.set_hospital_scope(case["doctor_id"], case["namespace"], "TEST-A", "")
        return original_record(service, token, visit_id, command, checked_at=checked_at)

    with TestClient(app, base_url=ORIGIN) as nurse:
        assert send(nurse, "/api/login", {"code": case["nurse"]}).is_success
        state = nurse.get(detail).json()
        revision = {"revision": str(state["revision"]), "assignment": state["reply_draft_scope"]}
        opening = send(nurse, endpoint, {**revision, "action": "open", "request_id": uuid4().hex})
        assert opening.is_success
        cycle = opening.json()["cycle"]
        monkeypatch.setattr(AppointmentNotices, "record", after_check)
        close = send(nurse, endpoint, {**revision, "action": "informed", "source": "current",
                                       "cycle": cycle, "request_id": uuid4().hex})
        assert close.status_code == 409
        assert nurse.get(detail).json()["appointment_notice"]["cycle"] == cycle
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_appointment_notice_events WHERE action='informed'").fetchone()[0] == 0



def test_expired_paper_task_stays_visible_through_shift_and_backup_until_explicit_disposition(bedside_case, tmp_path, monkeypatch):
    case = bedside_case
    store, visit = case["store"], case["visit"]
    _, terminal_key = store.issue_staff("合成补告知终端", "terminal")
    path = "/api/visits/" + visit
    endpoint = path + "/appointment-notice"
    app = create_pilot_app(store.path, origin=ORIGIN, hospital=case["reader"])
    with TestClient(app, base_url=ORIGIN) as nurse, TestClient(app, base_url=ORIGIN) as terminal:
        assert send(nurse, "/api/login", {"code": case["nurse"]}).is_success
        assert send(terminal, "/api/login", {"code": terminal_key}).is_success
        current = nurse.get(path).json()
        scope = {"revision": str(current["revision"]), "assignment": current["reply_draft_scope"]}
        opening = send(nurse, endpoint, {**scope, "action": "open", "request_id": uuid4().hex})
        assert opening.is_success
        cycle = opening.json()["cycle"]
        stopping = {**scope, "action": "stopped", "cycle": cycle, "request_id": uuid4().hex}
        assert send(nurse, endpoint, stopping).status_code == 409
        future = local_day() + timedelta(days=4)
        time = datetime(future.year, future.month, future.day, 8, tzinfo=UTC)
        monkeypatch.setattr("continucare_v2.pilot_store.local_day", lambda: future)
        monkeypatch.setattr("continucare_v2.pilot_store.utc_now", time.isoformat)
        case["hospital"]["status"] = 503
        old = staffing(terminal, visit)
        assert old["stopped"] and old["appointment_notice"]["cycle"] == cycle
        backup = tmp_path / "notice-backup.sqlite"
        store.backup(backup)
        with PilotStore(backup).tx() as copied:
            assert copied.execute("SELECT 1 FROM followup_backup_archive_holds WHERE visit_id=?", (visit,)).fetchone()
            assert copied.execute("SELECT cycle FROM followup_appointment_notice_pending WHERE visit_id=?",
                                  (visit,)).fetchone()[0] == cycle
        never_verified = send(nurse, endpoint, {**scope, "cycle": cycle, "action": "informed", "source": "current",
                                               "request_id": uuid4().hex})
        assert never_verified.status_code == 409
        assert staffing(terminal, visit)["appointment_notice"]["cycle"] == cycle
        close = send(nurse, endpoint, stopping)
        assert close.is_success
        readback = nurse.get(path).json()
        assert "appointment_notice" not in readback
        assert readback["appointment_notice_result"]["action"] == "stopped"
        assert readback["appointment_notice_result"]["cycle"] == cycle
        assert all(item["id"] != visit for item in terminal.get("/api/terminal").json()["visits"])

def test_nurse_finds_the_same_paper_task_after_leaving_the_patient_page(browser, bedside_case):
    case = bedside_case
    case["hospital"]["status"] = 503
    with (
        voice_browser_server(case["store"].path, None, hospital=case["reader"]) as origin,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as station,
    ):
        nurse = station.new_page()
        nurse.set_default_timeout(8_000)
        nurse.goto(origin + "/preparation")
        nurse.get_by_label("访问码", exact=True).fill(case["nurse"])
        nurse.get_by_role("button", name="进入工作区").click()
        nurse.get_by_label("患者姓名或随访编号").fill(case["visit"][:12])
        nurse.get_by_role("button", name="查找", exact=True).click()
        nurse.get_by_role("button", name="合成床边随访", exact=False).click()
        nurse.get_by_role("button", name="查看纸面随访指引", exact=True).click()
        guide = nurse.get_by_role("region", name="纸面随访指引", exact=True)
        expect(guide.get_by_role("button", name="复制纸面指引", exact=True)).to_be_enabled()
        register = guide.get_by_role("button", name="已交代，登记待补告知", exact=True)
        register.click()
        expect(guide.get_by_role("status")).to_contain_text("已登记待补告知")
        nurse.get_by_role("button", name="返回计划列表", exact=True).click()
        nurse.get_by_role("button", name="复诊待补告知 · 1", exact=True).click()
        expect(nurse.get_by_role("heading", name="复诊待补告知 · 1", exact=True)).to_be_visible()
        nurse.get_by_role("button", name="合成床边随访", exact=False).click()
        expect(guide).to_be_focused()
        expect(guide).to_contain_text("合成床边护士")
        expect(guide).to_contain_text("请按院内记录核对患者或已确认联系人的号码")
        nurse.evaluate("""() => {
          const originalFetch = window.fetch;
          window.fetch = async (url, options) => {
            const response = await originalFetch(url, options);
            if (!url.endsWith("/appointment-notice") || !response.ok) return response;
            window.lostPaperNotice = JSON.parse(options.body);
            window.fetch = originalFetch;
            return new Response("{}", { status: 503, headers: { "Content-Type": "application/json" } });
          };
        }""")
        guide.get_by_role("button", name="登记未联系上", exact=True).click()
        expect(guide.get_by_role("status")).to_contain_text("尚未确认")
        original_command = nurse.evaluate("window.lostPaperNotice")
        assert original_command["action"] == "unreached"
        nurse.get_by_role("button", name="返回计划列表", exact=True).click()
        expect(nurse).to_have_url(origin + "/preparation")
        nurse.reload()
        nurse.get_by_role("button", name="复诊待补告知 · 1", exact=True).click()
        nurse.get_by_role("button", name="合成床边随访", exact=False).click()
        expect(guide.get_by_role("status")).to_contain_text("尚未确认")
        expect(guide.get_by_role("button", name="登记未联系上", exact=True)).to_have_count(0)
        case_path = "/api/visits/" + case["visit"]
        nurse.evaluate("""casePath => {
          const originalFetch = window.fetch;
          let reconciled = false;
          window.fetch = async (url, options) => {
            const response = await originalFetch(url, options);
            if (reconciled && url === casePath && !options?.method) {
              window.fetch = originalFetch;
              await new Promise(resolve => {
                window.releasePaperReconcileRead = resolve;
                document.documentElement.dataset.paperReconcileRead = "held";
              });
            } else if (url === casePath + "/appointment-notice" && response.ok) {
              reconciled = true;
            }
            return response;
          };
        }""", case_path)
        with nurse.expect_request("**/appointment-notice") as sent:
            guide.get_by_role("button", name="核对本次登记", exact=True).click()
        expect(nurse.locator("html")).to_have_attribute("data-paper-reconcile-read", "held")
        expect(guide.get_by_role("status")).to_contain_text("正在刷新当前安排")
        review = guide.get_by_role("button", name="核对最新安排", exact=True)
        expect(review).to_be_disabled()
        assert sent.value.post_data_json == original_command
        with case["store"].tx() as db:
            assert db.execute("SELECT count(*) FROM followup_appointment_notice_events WHERE action='unreached'").fetchone()[0] == 1
        case["hospital"]["status"] = 200
        nurse.evaluate("window.releasePaperReconcileRead()")
        expect(guide.get_by_role("status")).to_have_text("已登记未联系上，待办仍保留。")
        expect(review).to_be_enabled()
        with nurse.expect_response(lambda response: response.url.endswith(case_path) and response.request.method == "GET") as read:
            review.click()
        assert read.value.ok and read.value.json()["appointment_status"] == "current"
        nurse.evaluate("""casePath => {
          const originalFetch = window.fetch;
          let saved = false;
          window.fetch = async (url, options) => {
            if (saved && url === casePath && !options?.method) {
              window.fetch = originalFetch;
              document.documentElement.dataset.paperReadPending = "true";
              await new Promise(resolve => { window.releasePaperRead = resolve; });
            }
            const response = await originalFetch(url, options);
            if (url === casePath + "/appointment-notice" && response.ok) saved = true;
            return response;
          };
        }""", case_path)
        guide.get_by_role("button", name="确认已向患者补告知", exact=True).click()
        expect(nurse.locator("html")).to_have_attribute("data-paper-read-pending", "true")
        expect(guide.get_by_role("status")).to_contain_text("已登记补告知")
        back = nurse.get_by_role("button", name="返回计划列表", exact=True)
        expect(back).to_be_disabled()
        nurse.evaluate("window.releasePaperRead()")
        back.click()
        expect(nurse).to_have_url(origin + "/preparation")
        expect(nurse.get_by_role("button", name="复诊待补告知 · 0", exact=True)).to_be_visible()
