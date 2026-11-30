from datetime import UTC, datetime, timedelta
from itertools import count
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import voice_browser_server
from test_followup_team import nurse_checkin_action
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send

from continucare_v2.pilot_store import PilotStore, local_day


def test_phone_updates_only_the_saved_reporting_status_while_patient_keeps_writing(tmp_path, browser):
    store = PilotStore(tmp_path / "synthetic-review-state.sqlite")
    _, doctor_code = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成负责护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成近况病例", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "科室电话见出院小结",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as patient_device,
        browser.new_context(viewport={"width": 1200, "height": 850}) as nurse_desktop,
    ):
        phone = patient_device.new_page()
        phone.clock.install()
        phone.goto(address + "/preparation#invite=" + invite)
        input_box = phone.get_by_label("想告诉护士的变化", exact=True)
        note = "这条是已经发出的合成近况。"
        input_box.fill(note)
        with phone.expect_response(lambda reply: reply.url.endswith("/checkins") and reply.request.method == "POST") as saved:
            phone.get_by_role("button", name="提交近况", exact=True).click()
        assert saved.value.status == 201
        report = store.checkins(nurse, visit)["entries"][0]["id"]
        label = phone.locator("#checkin-" + report + " [data-checkin-stage]")
        expect(label).to_have_text("已记录 · 等待护士查看")
        submitted = []
        phone.on("request", lambda outgoing: submitted.append(outgoing.method) if "/checkins" in outgoing.url else None)

        working = "这条是患者手机正在编写的另一份合成近况。"
        input_box.fill(working)
        input_box.evaluate("""node => {
          window.initialReportInput = node;
          node.setSelectionRange(3, 9);
        }""")

        desk = nurse_desktop.new_page()
        desk.goto(address)
        desk.get_by_label("访问码", exact=True).fill(nurse_code)
        desk.get_by_role("button", name="进入工作区").click()
        desk.get_by_role("button", name="合成近况病例", exact=False).click()
        nurse_report = desk.locator("#checkin-" + report)
        nurse_report.get_by_role("button", name="标记已核对", exact=True).click()
        expect(nurse_report.locator("[data-checkin-stage]")).to_contain_text("护士已核对")
        phone.bring_to_front()
        phone.clock.fast_forward(6000)
        expect(label).to_contain_text("护士已核对", timeout=2500)

        desk.bring_to_front()
        nurse_report.get_by_role("button", name="转交这条近况", exact=True).click()
        expect(nurse_report.locator("[data-checkin-stage]")).to_have_text("已转给负责医生")
        phone.bring_to_front()
        phone.clock.fast_forward(6000)
        expect(label).to_have_text("已转给负责医生", timeout=2500)
        expect(input_box).to_have_value(working)
        expect(input_box).to_be_focused()
        assert input_box.evaluate("node => [node === window.initialReportInput, node.selectionStart, node.selectionEnd]") == [
            True, 3, 9,
        ]
        assert not submitted
        assert store.checkins(nurse, visit)["entries"][0]["body"] == note

        other_tab = store.login(invite, role="patient")
        changed = "另一部手机更正后的合成内容。"
        store.amend_checkin(other_tab, visit, report, "", "same", changed, uuid4().hex)
        phone.clock.fast_forward(6000)
        expect(label).to_have_text("这条近况有更正。更新计划后可查看。")
        expect(phone.locator("#checkin-" + report)).to_contain_text(note)
        expect(phone.locator("#checkin-" + report)).not_to_contain_text(changed)
        expect(input_box).to_have_value(working)
        assert not submitted


