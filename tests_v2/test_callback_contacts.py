from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from test_browser import browser as browser  # noqa: PLC0414 — shared browser fixture
from test_browser import capture, voice_browser_server
from test_followup_cadence import act, status
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared clock fixture
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414 — shared fixture
from test_followup_team import reassign
from test_followup_team import team as team  # noqa: PLC0414 — required by controlled team
from test_patient_discharge import send
from test_patient_entry import team_case

from continucare_v2.pilot_callback_contacts import CallbackContacts

NUMBER = "01055558123"


def phone_request(client, path):
    state = client.get(path).json()
    task = next(task for task in status(client, path)["tasks"] if task["kind"] == "contact" and not task["closed_at"])
    return {"revision": str(state["revision"]), "task": task["id"], "basis": task["basis"],
            "assignment": state["reply_draft_scope"]}


def consent_settings(generation="0", action="save", number=NUMBER, consent="1"):
    return {"revision": "1", "generation": generation, "request_id": uuid4().hex, "action": action,
            "number": number, "consent": consent}


@pytest.mark.parametrize("withdrawn", [False, True], ids=["retry-dials", "withdrawn-prevents-dial"])
def test_next_shift_can_retry_dialing_without_reusing_a_slow_consent_check(browser, cadence, monkeypatch, withdrawn):
    fields, move, scheduler = cadence
    store = scheduler.store
    now = move(0, 8)
    visit, _, invite, nurse, _, _ = team_case(store, now.date(), scheduler, fields)
    patient = store.login(invite)
    store.detail(patient, visit)
    successor, nurse_key = store.issue_staff("合成接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    terminal = store.login(terminal_key)

    class ContactClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_callback_contacts.datetime", ContactClock)
    contacts = CallbackContacts(store)
    assert contacts.write(patient, visit, 1, 0, uuid4().hex, action="save", value=NUMBER, consent="1")["can_save"]
    now = move(0, 17)
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.plan_callback(nurse, visit, task["id"], fields["starts"] + "T17:30", uuid4().hex, task["basis"])
    now = move(0, 17, 30)
    handoff = store.terminal_status(terminal)["visits"][0]
    store.terminal_reassign(terminal, visit, "nurse", successor, handoff["nurse_basis"], uuid4().hex)

    with (
        voice_browser_server(store.path, None) as origin,
        browser.new_context(viewport={"width": 320, "height": 844}, has_touch=True) as mobile,
    ):
        desk = mobile.new_page()
        desk.goto(origin + "/preparation")
        desk.get_by_label("访问码", exact=True).fill(nurse_key)
        desk.get_by_role("button", name="进入工作区").click()
        desk.get_by_role("button", name="验收用随访", exact=False).click()
        open_task = desk.get_by_role("region", name="请电话核对近况")
        open_task.get_by_text("查看患者回访号码", exact=True).click()
        dial = open_task.get_by_role("button", name="核对并拨打 " + NUMBER, exact=True)
        expect(dial).to_be_visible()
        desk.evaluate("""() => {
          const live = window.fetch;
          window.dialTargets = [];
          window.dialChecks = 0;
          document.addEventListener('click', event => {
            const link = event.target.closest('a');
            if (link?.protocol === 'tel:') {
              event.preventDefault();
              window.dialTargets.push(link.href);
            }
          }, true);
          window.fetch = async (path, options) => {
            if (!path.endsWith('/cadence/callback-phone')) return live(path, options);
            const call = ++window.dialChecks;
            const response = await live(path, options);
            if (call === 1) {
              await new Promise(resolve => {
                const wait = () => {
                  if (navigator.userActivation?.isActive) setTimeout(wait, 50);
                  else {
                    console.info('synthetic-dial-activation-expired');
                    resolve();
                  }
                };
                wait();
              });
            }
            return response;
          };
        }""")
        with desk.expect_console_message(lambda entry: entry.text == "synthetic-dial-activation-expired", timeout=12_000):
            dial.click()
        expect(open_task.get_by_text("刚核对的号码", exact=False)).to_be_visible()
        assert desk.evaluate("window.dialTargets") == []
        retry = open_task.get_by_role("button", name="重新核对并拨打", exact=True)
        expect(retry).to_be_visible()
        expect(retry).to_be_focused()
        assert retry.evaluate("control => control.getBoundingClientRect().height") >= 44
        if withdrawn:
            assert contacts.write(patient, visit, 1, 1, uuid4().hex, action="revoke", value="", consent="")["ending"] is None
        retry.click()
        if withdrawn:
            expect(open_task.get_by_text("号码或授权已有变化。请收起后重新查看。", exact=True)).to_be_visible()
            expect(retry).to_have_count(0)
            assert NUMBER not in open_task.inner_text()
        else:
            expect(retry).to_have_count(0)
        assert desk.evaluate("window.dialTargets") == ([] if withdrawn else ["tel:" + NUMBER])
        assert desk.evaluate("window.dialChecks") == 2
        assert desk.evaluate("document.documentElement.scrollWidth === innerWidth")
    with store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_cadence_actions WHERE task_id=?", (task["id"],)).fetchone()[0] == 1


def test_callback_number_is_scoped_revocable_and_missing_from_backup(team_on_controlled_clock, cadence, monkeypatch, tmp_path):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team_on_controlled_clock
    fields, move, scheduler = cadence
    now = move(0, 8)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_callback_contacts.datetime", Clock)
    setting = path + "/callback-contact"
    lookup = path + "/cadence/callback-phone"
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    assert patient.get(setting).json() == {"generation": 0, "ending": None, "expires_at": None, "can_save": True}
    intent = consent_settings(number="010-55558123")
    assert send(patient, setting, {**intent, "consent": ""}).status_code == 400
    assert send(patient, setting, {**intent, "number": "tel:01055558123"}).status_code == 400
    saved = send(patient, setting, intent)
    assert saved.is_success and saved.json()["ending"] == NUMBER[-4:] and NUMBER not in saved.text
    assert send(patient, setting, intent).json() == saved.json()
    assert send(patient, setting, {**intent, "number": "01055550145"}).status_code == 409
    snapshot = tmp_path / "callback-scrubbed.sqlite"
    scheduler.store.backup(snapshot)
    assert NUMBER.encode() not in snapshot.read_bytes()

    now = move(0, 17, 1)
    proof = phone_request(nurse, path)
    for client in (patient, doctor, terminal):
        denied = send(client, lookup, proof)
        assert denied.status_code == 403 and NUMBER not in denied.text
    for client in (nurse, doctor, terminal):
        assert client.get(setting).status_code == 403
    assert send(nurse, lookup, {**proof, "task": uuid4().hex}).status_code == 409
    number = send(nurse, lookup, proof)
    assert number.json() == {"telephone": NUMBER}
    assert number.headers["cache-control"] == "no-store"
    assert all(NUMBER not in client.get(url).text for client, url in (
        (nurse, path), (nurse, path + "/cadence"), (nurse, "/api/visits"), (terminal, "/api/terminal"),
    ))

    successor_id, successor = provision("nurse", "合成交班后的护士")
    with successor:
        assert send(successor, lookup, proof).status_code == 404
        assert reassign(terminal, visit, "nurse", successor_id).is_success
        next_proof = phone_request(successor, path)
        assert send(nurse, lookup, proof).status_code == 404
        assert send(successor, lookup, proof).status_code == 409
        assert send(successor, lookup, next_proof).json() == {"telephone": NUMBER}
        revoke = consent_settings("1", "revoke", "", "")
        assert send(patient, setting, revoke).json()["ending"] is None
        assert send(successor, lookup, next_proof).json() == {"telephone": None}
        assert send(patient, setting, intent).status_code == 409

        fresh = consent_settings("2")
        assert send(patient, setting, fresh).is_success
        now = move(31, 17, 1, tick=False)
        assert send(successor, lookup, next_proof).json() == {"telephone": None}
        now = move(0, 17, 1, tick=False)
        assert send(successor, lookup, next_proof).json() == {"telephone": None}
        scheduler.tick(now)
        with scheduler.store.tx() as db:
            row = db.execute("SELECT number,generation FROM followup_callback_contacts WHERE visit_id=?", (visit,)).fetchone()
            assert tuple(row) == (None, 4)
            assert db.execute("SELECT count(*) FROM access_events WHERE action LIKE ?", ("%" + NUMBER + "%",)).fetchone()[0] == 0


def test_reissued_invitation_and_closed_callback_require_a_new_authorized_read(team_on_controlled_clock, cadence, monkeypatch):
    patient, nurse, doctor, _, path, visit, *_ = team_on_controlled_clock
    fields, move, scheduler = cadence
    now = move(0, 8)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_callback_contacts.datetime", Clock)
    setting = path + "/callback-contact"
    lookup = path + "/cadence/callback-phone"
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    first = consent_settings()
    assert send(patient, setting, first).is_success
    now = move(0, 17, 1)
    proof = phone_request(nurse, path)
    assert send(nurse, lookup, proof).json()["telephone"] == NUMBER
    reissued = send(nurse, path + "/deliver", {"revision": "1", "request_id": uuid4().hex})
    assert reissued.is_success and reissued.json()["access_code"]
    assert send(patient, setting, first).status_code == 401
    assert send(nurse, lookup, proof).json()["telephone"] is None
    assert send(patient, "/api/invite", {"code": reissued.json()["access_code"]}).is_success
    assert patient.get(setting).json()["ending"] is None
    assert send(patient, setting, first).status_code == 409
    assert send(patient, setting, consent_settings("2")).is_success
    current = next(task for task in status(nurse, path)["tasks"] if task["id"] == proof["task"])
    assert act(nurse, path, current, "contacted").is_success
    assert send(nurse, lookup, proof).status_code == 409
    assert send(doctor, path + "/cancel", {"revision": "1"}).is_success
    with scheduler.store.tx() as db:
        number = db.execute("SELECT number FROM followup_callback_contacts WHERE visit_id=?", (visit,)).fetchone()
        assert number["number"] is None


def test_patient_can_allow_and_withdraw_callback_contact_on_a_phone(browser, cadence, monkeypatch):
    fields, move, scheduler = cadence
    store = scheduler.store
    now = move(0, 8)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_callback_contacts.datetime", Clock)
    _, doctor_key = store.issue_staff("合成出院医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成回访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "回访号码合成患者", "instruction": "合成出院准备。",
        "provenance": "合成签署纸面计划", "appointment": (now.date() + timedelta(days=5)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    scheduler.sign(doctor, visit, fields)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 844}, has_touch=True) as mobile,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as nursing,
    ):
        patient = mobile.new_page()
        patient.goto(address + "/preparation#invite=" + invite)
        patient.get_by_text("我的回访号码", exact=True).click()
        panel = patient.locator(".callback-contact-settings")
        editor = panel.get_by_label("可接听回访的号码")
        editor.fill("010-55558123")
        submit = panel.get_by_role("button", name="保存回访号码")
        submit.click()
        expect(panel.get_by_label("我同意本次随访护士使用这个号码回拨")).to_be_focused()
        panel.get_by_label("我同意本次随访护士使用这个号码回拨").check()
        with patient.expect_response("**/callback-contact") as saved:
            submit.click()
        assert saved.value.ok
        expect(panel.get_by_text("回访号码已保存。", exact=True)).to_be_visible()
        expect(panel.get_by_text("8123", exact=True)).to_be_visible()
        assert NUMBER not in panel.inner_text()
        capture(patient, "patient-saves-own-consent-and-sees-only-the-ending", full_page=False)

        now = move(0, 17, 1)
        desk = nursing.new_page()
        desk.goto(address + "/preparation?visit=" + visit)
        desk.get_by_label("访问码", exact=True).fill(nurse_key)
        desk.get_by_role("button", name="进入工作区").click()
        task = desk.get_by_role("region", name="请电话核对近况")
        expose = task.get_by_text("查看患者回访号码", exact=True)
        assert NUMBER not in task.inner_text()
        expose.click()
        number = task.get_by_role("button", name="核对并拨打 " + NUMBER, exact=True)
        expect(number).to_be_visible()
        capture(desk, "nurse-gets-callable-number-in-current-paper-case", full_page=False)
        desk.evaluate("""() => {
          window.calledInExercise = [];
          document.addEventListener("click", event => {
            const link = event.target.closest("a");
            if (link?.protocol === "tel:") {
              event.preventDefault();
              window.calledInExercise.push(link.href);
            }
          }, true);
        }""")
        changed = mobile.request.post(address + "/api/visits/" + visit + "/callback-contact", headers={"Origin": address},
                                      data=consent_settings("1", number="01055550145"))
        assert changed.ok
        number.click()
        expect(task.get_by_text("号码或授权已有变化。请收起后重新查看。", exact=True)).to_be_visible()
        assert not desk.evaluate("window.calledInExercise")
        expose.click()
        expect(number).to_have_count(0)
        patient.bring_to_front()
        panel.get_by_role("button", name="撤回回访号码").click()
        expect(panel.get_by_text("回访设置或随访安排有更新，请重新核对。", exact=True)).to_be_visible()
        panel.get_by_role("button", name="撤回回访号码").click()
        expect(panel.get_by_text("回访号码已撤回。", exact=True)).to_be_visible()
        desk.bring_to_front()
        expose.click()
        expect(task.get_by_text("患者暂未提供可用回访号码。", exact=True)).to_be_visible()
        expect(number).to_have_count(0)
        assert patient.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert desk.evaluate("document.documentElement.scrollWidth <= innerWidth")
