from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import browser as browser  # noqa: PLC0414
from test_browser import capture, live_url, voice_browser_server
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, hospital_bundle, send
from test_patient_plan_history import plan, staff

from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

EMPTY = {"entries": [], "before": None}
PATIENT_PAGE = {"X-Continu-View": "patient-opening"}


def publish(store, authority=None):
    doctor_id, nurse_id, doctor, nurse = staff(store)
    if authority:
        for actor in (doctor_id, nurse_id):
            store.set_hospital_scope(actor, authority["namespace"], authority["subject"], "合成医院患者")
    visit = store.publish(doctor, plan(4), uuid4().hex, authority, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    return visit, invite, doctor, nurse, doctor_id, nurse_id


def ask(store, patient, visit, text):
    current = store.detail(patient, visit)
    store.advance(patient, visit, current["revision"], current["task"]["version"], uuid4().hex, "ask", text)


def answer(store, doctor, nurse, visit, text):
    state = store.detail(nurse, visit)
    revision, version = state["revision"], state["task"]["version"]
    store.escalate(nurse, visit, revision, version)
    store.advance(doctor, visit, revision, version, uuid4().hex, "answer", text)
    return {"revision": str(revision), "version": str(version + 1)}


def record_open(client, path, opening, *, scope=None):
    state = client.get(path, headers=PATIENT_PAGE).json()
    proof = state["inbox"]["answer_open_proof"]
    return client.post(path + "/question-answer-open", json={**opening, "proof": proof},
                       headers={"Origin": ORIGIN, "X-Continu-Receipt-Scope": scope or state["report_receipt_scope"]})


def open_history(page):
    panel = page.locator("#patient-question-history")
    with page.expect_response(lambda response: "/question-history?" in response.url) as loaded:
        panel.get_by_text("查看既往留言回复", exact=True).tap()
    assert loaded.value.ok
    return panel, loaded.value.json()


def ask_phone(page, text):
    page.get_by_role("button", name="给随访护士留言", exact=True).tap()
    page.get_by_label("想请护士确认什么？", exact=True).fill(text)
    with page.expect_response(lambda response: response.url.endswith("/action")
                              and response.request.method == "POST") as sent:
        page.get_by_role("button", name="确认发送", exact=True).tap()
    assert sent.value.ok
    expect(page.locator("#question-history")).to_contain_text(text)


def test_phone_reads_previously_opened_signed_reply_and_keeps_pending_current_question(tmp_path, browser):
    store = PilotStore(tmp_path / "phone-question-history.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    patient = store.login(invite, role="patient")
    question, signed = "合成患者原留言：请核对原计划的材料。", "合成医生原答复：当时请携带报告。"
    unseen, pending = "合成旧回复，患者没有打开。", "合成待答原文，现计划改签后仍需回复。"
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 390, "height": 728}, has_touch=True, is_mobile=True,
    ) as phone:
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        ask_phone(page, question)
        opening = answer(store, doctor, nurse, visit, signed)
        page.reload()
        with page.expect_response("**/question-answer-open") as received:
            page.get_by_role("button", name="查看留言回复", exact=True).tap()
        assert received.value.ok
        body = received.value.request.post_data_json
        assert len(body.pop("proof")) == 64 and body == opening
        assert "x-continu-receipt-scope" in received.value.request.headers
        expect(page.locator("#question-latest-reply")).to_be_focused()
        expect(page.locator("#question-latest-reply")).to_contain_text(signed)
        _, original = open_history(page)
        assert original == EMPTY
        capture(page, "signed-question-original", full_page=False)

        store.replace(doctor, visit, 1, False, plan(6))
        page.reload()
        ask_phone(page, "合成未打开回复对应的原留言。")
        answer(store, doctor, nurse, visit, unseen)
        page.reload()
        expect(page.get_by_role("button", name="查看留言回复", exact=True)).to_be_visible()
        ask_phone(page, pending)
        pending_time = page.locator("#question-history .care-message-ask time").last.get_attribute("datetime")
        assignment = store.detail(doctor, visit)["reply_draft_scope"]
        store.set_response_window(doctor, visit, 2, 0, assignment, "weekdays", "08:20", "16:10")
        page.reload()
        expect(page.locator("#patient-question-actions")).to_contain_text("08:20–16:10")
        store.replace(doctor, visit, 2, False, plan(8))
        page.reload()
        current = page.get_by_role("region", name="本次复诊安排")
        expect(current.locator('[data-appointment="day"] time')).to_have_attribute("datetime", plan(8)["appointment"])
        expect(page.locator("#question-history")).to_contain_text(pending)
        expect(page.locator("#question-history .care-message-ask time")).to_have_attribute("datetime", pending_time)
        expect(page.get_by_role("button", name="查看留言回复", exact=True)).to_have_count(0)
        expect(page.locator("#patient-question-actions")).to_contain_text("科室尚未约定处理时段")
        panel, older = open_history(page)
        previous = store.detail(patient, visit)
        assert [event["detail"] for event in previous["task"]["events"]] == [pending]
        with store.tx() as db:
            times = [row[0] for row in db.execute(
                "SELECT occurred_at FROM actions WHERE visit_id=? AND revision=1 ORDER BY sequence", (visit,),
            )]
        assert older == {"entries": [{
            "revision": 1, "question": question, "asked_at": times[0], "reply": signed,
            "signed_at": times[1], "role": "doctor", "author": "合成签发医生",
        }], "before": None}
        expect(panel.get_by_role("listitem")).to_have_count(1)
        for text in (question, signed, "合成签发医生", "原随访计划第 1 版", "签发时间（上海时间）"):
            expect(panel).to_contain_text(text)
        assert panel.locator("time").evaluate_all("nodes => nodes.map(node => node.dateTime)") == times
        expect(panel).not_to_contain_text(unseen)
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        capture(page, "signed-question-history", full_page=False)
        panel.get_by_role("button", name="核对本次复诊安排", exact=True).tap()
        expect(current.get_by_role("heading")).to_be_focused()
        expect(panel.get_by_role("listitem")).to_have_count(0)
        answer(store, doctor, nurse, visit, "合成新签回复，当前待答已处理。")
        page.reload()
        expect(page.get_by_role("button", name="查看留言回复", exact=True)).to_be_visible()
        assert open_history(page)[1] == older
        reissued = store.release_invitation(nurse, visit, 3, uuid4().hex)
        page.goto(address + "/preparation#invite=" + reissued)
        assert open_history(page)[1] == EMPTY
        store.withdraw(doctor, visit, 3)
        expect(page.locator("#patient-question-history")).to_be_hidden(timeout=10_000)