def test_report_status_pulse_only_returns_same_patient_same_visit_metadata(team, tmp_path):
    patient, nurse, doctor, terminal, path, _, _, _ = team
    posted = send(patient, path + "/checkins", {
        "revision": "1", "trend": "same", "body": "这段患者原话不能出现在只读处理状态里。", "request_id": uuid4().hex,
    })
    assert posted.status_code == 201
    current = patient.get(path + "/checkins").json()
    version = current["cadence"]["checkin_version"]
    active = current["entries"][0]["id"]

    store = PilotStore(tmp_path / "team.sqlite")
    nurse_id = nurse.get("/api/visits").json()["actor"]["id"]
    physician = doctor.cookies["continucare_pilot"]
    coordinator = nurse.cookies["continucare_pilot"]
    other = store.publish(physician, {
        "kind": "check-appointment", "label": "合成第二份病例", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "科室电话见出院小结",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(coordinator, other, 1, uuid4().hex)
    other_patient = store.login(invite, role="patient")
    foreign = store.record_checkin(other_patient, other, 1, "same", "另一位患者的原话。", uuid4().hex)
    assert patient.get("/api/visits/" + other + "/cadence").status_code == 404

    pulse = path + "/cadence"
    headers = {"X-Continu-Checkins": f"{version}:{active},{foreign}"}
    assert "checkin_updates" not in patient.get(pulse, headers=headers).json()
    assert nurse_checkin_action(nurse, path, "review", {"checkin": active}).is_success
    fresh = patient.get(pulse, headers=headers).json()
    assert fresh["checkin_version"] > version
    assert len(fresh["checkin_updates"]) == 1
    details = fresh["checkin_updates"][0]
    assert details["id"] == active and details["reviewed_at"]
    assert details.keys() == {"id", "amendment_id", "reviewed_at", "referred_at", "doctor_pending", "signed_at"}
    for clinician in (nurse, doctor):
        assert "checkin_updates" not in clinician.get(pulse, headers=headers).json()
    assert terminal.get(pulse, headers=headers).status_code == 403
    malformed = {"X-Continu-Checkins": f"{version}:{','.join([active] * 121)}"}
    assert "checkin_updates" not in patient.get(pulse, headers=malformed).json()

    route = path + "/checkins/patient-signed-reply/"
    assert patient.get(route + active).status_code == 404
    assert nurse_checkin_action(nurse, path, "refer", {"checkin": active}).is_success
    original = "合成医生对这一版近况的回复。"
    assert send(doctor, path + "/checkins/reply", {"checkin": active, "body": original}).is_success
    opened = patient.get(route + active)
    assert opened.status_code == 200 and "no-store" in opened.headers["cache-control"]
    assert opened.json()["amendment"] is None and opened.json()["body"] == original
    assert patient.get(route + active, params={"amendment": uuid4().hex}).status_code == 404
    assert patient.get(route + foreign).status_code == 404
    assert patient.get("/api/visits/" + other + "/checkins/patient-signed-reply/" + active).status_code == 404
    for employee in (nurse, doctor, terminal):
        assert employee.get(route + active).status_code == 403
    with store.tx() as db:
        assert not db.execute("SELECT 1 FROM followup_checkin_reply_opens WHERE checkin_id=?", (active,)).fetchone()


@pytest.mark.parametrize("list_outage", [False, True], ids=["list-current", "list-503"])
def test_phone_can_open_exact_signed_amendment_that_is_older_than_the_reply_notice_window(
    tmp_path, browser, monkeypatch, list_outage,
):
    store = PilotStore(tmp_path / "synthetic-older-signed-amendment.sqlite")
    _, doctor_code = store.issue_staff("合成署名医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成负责护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成署名病例", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "科室电话见出院小结",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    checkin = store.record_checkin(patient, visit, 1, "same", "合成近况原文。", uuid4().hex)
    amended = store.amend_checkin(patient, visit, checkin, "", "same", "合成近况更正。", uuid4().hex)
    store.act_on_amendment(nurse, visit, checkin, amended, "refer", "")
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 700}, has_touch=True) as device,
    ):
        phone = device.new_page()
        phone.clock.install()
        phone.goto(address + "/preparation#invite=" + invite)
        opened = phone.locator("#checkin-" + checkin)
        stage = opened.locator("[data-checkin-stage]")
        expect(stage).to_have_text("更正待医生核对")
        start = datetime.now(UTC)
        progress = count()
        monkeypatch.setattr("continucare_v2.pilot_store.utc_now",
                            lambda: (start + timedelta(seconds=next(progress))).isoformat(timespec="milliseconds"))
        exact = "合成签字：核对的是这一版更正。"
        store.act_on_amendment(doctor, visit, checkin, amended, "reply", exact)
        for index in range(12):
            newer = store.record_checkin(patient, visit, 1, "same", f"合成后续近况 {index}。", uuid4().hex)
            store.refer_checkin(nurse, visit, newer)
            store.reply_checkin(doctor, visit, newer, f"合成后续医生答复 {index}。")
        assert checkin not in {notice["checkin"] for notice in store.checkins(patient, visit)["cadence"]["direct_replies"]}
        phone.clock.fast_forward(6000)
        expect(stage).to_have_text("医生已回复更正")
        expect(opened).not_to_contain_text(exact)
        working = "同时保留患者正在写的另一条合成近况。"
        draft = phone.get_by_label("想告诉护士的变化", exact=True)
        draft.fill(working)
        launch = opened.get_by_role("button", name="查看这条医生回复", exact=True)
        if list_outage:
            phone.evaluate("""expected => {
              const realFetch = window.fetch;
              window.syntheticBlockExactReply = true;
              const fail = () => Promise.resolve(new Response('{"error":"这条回复暂时读不到。"}',
                { status: 503, headers: { 'Content-Type': 'application/json' } }));
              window.fetch = (url, options) => {
                if (url.split('?')[0].endsWith('/checkins') && options?.method !== 'POST') return fail();
                if (url.endsWith(expected)) {
                  document.documentElement.dataset.exactReplyRequested = 'true';
                  if (window.syntheticBlockExactReply) return fail();
                }
                return realFetch(url, options);
              };
            }""", "/patient-signed-reply/" + checkin + "?amendment=" + amended)
            launch.click()
            expect(phone.locator("html")).to_have_attribute("data-exact-reply-requested", "true")
            expect(phone.get_by_role("alert")).to_contain_text("暂时读不到")
            expect(launch).to_be_visible()
            expect(draft).to_have_value(working)
            with store.tx() as db:
                assert not db.execute("SELECT 1 FROM followup_checkin_reply_opens WHERE checkin_id=?", (checkin,)).fetchone()
            phone.evaluate("() => { window.syntheticBlockExactReply = false; }")
        with phone.expect_response("**/checkins/reply-open") as seen:
            launch.click()
        assert seen.value.ok and seen.value.request.post_data_json == {"checkin": checkin, "amendment": amended}
        signed = phone.locator("#report-reply-" + checkin + "-" + amended)
        expect(signed).to_contain_text(exact)
        expect(signed).to_contain_text("合成署名医生")
        expect(draft).to_have_value(working)
        if list_outage:
            expect(phone.get_by_role("region", name="这条近况的署名回复")).to_contain_text("合成近况更正。")
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkin_reply_opens WHERE checkin_id=? AND amendment_id=?",
                              (checkin, amended)).fetchone()[0] == 1


@pytest.fixture
def signed_patient_visit(tmp_path):
    store = PilotStore(tmp_path / "synthetic-first-open-history.sqlite")
    _, doctor_code = store.issue_staff("合成签署医生", "doctor")
    nurse_id, nurse_code = store.issue_staff("合成负责护士", "nurse")
    doctor, nurse = map(store.login, (doctor_code, nurse_code))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成首次打开病例", "instruction": "合成出院安排。",
        "provenance": "合成签发", "contact": "科室电话见出院小结",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    checkin = store.record_checkin(patient, visit, 1, "same", "这是第一次报的合成近况。", uuid4().hex)
    store.refer_checkin(nurse, visit, checkin)
    reply = "合成署名原文，请按这条近况联系科室。"
    store.reply_checkin(doctor, visit, checkin, reply)
    return store, visit, invite, checkin, reply


def test_first_patient_open_keeps_one_signed_reply_accessible_when_the_history_is_unavailable(signed_patient_visit, browser):
    store, visit, invite, checkin, reply = signed_patient_visit
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 720}, has_touch=True) as device,
    ):
        device.add_init_script("""(() => {
          const fetchFromServer = window.fetch;
          window.syntheticHistoryUnavailable = true;
          window.syntheticReadCounts = { history: 0, reply: 0 };
          window.fetch = (url, options) => {
            if (typeof url === "string" && url.split("?")[0].endsWith("/checkins") && options?.method !== "POST") {
              window.syntheticReadCounts.history++;
              if (window.syntheticHistoryUnavailable) return Promise.resolve(new Response("{}", { status: 503 }));
            }
            if (typeof url === "string" && url.includes("/patient-signed-reply/")) window.syntheticReadCounts.reply++;
            return fetchFromServer(url, options);
          };
        })()""")
        phone = device.new_page()
        phone.goto(address + "/preparation#invite=" + invite)
        expect(phone.get_by_role("heading", name="合成首次打开病例", exact=True)).to_be_visible(timeout=4500)
        notice = phone.get_by_role("status").filter(has_text="近况列表暂时无法读取")
        expect(notice).to_be_visible()
        expect(phone.get_by_text("已提交的近况", exact=True)).to_have_count(0)
        assert phone.evaluate("window.syntheticReadCounts") == {"history": 1, "reply": 0}

        field = phone.get_by_label("想告诉护士的变化", exact=True)
        draft = "这条新的合成近况还在填写。"
        field.fill(draft)
        field.evaluate("node => { window.originalDraft = node; node.setSelectionRange(2, 6); }")
        with phone.expect_response("**/checkins/reply-open") as opened:
            phone.get_by_role("button", name="查看近况回复", exact=True).click()
        assert opened.value.ok and opened.value.request.post_data_json["checkin"] == checkin
        signed = phone.get_by_role("region", name="这条近况的署名回复")
        expect(signed).to_contain_text(reply)
        expect(signed).to_contain_text("合成签署医生")
        assert phone.evaluate("window.syntheticReadCounts") == {"history": 1, "reply": 1}
        expect(field).to_have_value(draft)

        phone.evaluate("() => { window.syntheticHistoryUnavailable = false; }")
        phone.get_by_role("button", name="重新读取近况列表", exact=True).click()
        expect(phone.get_by_text("已提交的近况", exact=True)).to_be_visible()
        expect(notice).to_have_count(0)
        expect(field).to_have_value(draft)
        assert field.evaluate("node => [node === window.originalDraft, node.selectionStart, node.selectionEnd]") == [
            True, 2, 6,
        ]
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkin_reply_opens WHERE checkin_id=?", (checkin,)).fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (visit,)).fetchone()[0] == 1