def test_old_database_keeps_current_read_receipt_without_inferring_archive_access(tmp_path):
    store = PilotStore(tmp_path / "legacy-question-history.sqlite")
    visit, invite, doctor, nurse, *_ = publish(store)
    patient = store.login(invite, role="patient")
    ask(store, patient, visit, "合成旧库留言。")
    opening = answer(store, doctor, nurse, visit, "合成旧库已读医生回复。")
    path = "/api/visits/" + visit
    with store.tx(write=True) as db:
        db.execute("DROP TRIGGER forget_question_history_on_new_access")
        db.execute("DROP TABLE followup_question_history_opens")
        patient_id = db.execute("SELECT patient_id FROM visits WHERE id=?", (visit,)).fetchone()[0]
        db.execute("INSERT INTO followup_question_reply_opens VALUES (?,?,?,?,?)",
                   (visit, 1, 2, patient_id, "2026-01-01T00:00:00+00:00"))
    app = create_pilot_app(store.path, origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as client:
        assert send(client, "/api/invite", {"code": invite}).is_success
        assert client.get(path).json()["inbox"]["opened_answer"] == 2
        store.replace(doctor, visit, 1, False, plan(5))
        assert client.get(path + "/question-history", params={"revision": 2}).json() == EMPTY
        assert send(client, path + "/question-answer-open", opening).status_code == 404
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_question_reply_opens").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM followup_question_history_opens").fetchone()[0] == 0