@pytest.mark.parametrize("exact_also_waits", [False, True], ids=["history-waits", "both-wait"])
def test_patient_can_retry_a_signed_reply_when_reads_do_not_return(signed_patient_visit, browser, exact_also_waits):
    store, _, invite, checkin, reply = signed_patient_visit
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 720}, has_touch=True) as device,
    ):
        phone = device.new_page()
        phone.clock.install()
        phone.goto(address + "/preparation#invite=" + invite)
        open_reply = phone.get_by_role("button", name="查看近况回复", exact=True)
        expect(open_reply).to_be_visible()
        phone.evaluate("""waitForExact => {
          const fetchFromServer = window.fetch;
          window.syntheticExactWaits = waitForExact;
          window.fetch = (url, options) => {
            const path = url.split("?")[0];
            if (path.endsWith("/checkins/reply-open")) return fetchFromServer(url, options).then(response => {
              document.documentElement.dataset.replyOpenReceipt = String(response.status);
              return response;
            });
            if (path.includes("/patient-signed-reply/")) {
              document.documentElement.dataset.exactReplyRequested = "true";
              if (!window.syntheticExactWaits) return fetchFromServer(url, options);
            } else if (path.endsWith("/checkins") && options?.method !== "POST") {
              document.documentElement.dataset.historyRequestHeld = "true";
            } else return fetchFromServer(url, options);
            return new Promise((resolve, reject) => {
              const abort = () => reject(new DOMException("Synthetic stalled response", "AbortError"));
              if (options.signal?.aborted) abort();
              else options.signal?.addEventListener("abort", abort, { once: true });
            });
          };
        }""", exact_also_waits)
        open_reply.click()
        document = phone.locator("html")
        expect(document).to_have_attribute("data-history-request-held", "true")
        phone.clock.fast_forward(13000)
        expect(document).to_have_attribute("data-exact-reply-requested", "true", timeout=4500)
        if exact_also_waits:
            phone.clock.fast_forward(13000)
            expect(open_reply).to_be_enabled()
            expect(phone.get_by_role("alert")).to_contain_text("连接暂时中断")
            with store.tx() as db:
                assert not db.execute("SELECT 1 FROM followup_checkin_reply_opens WHERE checkin_id=?", (checkin,)).fetchone()
            phone.evaluate("""() => {
              window.syntheticExactWaits = false;
              delete document.documentElement.dataset.historyRequestHeld;
            }""")
            open_reply.click()
            expect(document).to_have_attribute("data-history-request-held", "true")
            phone.clock.fast_forward(13000)
        exact = phone.locator("#report-reply-" + checkin)
        expect(exact).to_have_count(1)
        expect(exact).to_be_focused()
        expect(exact).to_contain_text(reply)
        expect(open_reply).to_have_count(0)
        expect(document).to_have_attribute("data-reply-open-receipt", "200")
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkin_reply_opens WHERE checkin_id=?", (checkin,)).fetchone()[0] == 1