def test_history_paginates_and_access_ends_on_withdrawal_reissue_and_backup(tmp_path):
    store = PilotStore(tmp_path / "scoped-question-history.sqlite")
    visit, invite, doctor, nurse, doctor_id, nurse_id = publish(store)
    terminal_id, _ = store.issue_staff("合成终端", "terminal")
    patient = store.login(invite, role="patient")
    app = create_pilot_app(store.path, origin=ORIGIN)
    path = "/api/visits/" + visit
    endpoint = path + "/question-history"
    with TestClient(app, base_url=ORIGIN) as client:
        assert send(client, "/api/invite", {"code": invite}).is_success
        for index in range(7):
            ask(store, patient, visit, f"第 {index} 条合成留言。")
            opening = answer(store, doctor, nurse, visit, f"第 {index} 条合成署名回复。")
            if index == 0:
                with live_url(store.path, "--pilot") as second, ThreadPoolExecutor(max_workers=2) as pool:
                    route = path + "/question-answer-open"
                    state = client.get(path, headers=PATIENT_PAGE).json()
                    scope = state["report_receipt_scope"]
                    body = {**opening, "proof": state["inbox"]["answer_open_proof"]}
                    local = pool.submit(record_open, client, path, opening, scope=scope)
                    remote = pool.submit(httpx.post, second + route, json=body,
                                         headers={"Origin": second, "X-Continu-Receipt-Scope": scope},
                                         cookies=dict(client.cookies))
                    responses = [local.result(), remote.result()]
                assert all(response.json() == {"opened": True} for response in responses)
            else:
                assert record_open(client, path, opening).is_success
            if index in (2, 6):
                store.replace(doctor, visit, int(opening["revision"]), False, plan(5 + index))
        assert client.get(endpoint, params={"revision": 2}).status_code == 409
        first = client.get(endpoint, params={"revision": 3})
        assert first.headers["Cache-Control"] == "no-store"
        assert [entry["reply"] for entry in first.json()["entries"]] == [
            f"第 {index} 条合成署名回复。" for index in (6, 5, 4, 3, 2)
        ]
        cursor = first.json()["before"]
        assert cursor == "1:6"
        more = client.get(endpoint, params={"revision": 3, "before": cursor}).json()
        assert [entry["revision"] for entry in more["entries"]] == [1, 1]
        assert [entry["question"] for entry in more["entries"]] == ["第 1 条合成留言。", "第 0 条合成留言。"]
        assert more["before"] is None
        for bad in ("old", "2:0", "3:2"):
            assert client.get(endpoint, params={"revision": 3, "before": bad}).status_code == 400
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_question_history_opens").fetchone()[0] == 7
            assert db.execute("SELECT count(*) FROM followup_question_reply_opens").fetchone()[0] == 7
        another = publish(store)[0]
        assert client.get("/api/visits/" + another + "/question-history", params={"revision": 1}).status_code == 404
        backup = tmp_path / "backup.sqlite"
        store.backup(backup)
        archived = PilotStore(backup)
        with archived.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_question_history_opens").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM followup_question_reply_opens").fetchone()[0] == 7
        with TestClient(create_pilot_app(backup, origin=ORIGIN), base_url=ORIGIN) as recovered:
            assert send(recovered, "/api/invite", {"code": invite}).status_code == 401
            assert recovered.get(endpoint, params={"revision": 3}).status_code == 401
            terminal = archived.login(archived.rotate_coordinator(terminal_id))
            terminal_row = next(item for item in archived.terminal_status(terminal)["visits"] if item["id"] == visit)
            archived.review_recovery(terminal, visit, terminal_row["recovery"]["basis"], "resume", uuid4().hex)
            repaired_doctor = archived.login(archived.rotate_coordinator(doctor_id))
            repaired_nurse = archived.login(archived.rotate_coordinator(nurse_id))
            basis = archived.detail(repaired_doctor, visit)["recovery"]["basis"]
            archived.replace(repaired_doctor, visit, 3, True, plan(14), recovery_basis=basis)
            new_invite = archived.release_invitation(repaired_nurse, visit, 4, uuid4().hex)
            assert send(recovered, "/api/invite", {"code": new_invite}).is_success
            assert recovered.get(endpoint, params={"revision": 4}).json() == EMPTY

        store.withdraw(doctor, visit, 3)
        assert client.get(endpoint, params={"revision": 3}).status_code == 409
        store.replace(doctor, visit, 3, True, plan(15))
        assert len(client.get(endpoint, params={"revision": 4}).json()["entries"]) == 5
        ask(store, patient, visit, "换发前发送的当前合成留言。")
        opening = answer(store, doctor, nurse, visit, "换发时仍是当前版的合成回复。")
        old_scope = client.get(path).json()["report_receipt_scope"]
        assert record_open(client, path, opening, scope=old_scope).is_success
        renewed = store.release_invitation(nurse, visit, 4, uuid4().hex)
        assert client.get(endpoint, params={"revision": 4}).status_code == 401
        assert send(client, "/api/invite", {"code": invite}).status_code == 401
        assert send(client, "/api/invite", {"code": renewed}).is_success
        assert client.get(endpoint, params={"revision": 4}).json() == EMPTY
        assert client.get(endpoint, params={"revision": 4},
                          headers={"X-Continu-Receipt-Scope": old_scope}).status_code == 409
        assert record_open(client, path, opening, scope=old_scope).status_code == 409
        assert send(client, path + "/question-answer-open", opening).is_success
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_question_history_opens").fetchone()[0] == 0
        assert record_open(client, path, opening).is_success
        store.replace(doctor, visit, 4, False, plan(17))
        recent = client.get(endpoint, params={"revision": 5}).json()
        assert [entry["reply"] for entry in recent["entries"]] == ["换发时仍是当前版的合成回复。"]


def test_hospital_question_history_rechecks_the_current_binding_without_fetching_appointments(tmp_path):
    store = PilotStore(tmp_path / "bound-question-history.sqlite")
    day = plan(4)["appointment"]
    external_reads = 0

    def upstream(*_args):
        nonlocal external_reads
        external_reads += 1
        return 200, hospital_bundle(day)

    with stub_api(upstream) as origin:
        hospital = HospitalReader(origin)
        authority = read_visit(hospital, "TEST-A")
        app = create_pilot_app(store.path, origin=ORIGIN, hospital=hospital)
        visit, invite, doctor, nurse, doctor_id, nurse_id = publish(store, authority)
        patient = store.login(invite, role="patient")
        path = "/api/visits/" + visit
        endpoint = path + "/question-history"
        with TestClient(app, base_url=ORIGIN) as client:
            assert send(client, "/api/invite", {"code": invite}).is_success
            ask(store, patient, visit, "同一院内合成患者的原留言。")
            opening = answer(store, doctor, nurse, visit, "同一院内合成患者收到的答复。")
            assert record_open(client, path, opening).is_success
            day = plan(6)["appointment"]
            store.replace(doctor, visit, 1, False, plan(6), read_visit(hospital, "TEST-A"))
            before = external_reads
            allowed = client.get(endpoint, params={"revision": 2}).json()
            assert len(allowed["entries"]) == 1
            assert external_reads == before
            for actor in (doctor_id, nurse_id):
                store.set_hospital_scope(actor, authority["namespace"], "TEST-A", "")
                assert client.get(endpoint, params={"revision": 2}).json() == EMPTY
                store.set_hospital_scope(actor, authority["namespace"], "TEST-A", "合成医院患者")
                assert client.get(endpoint, params={"revision": 2}).json() == allowed
            with TestClient(create_pilot_app(store.path, origin=ORIGIN), base_url=ORIGIN) as wrong_source:
                assert send(wrong_source, "/api/invite", {"code": invite}).is_success
                assert wrong_source.get(endpoint, params={"revision": 2}).json() == EMPTY
            assert external_reads == before
