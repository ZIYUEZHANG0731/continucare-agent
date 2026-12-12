import base64
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest
from playwright.sync_api import expect, sync_playwright
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared clock fixture

from continucare_v2.pilot_store import PilotStore, local_day


@contextmanager
def live_url(database, *flags):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    address = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [sys.executable, "-m", "continucare_v2", "--port", str(port), "--db", str(database), *flags],
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                pytest.fail("Local demo server exited during startup")
            try:
                with urlopen(address, timeout=1) as response:
                    if response.status == 200:
                        break
            except (TimeoutError, URLError):
                time.sleep(0.03)
        else:
            pytest.fail("Local demo server did not become ready")
        yield address
    finally:
        process.terminate()
        process.wait(timeout=5)


@pytest.fixture(scope="module")
def demo_url(tmp_path_factory):
    with live_url(tmp_path_factory.mktemp("browser") / "demo.sqlite") as address:
        yield address


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        engine = playwright.webkit if os.environ.get("CONTINUCARE_V2_BROWSER_ENGINE") == "webkit" else playwright.chromium
        with engine.launch() as browser:
            yield browser


def test_terminal_appointment_signal_updates_without_displacing_an_edit(tmp_path, browser):
    from uuid import uuid4

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader

    store = PilotStore(tmp_path / "terminal-appointment.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成当班护士", "nurse")
    _, terminal_key = store.issue_staff("合成医院终端", "terminal")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=4)).isoformat()
    code = 200
    reads = []
    unrounded_slot = "09:43"

    def hospital(_method, path, _body, _headers):
        reads.append(path)
        return code, hospital_bundle(day, unrounded_slot) if code == 200 else {}

    with stub_api(hospital) as upstream:
        for principal in (doctor_id, nurse_id):
            store.set_hospital_scope(principal, hospital_namespace(upstream), "TEST-A", "病例姓名不显示")
        bound = read_visit(HospitalReader(upstream), "TEST-A")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "病例姓名不显示", "instruction": "合成准备材料。",
            "provenance": "院内预约 · " + bound["reference"], "appointment": day, "contact": "010-55550123",
        }, uuid4().hex, bound, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        server_reader = HospitalReader(upstream)
        with (
            voice_browser_server(store.path, None, hospital=server_reader) as address,
            browser.new_context(viewport={"width": 320, "height": 844}, has_touch=True) as terminal,
            browser.new_context() as patient,
        ):
            desk = terminal.new_page()
            desk.goto(address + "/preparation")
            desk.get_by_label("访问码", exact=True).fill(terminal_key)
            desk.get_by_role("button", name="进入工作区").click()
            signal = desk.locator("#terminal-appointment-read")
            expect(signal).to_have_text("近 15 分钟暂无院内预约读取记录。")
            assert len(reads) == 1

            page = patient.new_page()
            page.goto(address + "/preparation#invite=" + invite)
            expect(page.locator("#followup-appointment-source")).to_contain_text("院内预约")
            desk.bring_to_front()
            expect(signal).to_contain_text("最近一次院内预约读取收到了响应", timeout=8500)
            search = desk.get_by_label("随访编号", exact=True)
            search.fill("012345")
            search.evaluate("node => { node.setSelectionRange(1, 4); window.originalSearch = node; }")
            code = 503
            url = address + "/api/visits/" + visit + "/appointment?revision=1"
            response = patient.request.get(url)
            assert response.ok and response.json()["appointment_status"] == "unavailable"
            count = len(reads)
            expect(signal).to_contain_text("最近一次院内预约读取未完成", timeout=8500)
            expect(search).to_be_focused()
            assert search.evaluate("node => node === window.originalSearch && node.selectionStart === 1 && node.selectionEnd === 4")
            expect(search).to_have_value("012345")
            assert len(reads) == count
            capture(desk, "terminal-displays-read-failure-without-losing-draft", full_page=False)

            code = 200
            assert patient.request.get(url).json()["appointment_status"] == "current"
            expect(signal).to_contain_text("最近一次院内预约读取收到了响应", timeout=8500)
            assert all(secret not in desk.locator("body").inner_text() for secret in ("TEST-A", unrounded_slot, "病例姓名不显示"))
            assert desk.evaluate("document.documentElement.scrollWidth <= innerWidth")


def capture(page, name, *, full_page=True):
    report = os.environ.get("CONTINUCARE_V2_BROWSER_EVIDENCE")
    if report:
        path = Path(report)
        path.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=path / (name + ".png"), full_page=full_page)


def interrupt_report(page, endpoint, *, lose_receipt=False):
    page.evaluate("""({ endpoint, loseReceipt }) => {
      const fetchNow = window.fetch;
      let saved = false;
      window.fetch = async (url, options) => {
        const isReport = options?.method === "POST" && url.endsWith(endpoint);
        if (saved && !options?.method && url.endsWith("/checkins")) {
          window.fetch = fetchNow;
          throw new TypeError("synthetic read disconnect");
        }
        const response = await fetchNow(url, options);
        if (isReport && response.ok) {
          if (loseReceipt) {
            window.fetch = fetchNow;
            window.syntheticStoredReport = (await response.json()).id;
            return new Response("{", { status: response.status });
          }
          saved = true;
        }
        return response;
      };
    }""", {"endpoint": endpoint, "loseReceipt": lose_receipt})


@contextmanager
def voice_browser_server(database, voice, *, hospital=None, enable_his_evidence=False, ocr=None, push_transport=None,
                         browser_ocr_assets=None, enable_guide_improvements=False, evidence_planning=None):
    from threading import Thread

    from uvicorn import Config, Server

    from continucare_v2.pilot import create_pilot_app

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_pilot_app(
            database, origin=address, voice=voice, hospital=hospital, enable_his_evidence=enable_his_evidence, ocr=ocr,
            push_transport=push_transport, browser_ocr_assets=browser_ocr_assets,
            enable_guide_improvements=enable_guide_improvements, evidence_planning=evidence_planning,
        )
        server = Server(Config(app, log_level="warning"))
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


SYNTHETIC_MIC = """() => {
  window.syntheticStoppedTracks = 0;
  Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: {
    getUserMedia: async () => {
      if (window.syntheticMicDenied) throw new DOMException("Synthetic denial", "NotAllowedError");
      return { getTracks: () => [{ stop: () => { window.syntheticStoppedTracks++; } }] };
    },
  } });
  function connectable() { return { connect: destination => destination }; }
  window.AudioContext = class {
    constructor() {
      this.state = "running";
      this.sampleRate = 16000;
      this.audioWorklet = { addModule: async () => {
        if (window.syntheticHoldAudioModule) await new Promise(resolve => {
          window.releaseAudioModule = resolve;
          document.documentElement.dataset.audioModuleHeld = "true";
        });
      } };
      this.destination = {};
    }
    async close() { this.state = "closed"; }
    async resume() {}
    createMediaStreamSource() { return connectable(); }
    createGain() { return { ...connectable(), gain: { value: 1 } }; }
  };
  window.AudioWorkletNode = class {
    constructor() {
      this.port = { postMessage: () => queueMicrotask(() => {
        this.port.onmessage({ data: new Int16Array(3200).fill(256) });
        this.port.onmessage({ data: null });
      }) };
    }
    connect(destination) { return destination; }
  };
}"""


def test_voice_drafts_stay_on_their_original_patient_and_staff_forms(tmp_path, browser):
    from uuid import uuid4

    from test_voice import SyntheticVoice

    store = PilotStore(tmp_path / "voice-browser.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成语音病例", "instruction": "合成出院计划。",
        "provenance": "合成签署", "appointment": (local_day() + timedelta(days=3)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    access = store.release_invitation(nurse, visit, 1, uuid4().hex)
    voice = SyntheticVoice()
    with (
        voice_browser_server(store.path, voice) as address,
        browser.new_context(viewport={"width": 320, "height": 640}) as phone,
        browser.new_context(viewport={"width": 1280, "height": 900}) as desk,
    ):
        errors = []
        for context in (phone, desk):
            context.add_init_script("(" + SYNTHETIC_MIC + ")()")

        def open_page(context, path):
            page = context.new_page()
            page.on("pageerror", lambda problem: errors.append(str(problem)))
            page.goto(address + path)
            return page

        def capture_clip(page, kind, form, *, held=False):
            form.get_by_role("button", name="语音输入", exact=True).press("Enter")
            expect(form.get_by_role("button", name="停止并转写")).to_be_visible()
            with page.expect_response("**/voice/1/" + kind) as received:
                form.get_by_role("button", name="停止并转写").press("Enter")
            assert received.value.ok
            if not held:
                assert received.value.json()["text"] == voice.text
            return received.value

        patient = open_page(phone, "/preparation#invite=" + access)
        report = patient.locator("#patient-checkin-form")
        intake = report.get_by_label("想告诉护士的变化")
        intake.fill("患者原稿。")
        report.get_by_label("和上次比怎么样？").select_option("same")
        patient.evaluate("window.syntheticMicDenied = true")
        report.get_by_role("button", name="语音输入", exact=True).press("Enter")
        expect(report.get_by_text("麦克风暂不可用", exact=False)).to_be_visible()
        expect(intake).to_have_value("患者原稿。")

        patient.evaluate("window.syntheticMicDenied = false")
        intake.evaluate("node => node.setSelectionRange(2, 4)")
        clip = capture_clip(patient, "checkin", report)
        assert clip.request.headers["x-voice-day"] == local_day().isoformat()
        expect(intake).to_have_value("患者原稿。")
        expect(report.get_by_label("核对转写文字")).to_have_value(voice.text)
        expect(report.get_by_role("button", name="提交近况")).to_be_disabled()
        report.evaluate("form => form.requestSubmit()")
        expect(report.get_by_text("请先插入转写文字或取消语音，再提交。")).to_be_visible()
        report.get_by_label("核对转写文字").fill("昨晚九点。")
        capture(patient, "patient-reviews-dictation-before-inserting", full_page=False)
        report.get_by_role("button", name="插入草稿").press("Enter")
        expect(intake).to_have_value("患者昨晚九点。原稿。")
        expect(intake).to_be_focused()
        expect(report.get_by_label("和上次比怎么样？")).to_have_value("same")
        assert patient.evaluate("window.syntheticStoppedTracks > 0")
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (visit,)).fetchone()[0] == 0
        with patient.expect_response("**/checkins") as submitted:
            report.get_by_role("button", name="提交近况").click()
        assert submitted.value.ok
        expect(patient.locator("#checkin-" + submitted.value.json()["id"])).to_be_focused()

        patient.get_by_role("button", name="给随访护士留言").click()
        patient.get_by_label("想请护士确认什么？").fill("这是语音测试的合成问单。")
        with patient.expect_response("**/action") as asked:
            patient.get_by_role("button", name="确认发送", exact=True).click()
        assert asked.value.ok
        store.escalate(nurse, visit, 1, 1)

        clinician = open_page(desk, "/preparation?visit=" + visit)
        clinician.get_by_label("访问码", exact=True).fill(doctor_key)
        clinician.get_by_role("button", name="进入工作区").click()
        work = clinician.locator("#staff-question-work form")
        reply = work.get_by_label("发给患者的回复")
        reply.fill("医生手写。")
        clip = capture_clip(clinician, "question", work)
        assert clip.request.headers["x-voice-version"] == "1"
        expect(reply).to_have_value("医生手写。")
        work.get_by_label("核对转写文字").fill("请核对时间。")
        work.get_by_role("button", name="插入草稿").press("Enter")
        expect(reply).to_have_value("医生手写。请核对时间。")
        expect(reply).to_be_focused()

        clinician.evaluate("""() => {
          const originalFetch = window.fetch;
          window.fetch = async (url, options) => {
            const response = await originalFetch(url, options);
            if (!url.endsWith("/voice/1/question")) return response;
            return new Promise(resolve => {
              window.releaseVoice = () => resolve(response);
              document.documentElement.dataset.voiceHeld = "true";
            });
          };
        }""")
        capture_clip(clinician, "question", work, held=True)
        expect(clinician.locator("html")).to_have_attribute("data-voice-held", "true")
        expect(work.get_by_role("button", name="发送给患者")).to_be_disabled()
        work.evaluate("form => form.requestSubmit()")
        expect(work.get_by_text("请先插入转写文字或取消语音，再提交。")).to_be_visible()
        store.advance(doctor, visit, 1, 1, uuid4().hex, "answer", "这是另一端保存的合成答复。")
        expect(clinician.locator("#staff-question-destination")).to_contain_text("已有回复", timeout=8500)
        clinician.evaluate("""async () => {
          window.releaseVoice();
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }""")
        expect(work.get_by_label("核对转写文字")).not_to_be_visible()
        expect(work.get_by_role("button", name="发送给患者")).to_be_disabled()
        expect(reply).to_have_value("医生手写。请核对时间。")

        patient.bring_to_front()
        patient.evaluate("""() => {
          window.syntheticHoldAudioModule = true;
          const originalFetch = window.fetch;
          window.fetch = (url, options) => {
            if (url !== "/api/logout") return originalFetch(url, options);
            return new Promise(resolve => {
              window.releaseLogout = () => resolve(originalFetch(url, options));
              document.documentElement.dataset.logoutHeld = "true";
            });
          };
        }""")
        report.get_by_role("button", name="语音输入", exact=True).press("Enter")
        expect(patient.locator("html")).to_have_attribute("data-audio-module-held", "true")
        before_logout = patient.evaluate("window.syntheticStoppedTracks")
        patient.get_by_role("button", name="退出", exact=True).click()
        expect(patient.locator("html")).to_have_attribute("data-logout-held", "true")
        assert patient.evaluate("window.syntheticStoppedTracks") > before_logout
        patient.evaluate("window.releaseAudioModule(); window.releaseLogout()")
        expect(patient.get_by_label("访问码", exact=True)).to_be_visible()
        assert not errors
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM actions WHERE visit_id=? AND action='answer'", (visit,)).fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (visit,)).fetchone()[0] == 1


def test_scheduled_followup_journey_in_browser(tmp_path, browser, monkeypatch):
    from contextlib import ExitStack
    from datetime import datetime
    from threading import Thread

    from test_device_reminders import FakePush, subscription
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle
    from uvicorn import Config, Server

    from continucare_v2.discharge import hospital_namespace
    from continucare_v2.handoff import HospitalReader
    from continucare_v2.pilot import create_pilot_app
    from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence, stamp
    from continucare_v2.pilot_push import DeviceReminders

    database = tmp_path / "cadence-browser.sqlite"
    store = PilotStore(database)
    doctor_id, doctor_key = store.issue_staff("演练医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("演练护士", "nurse")
    backup_id, backup_key = store.issue_staff("接班护士", "nurse")
    _, terminal_key = store.issue_staff("演练运维", "terminal")
    first = local_day()
    now = datetime.combine(first, datetime.min.time(), SHANGHAI).replace(hour=8)
    scheduler = FollowupCadence(store)
    push = FakePush()
    reminders = None
    errors = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_cadence.datetime", Clock)
    monkeypatch.setattr("continucare_v2.pilot_store.datetime", Clock)
    monkeypatch.setattr("continucare_v2.pilot_push.datetime", Clock)
    monkeypatch.setattr("continucare_v2.pilot_store.utc_now", lambda: stamp(now))

    def advance(day, hour, minute=0):
        nonlocal now
        now = datetime.combine(first + timedelta(days=day), datetime.min.time(), SHANGHAI).replace(hour=hour, minute=minute)
        scheduler.tick()
        if reminders:
            reminders.dispatch(now)

    with (
        stub_api(lambda *_: (200, hospital_bundle((first + timedelta(days=4)).isoformat()))) as hospital,
        socket.socket() as listener,
        ExitStack() as resources,
    ):
        for user in (doctor_id, nurse_id, backup_id):
            store.set_hospital_scope(user, hospital_namespace(hospital), "TEST-A", "合成随访患者")
        listener.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_pilot_app(database, origin=address, hospital=HospitalReader(hospital), push_transport=push)
        reminders = DeviceReminders(store, push, address)
        server = Server(Config(app, log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()

        def shutdown():
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()

        resources.callback(shutdown)
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started

        def visit_page(width, height, credential=None):
            context = browser.new_context(viewport={"width": width, "height": height}, has_touch=width < 800)
            resources.callback(context.close)
            page = context.new_page()
            page.on("pageerror", lambda problem: errors.append(problem.stack or str(problem)))
            if credential:
                page.goto(address)
                page.get_by_label("访问码", exact=True).fill(credential)
                page.get_by_role("button", name="进入工作区").click()
            return context, page

        _, doctor = visit_page(1280, 900, doctor_key)
        doctor.get_by_label("随访名册").select_option(label="合成随访患者")
        doctor.get_by_role("button", name="读取院内预约").click()
        doctor.locator("#hospital-nurse").select_option(label="演练护士")
        doctor.get_by_label("给患者的准备说明", exact=True).fill("请带上出院小结。")
        doctor.get_by_label("随访电话与接听时段").fill("010-55550123，工作日 9–17 点")
        doctor.get_by_role("button", name="签署并交给护士").click()
        doctor.get_by_text("设定出院签到", exact=True).click()
        doctor.set_viewport_size({"width": 320, "height": 900})
        assert doctor.evaluate("document.documentElement.scrollWidth <= innerWidth")
        doctor.set_viewport_size({"width": 1280, "height": 900})
        doctor.get_by_label("最后一天").fill((first + timedelta(days=4)).isoformat())
        doctor.get_by_label("连续自报变差时").select_option("2")
        doctor.get_by_role("button", name="更新计划", exact=True).click()
        expect(doctor.get_by_label("最后一天")).to_have_value((first + timedelta(days=4)).isoformat())
        doctor.get_by_role("button", name="签署签到安排").click()
        expect(doctor.get_by_text("调整签到安排", exact=True)).to_be_visible()

        _, nurse = visit_page(390, 844, nurse_key)
        nurse.get_by_role("button", name="合成随访患者", exact=False).click()
        nurse.get_by_role("button", name="生成患者邀请", exact=True).click()
        url = nurse.get_by_label("患者邀请链接").input_value()
        patient_code = url.split("#invite=", 1)[1]
        nurse.get_by_role("button", name="返回计划列表").click()
        phone_context, patient = visit_page(390, 844)
        demo_subscription = subscription()
        phone_context.add_init_script(
            """
            (() => {
              const raw = SUBSCRIPTION;
              const storageKey = "synthetic-push-enrolled";
              const current = {
                toJSON: () => ({endpoint: raw.endpoint, keys: {p256dh: raw.p256dh, auth: raw.auth}}),
                unsubscribe: async () => { localStorage.removeItem(storageKey); return true; },
              };
              const manager = {
                getSubscription: async () => localStorage.getItem(storageKey) && current || undefined,
                subscribe: async () => {
                  localStorage.setItem(storageKey, "true");
                  return current;
                },
              };
              Object.defineProperty(window, "Notification", {configurable: true, value: {permission: "granted"}});
              Object.defineProperty(ServiceWorkerRegistration.prototype, "pushManager", {get: () => manager});
            })();
            """.replace("SUBSCRIPTION", json.dumps(demo_subscription))
        )
        patient.goto(url)
        expect(patient.get_by_role("heading", name="今天的随访签到")).to_be_visible()
        device = patient.get_by_role("region", name="设备提醒")
        expect(device.get_by_role("status")).to_have_text("未开启")
        device.get_by_role("button", name="开启这台设备的提醒").click()
        expect(device.get_by_role("status")).to_have_text("这台设备已开启")
        expect(device.get_by_role("button", name="在这台设备接收")).to_have_count(0)
        capture(patient, "cadence-patient-device-reminders", full_page=False)
        advance(0, 9)
        assert len(push.sends) == 1
        expect(patient.get_by_role("heading", name="今天怎么样？")).to_be_visible(timeout=8500)
        capture(patient, "cadence-patient-due", full_page=False)
        destination = push.sends[0]["payload"]["notification"]["navigate"]
        assert destination == address + "/preparation?entry=check-in"
        patient.get_by_role("link", name="填写今天的近况").click()
        original_body = patient.get_by_label("想告诉护士的变化")
        original_body.fill("合成草稿，通知打开另一页时需要保留。")
        reminder = phone_context.new_page()
        reminder.set_viewport_size({"width": 320, "height": 820})
        reminder.goto(destination)
        expect(reminder.get_by_role("heading", name="今天怎么样？")).to_be_focused()
        expect(reminder.get_by_role("button", name="确认签到", exact=True)).to_be_in_viewport()
        assert reminder.url == address + "/preparation"
        capture(reminder, "cadence-reminder-entry", full_page=False)
        reminder.close()
        patient.bring_to_front()
        expect(original_body).to_have_value("合成草稿，通知打开另一页时需要保留。")
        original_body.fill("")
        patient.locator("#cadence-status").focus()
        advance(0, 13)
        assert len(push.sends) == 2
        expect(patient.get_by_role("heading", name="补问一次今天的近况")).to_be_visible(timeout=8500)
        device.get_by_role("button", name="关闭设备提醒").click()
        expect(device.get_by_role("status")).to_have_text("未开启")

        patient.wait_for_function("navigator.serviceWorker.ready.then(() => true)")
        patient.reload()
        patient.wait_for_function("!!navigator.serviceWorker.controller")
        phone_context.set_offline(True)
        patient.goto(destination)
        expect(patient.get_by_role("heading", name="随访暂时无法打开")).to_be_visible()
        retry = patient.get_by_role("link", name="重新打开随访页")
        expect(retry).to_have_attribute("href", "/preparation?entry=check-in")
        advance(0, 17)
        nurse.bring_to_front()
        expect(nurse.get_by_text("需要电话回访", exact=True)).to_be_visible(timeout=8500)
        nurse.get_by_role("button", name="合成随访患者", exact=False).click()
        expect(nurse.get_by_text("患者编号 TEST-A", exact=False)).to_be_visible()
        nurse.get_by_role("button", name="未联系上", exact=True).click()
        expect(nurse.get_by_text("最近一次处理", exact=False)).to_contain_text("未联系上")
        nurse.get_by_text("安排下次回拨", exact=True).click()
        nurse.get_by_label("回拨时间（上海时间）").fill(first.isoformat() + "T17:30")
        nurse.get_by_role("button", name="保存回拨时间").click()
        expect(nurse.get_by_text("下次回拨 ·", exact=False)).to_contain_text("17:30")
        capture(nurse, "cadence-nurse-no-answer", full_page=False)

        phone_context.set_offline(False)
        patient.bring_to_front()
        retry.click()
        expect(patient.get_by_role("heading", name="今天的近况还没填写")).to_be_focused()
        callback_progress = patient.get_by_role("region", name="护士回访进展")
        expect(callback_progress.get_by_role("status")).to_contain_text("下次回拨安排")
        expect(callback_progress.get_by_role("status")).to_contain_text("17:30")
        _, terminal = visit_page(1280, 900, terminal_key)
        terminal.bring_to_front()
        terminal.get_by_text("交接给另一位护士", exact=True).click()
        candidate = terminal.get_by_label("接手护士", exact=True)
        candidate.select_option(label="接班护士")
        for account in (nurse_id, backup_id):
            store.set_hospital_scope(account, hospital_namespace(hospital), "TEST-A", "")
        handoff = terminal.get_by_role("button", name="确认交接", exact=True)
        with terminal.expect_response("**/api/terminal/reassign") as denied:
            handoff.click()
        assert denied.value.status == 404
        expect(terminal.get_by_text("护士需交接", exact=True)).to_be_visible()
        expect(terminal.get_by_text("暂无可接手的护士。请核对院内授权。", exact=True)).to_be_visible()
        expect(candidate.get_by_role("option", name="接班护士", exact=True)).to_have_count(0)
        expect(handoff).to_be_disabled()
        capture(terminal, "cadence-terminal-no-authorized-nurse", full_page=False)

        patient.bring_to_front()
        callback_status = callback_progress.get_by_role("status")
        expect(callback_status).to_contain_text("回访待交接 · 原安排", timeout=8500)
        expect(callback_status).to_contain_text("17:30")
        expect(patient.get_by_role("link", name="拨打随访电话")).to_have_attribute("href", "tel:01055550123")
        capture(patient, "cadence-patient-callback-handoff", full_page=False)
        terminal.bring_to_front()
        terminal.get_by_role("button", name="重新选择接手人").click()
        terminal.get_by_label("授权给", exact=True).select_option(label="接班护士 · 护士")
        terminal.get_by_label("院内患者标识", exact=True).fill("TEST-A")
        terminal.get_by_label("患者显示名", exact=True).fill("合成随访患者")
        terminal.get_by_role("button", name="保存授权").click()
        candidate.select_option(label="接班护士")
        handoff.click()
        expect(terminal.get_by_text("演练医生 · 接班护士", exact=True)).to_be_visible()
        expect(terminal.get_by_text("TEST-A", exact=False)).to_have_count(0)
        patient.bring_to_front()
        expect(callback_status).to_contain_text("下次回拨安排", timeout=8500)
        expect(callback_status).to_contain_text("17:30")
        nurse.bring_to_front()
        expect(nurse.get_by_text("当前没有分配给你的随访计划。")).to_be_visible(timeout=8500)
        backup_context, backup = visit_page(390, 844, backup_key)
        backup.get_by_role("button", name="合成随访患者", exact=False).click()
        callback = backup.get_by_role("region", name="请电话核对近况")
        expect(backup.get_by_text("给患者的随访电话", exact=True)).to_be_visible()
        expect(backup.get_by_role("link", name="现在拨打", exact=True)).to_have_count(0)
        expect(callback.get_by_text("最近一次处理", exact=False)).to_contain_text("演练护士 · 未联系上")
        expect(callback.get_by_text("下次回拨 ·", exact=False)).to_contain_text("17:30")
        early_contact = callback.get_by_role("button", name="提前拨打未接", exact=True)
        early_contact.focus()
        advance(0, 17, 30)
        expect(callback.get_by_text("已到回拨时间", exact=False)).to_contain_text("17:30", timeout=8500)
        expect(early_contact).to_be_focused()
        callback.get_by_role("button", name="按约回拨未接", exact=True).click()
        expect(callback).to_be_focused()
        expect(callback.get_by_text("未安排下次回拨", exact=True)).to_be_visible()
        expect(callback.get_by_text("已到回拨时间", exact=False)).to_have_count(0)
        expect(callback.get_by_text("最近一次处理", exact=False)).to_contain_text("接班护士 · 按约回拨未接")
        callback.get_by_text("查看回访记录（已尝试 2 次）", exact=True).click()
        attempts = callback.get_by_role("list", name="联系记录")
        expect(attempts).to_contain_text("演练护士 · 未联系上")
        expect(attempts).to_contain_text("接班护士 · 按约回拨未接")
        expect(callback.get_by_role("list", name="预约记录")).to_contain_text("17:30")
        attempts.scroll_into_view_if_needed()
        capture(backup, "cadence-nurse-handoff-history", full_page=False)

        stale_tab = backup_context.new_page()
        stale_tab.on("pageerror", lambda problem: errors.append(str(problem)))
        stale_tab.goto(backup.url)
        stale_callback = stale_tab.get_by_role("region", name="请电话核对近况")
        stale_callback.get_by_text("安排下次回拨", exact=True).click()
        stale_time = stale_callback.get_by_label("回拨时间（上海时间）")
        stale_time.fill(first.isoformat() + "T19:00")
        backup.bring_to_front()
        callback.get_by_text("安排下次回拨", exact=True).click()
        callback.get_by_label("回拨时间（上海时间）").fill(first.isoformat() + "T18:00")
        callback.get_by_role("button", name="保存回拨时间").click()
        expect(callback.get_by_text("下次回拨 ·", exact=False)).to_contain_text("18:00")
        stale_tab.bring_to_front()
        stale_submit = stale_callback.get_by_role("button", name="保存回拨时间")
        with stale_tab.expect_response(lambda response: response.url.endswith("/cadence/callback")) as refused:
            stale_submit.click()
        assert refused.value.status == 409
        expect(stale_callback.get_by_text("下次回拨 ·", exact=False)).to_contain_text("18:00")
        expect(stale_time).to_have_value(first.isoformat() + "T19:00")
        expect(stale_submit).to_be_disabled()
        stale_time.fill(first.isoformat() + "T18:30")
        stale_callback.get_by_role("button", name="已核对，继续调整回拨").click()
        expect(stale_time).to_be_focused()
        expect(stale_time).to_have_value(first.isoformat() + "T18:30")
        stale_submit.click()
        expect(stale_callback.get_by_text("下次回拨 ·", exact=False)).to_contain_text("18:30")
        stale_tab.close()
        backup.bring_to_front()
        history = callback.get_by_text("查看回访记录（已尝试 2 次）", exact=True)
        history.click()
        callback.focus()
        expect(callback.get_by_text("下次回拨 ·", exact=False)).to_contain_text("18:30", timeout=8500)
        expect(callback).to_be_focused()
        expect(callback.get_by_role("list", name="预约记录")).to_contain_text("18:30")

        patient.bring_to_front()
        missed = patient.get_by_role("region", name="出院计划签到")
        expect(missed.get_by_text("今天的签到时间已过。仍可补填。", exact=False)).to_be_visible()
        expect(callback_progress.get_by_role("status")).to_contain_text("下次回拨安排")
        expect(callback_progress.get_by_role("status")).to_contain_text("18:30")
        expect(missed.get_by_role("link", name="联系随访人员", exact=True)).to_have_count(0)
        expect(callback_progress.get_by_role("status")).to_be_in_viewport()
        capture(patient, "cadence-patient-callback-appointment", full_page=False)
        patient.evaluate("""() => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (!url.endsWith('/cadence')) return realFetch(url, options);
            return new Response('<html>synthetic gateway error</html>', { status: 200 });
          };
          window.restoreCallbackRead = () => { window.fetch = realFetch; };
        }""")
        expect(callback_progress.get_by_text("暂时无法更新回访进展。")).to_be_visible(timeout=8500)
        expect(callback_progress.get_by_role("status")).to_contain_text("18:30")
        patient.evaluate("() => window.restoreCallbackRead()")
        advance(0, 18, 30)
        expect(callback_progress.get_by_role("status")).to_contain_text("已到回拨时间", timeout=8500)
        expect(callback_progress.get_by_text("暂时无法更新回访进展。")).to_be_hidden()
        paused_link = callback_progress.get_by_role("link", name="联系随访人员")
        paused_link.focus()
        callback.get_by_role("button", name="已联系并完成回访", exact=True).click()
        expect(backup.get_by_role("region", name="回访已结束").get_by_text("已联系并完成回访", exact=True)).to_be_visible()
        patient.bring_to_front()
        expect(callback_progress).to_be_hidden(timeout=8500)
        contact = missed.get_by_role("link", name="联系随访人员", exact=True)
        expect(contact).to_be_focused()
        capture(patient, "cadence-patient-missed-contact", full_page=False)
        contact.press("Enter")
        expect(patient.locator("#followup-contact")).to_be_focused()
        expect(patient.locator("#followup-contact")).to_contain_text("工作日 9–17 点")
        older_draft = phone_context.new_page()
        older_draft.goto(address + "/preparation")
        older_draft.get_by_role("link", name="填写今天的近况").click()
        stale_note = "合成草稿，来自昨天的计划卡。"
        older_draft.get_by_label("想告诉护士的变化").fill(stale_note)
        assisted = phone_context.new_page()
        assisted.goto(address + "/preparation")
        assisted_note = "合成患者说伤口比昨天更红了。"
        assisted.get_by_label("我想问", exact=True).fill(assisted_note)
        assisted.get_by_role("button", name="提问", exact=True).click()
        assisted.get_by_role("button", name="用来填近况").click()
        expect(assisted.get_by_label("想告诉护士的变化")).to_have_value(assisted_note)
        patient.bring_to_front()
        patient.get_by_label("选择今天的变化", exact=True).select_option("worse")
        advance(1, 0)
        patient.get_by_role("button", name="确认签到", exact=True).click()
        expect(patient.get_by_role("alert")).to_contain_text("签到日期已变化")
        expect(patient.get_by_role("heading", name="今天的随访签到")).to_be_visible()
        older_draft.bring_to_front()
        expect(older_draft.get_by_role("button", name="作为独立近况继续")).to_be_visible(timeout=8500)
        expect(older_draft.get_by_label("想告诉护士的变化")).to_have_value(stale_note)
        older_draft.get_by_role("link", name="报个近况", exact=True).click()
        expect(older_draft.get_by_role("button", name="作为独立近况继续")).to_be_visible()
        expect(older_draft.get_by_role("button", name="提交近况", exact=True)).to_be_disabled()
        expect(older_draft.get_by_role("button", name="提交近况", exact=True)).to_be_disabled()
        older_draft.close()
        assisted.bring_to_front()
        expect(assisted.get_by_role("button", name="作为独立近况继续")).to_be_visible(timeout=8500)
        expect(assisted.get_by_label("想告诉护士的变化")).to_have_value(assisted_note)
        expect(assisted.get_by_role("button", name="提交近况", exact=True)).to_be_disabled()
        assisted.get_by_label("我想问", exact=True).fill("今天伤口比昨晚更红了。")
        assisted.get_by_role("button", name="提问", exact=True).click()
        assisted.locator("#personal-answer").get_by_role("button", name="用来填近况").click()
        expect(assisted.get_by_text("请先处理已有的近况草稿，再加入这段内容。", exact=True)).to_be_focused()
        expect(assisted.get_by_label("想告诉护士的变化")).to_have_value(assisted_note)
        assisted.close()
        patient.bring_to_front()
        for day in (1, 2):
            if day == 1:
                advance(day, 17)
                backup.bring_to_front()
                expect(callback).to_be_visible(timeout=8500)
                interrupt_report(backup, "/cadence/action")
                with backup.expect_response("**/cadence/action") as saved_call:
                    callback.get_by_role("button", name="未联系上", exact=True).click()
                assert saved_call.value.ok
                task_id = saved_call.value.request.post_data_json["task"]
                callback_receipt = backup.get_by_role("region", name="回访提交回执")
                expect(callback_receipt).to_contain_text("本次联系结果已记录")
                draft_observer = backup_context.new_page()
                draft_observer.on("pageerror", lambda problem: errors.append(str(problem)))
                draft_observer.goto(backup.url)
                draft_callback = draft_observer.get_by_role("region", name="请电话核对近况")
                draft_callback.get_by_text("安排下次回拨", exact=True).click()
                blocked_time = draft_callback.get_by_label("回拨时间（上海时间）")
                blocked_time.fill((first + timedelta(days=day)).isoformat() + "T18:30")
                blocked_time.focus()
                draft_observer.evaluate("""async () => {
                  const visit = new URL(location.href).searchParams.get("visit");
                  const path = "/api/visits/" + visit + "/cadence";
                  const fetchNow = window.fetch;
                  const old = await (await fetchNow(path)).json();
                  window.fetch = (url, options) => {
                    if (url !== path) return fetchNow(url, options);
                    window.fetch = fetchNow;
                    return new Promise(resolve => {
                      window.releaseOldCadence = () => resolve(Response.json(old));
                      document.documentElement.dataset.syntheticCadenceHeld = "true";
                    });
                  };
                }""")
                expect(draft_observer.locator("html")).to_have_attribute("data-synthetic-cadence-held", "true", timeout=8500)
                with store.tx(write=True) as db:
                    db.execute("UPDATE account_sessions SET expires=0 WHERE account_id IN (SELECT patient_id FROM visits)")
                patient.bring_to_front()
                patient.goto(destination)
                expect(patient.get_by_role("heading", name="查看签到提醒")).to_be_focused()
                assert patient.url == destination
                code = patient.get_by_label("访问码", exact=True)
                code.fill(patient_code)
                code.press("Enter")
                expect(patient.get_by_role("heading", name="今天的近况还没填写")).to_be_focused()
                assert patient.url == address + "/preparation"
            else:
                advance(day, 10)
                patient.bring_to_front()
                patient.get_by_role("button", name="更新计划", exact=True).click()
                expect(patient.get_by_role("button", name="更新计划", exact=True)).to_be_enabled()
                expect(patient.get_by_role("heading", name="今天怎么样？")).to_be_visible()
            patient.get_by_role("link", name="填写今天的近况").click()
            patient.get_by_label("和上次比怎么样？").select_option("worse")
            body = patient.get_by_label("想告诉护士的变化")
            note = f"第 {day} 天合成患者自报变差。"
            if day == 1:
                other_phone = phone_context.new_page()
                other_phone.set_viewport_size({"width": 320, "height": 568})
                other_phone.goto(address + "/preparation")
                other_draft = other_phone.get_by_label("想告诉护士的变化")
                other_draft.fill("另一标签里正在填写的合成近况。")
                other_trend = other_phone.get_by_label("和上次比怎么样？")
                other_trend.select_option("better")
                patient.bring_to_front()
            body.fill(note)
            expect(body).to_have_value(note)
            assert body.evaluate("control => control.form.checkValidity()")
            if day == 1:
                interrupt_report(patient, "/cadence/report", lose_receipt=True)
            with patient.expect_response(
                lambda response: response.request.method == "POST" and response.url.endswith("/cadence/report"), timeout=6500,
            ) as posted:
                patient.get_by_role("button", name="提交近况", exact=True).click()
            assert posted.value.status == 201
            if day == 1:
                pending = patient.get_by_role("region", name="本次近况提交")
                expect(pending).to_be_focused()
                expect(pending).to_contain_text("提交结果待确认")
                expect(body).to_have_value(note)
                expect(patient.get_by_role("button", name="提交近况", exact=True)).to_be_disabled()
                capture(patient, "cadence-patient-report-unconfirmed", full_page=False)
                with patient.expect_response("**/cadence/report") as retried:
                    pending.get_by_role("button", name="重试这次提交").click()
                assert retried.value.status == 201
                assert retried.value.request.post_data_json == posted.value.request.post_data_json
                recorded = patient.evaluate("() => window.syntheticStoredReport")
                expect(patient.locator("#checkin-" + recorded)).to_contain_text(note)
            expect(patient.get_by_role("heading", name="今天已记录")).to_be_visible()
            if day == 1:
                expect(patient.get_by_role("region", name="出院计划签到").get_by_text("下次签到", exact=False)).to_be_visible()
                other_phone.bring_to_front()
                view_record = other_phone.get_by_role("link", name="查看这次签到的近况")
                expect(view_record).to_have_attribute("href", "#checkin-" + recorded, timeout=8500)
                assert other_phone.locator("#checkin-" + recorded).count() == 0
                other_phone.evaluate("""checkin => {
                  const realFetch = window.fetch;
                  window.fetch = async (url, options) => {
                    if (url.endsWith("/checkins?include=" + checkin) && !options?.method) {
                      window.fetch = realFetch;
                      throw new TypeError("synthetic checkin read disconnect");
                    }
                    return realFetch(url, options);
                  };
                }""", recorded)
                view_record.press("Enter")
                record_notice = other_phone.locator("#scheduled-record-read")
                expect(record_notice).to_be_focused()
                expect(record_notice).to_contain_text("近况暂时无法读取")
                other_phone.keyboard.press("Alt+Tab" if browser.browser_type.name == "webkit" else "Tab")
                expect(view_record).to_be_focused()
                with other_phone.expect_response("**/checkins?include=" + recorded) as retrieved:
                    other_phone.keyboard.press("Enter")
                assert retrieved.value.request.method == "GET"
                expect(other_phone.locator("#checkin-" + recorded)).to_be_focused()
                expect(other_phone.locator("#checkin-" + recorded)).to_contain_text(note)
                expect(other_draft).to_have_value("另一标签里正在填写的合成近况。")
                expect(other_trend).to_have_value("better")
                capture(other_phone, "patient-scheduled-record-restored", full_page=False)
                other_phone.close()
                draft_observer.bring_to_front()
                closed = draft_observer.get_by_role("region", name="患者已补填近况")
                expect(closed.get_by_role("status")).to_contain_text("回访待办已结束", timeout=8500)
                expect(closed).to_be_focused()
                draft_observer.evaluate("""async () => {
                  window.releaseOldCadence();
                  await new Promise(requestAnimationFrame);
                }""")
                expect(closed.get_by_text("你正在填写的回拨时间已取消。")).to_be_visible()
                expect(draft_observer.get_by_role("button", name="保存回拨时间")).to_have_count(0)
                expect(draft_callback).to_have_count(0)
                expect(draft_observer.get_by_text(note, exact=True)).to_be_visible()
                expect(draft_observer.get_by_text("这里会显示患者主动提交的近况。")).to_have_count(0)
                capture(draft_observer, "cadence-nurse-patient-closed-callback", full_page=False)
                closed.get_by_role("button", name="查看患者补填").click()
                expect(draft_observer.locator("#checkin-" + recorded)).to_be_focused()
                expect(draft_observer.get_by_text(note, exact=True)).to_be_visible()
                draft_observer.close()
                backup.bring_to_front()
                expect(callback_receipt).to_contain_text("本次联系结果已记录")
                with backup.expect_response("**/checkins") as reread_call:
                    callback_receipt.get_by_role("button", name="重新读取回访").press("Enter")
                assert reread_call.value.request.method == "GET"
                expect(backup.get_by_role("region", name="患者已补填近况")).to_be_visible()
                expect(callback_receipt).to_have_count(0)
                with store.tx() as db:
                    assert db.execute("SELECT count(*) FROM followup_cadence_actions WHERE task_id=?", (task_id,)).fetchone()[0] == 1
                    assert db.execute("SELECT count(*) FROM followup_cadence_callbacks WHERE task_id=?", (task_id,)).fetchone()[0] == 0
                    assert db.execute("SELECT outcome FROM followup_cadence_actions WHERE task_id=?", (task_id,)).fetchone()[0] == "no_answer"
                    assert db.execute("SELECT outcome FROM followup_cadence_tasks WHERE id=?", (task_id,)).fetchone()[0] == "reported"
                expect(patient.locator("#checkin-" + recorded)).to_contain_text("等待护士查看")
                duplicate = phone_context.new_page()
                duplicate.goto(destination)
                expect(duplicate.get_by_role("heading", name="今天已记录")).to_be_focused()
                expect(duplicate.get_by_role("button", name="确认签到", exact=True)).to_have_count(0)
                existing = duplicate.get_by_role("link", name="查看这次签到的近况")
                saved_record = duplicate.locator("#checkin-" + recorded)
                expect(saved_record).to_contain_text("等待护士查看")
                record_visit = posted.value.url.split("/api/visits/", 1)[1].split("/", 1)[0]
                store.review_checkin(store.login(backup_key), record_visit, recorded)
                reads = []
                duplicate.on("request", lambda outgoing, reads=reads, checkin=recorded: reads.append(outgoing.url)
                             if outgoing.url.endswith("/checkins?include=" + checkin) else None)
                existing.press("Enter")
                expect(saved_record).to_be_focused()
                expect(saved_record).to_contain_text("护士已核对")
                assert len(reads) == 1
                duplicate.close()

        doctor.set_viewport_size({"width": 414, "height": 896})
        reload = doctor.get_by_role("button", name="更新计划", exact=True)
        with doctor.expect_response(lambda response: response.url.endswith("/checkins") and response.request.method == "GET") as loaded:
            reload.click()
        assert loaded.value.ok
        expect(reload).to_be_enabled()
        review = doctor.get_by_role("region", name="连续变化复核")
        expect(review.get_by_text("第 1 天合成患者自报变差。")).to_be_visible()
        expect(review.get_by_text("第 2 天合成患者自报变差。")).to_be_visible()
        review_input = review.get_by_label("如需回复患者，可写在这里")
        review_input.fill("演练医生已读，请拨打随访电话核对。")
        expect(review_input).to_be_focused()
        review_input.evaluate("""node => {
          window.originalReview = node;
          node.setSelectionRange(3, 8);
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (!url.endsWith("/cadence")) return realFetch(url, options);
            window.fetch = realFetch;
            const result = await realFetch(url, options);
            return new Promise(resolve => {
              window.releaseEarlierReview = () => resolve(result);
              document.documentElement.dataset.earlierReviewHeld = "true";
            });
          };
        }""")
        expect(doctor.locator("html")).to_have_attribute("data-earlier-review-held", "true", timeout=8500)

        second_report = "第 2 天合成患者自报变差。"
        another_tab = phone_context.new_page()
        another_tab.goto(address + "/preparation")
        row = another_tab.locator("#checkin-history > li").filter(has_text=second_report)
        row.get_by_role("button", name="更正这条近况").click()
        another_tab.get_by_label("更正后的说明").fill("合成补充说明，来自第二个标签页。")
        patient.bring_to_front()
        patient.locator("#checkin-history > li").filter(has_text=second_report).get_by_role("button", name="更正这条近况").click()
        patient.get_by_label("更正后的变化").select_option("same")
        patient.get_by_role("button", name="保存更正").click()
        expect(patient.get_by_role("status").filter(has_text="更正已保存")).to_be_visible()
        another_tab.bring_to_front()
        another_tab.get_by_role("button", name="保存更正").click()
        expect(another_tab.get_by_role("alert")).to_contain_text("新的更正")
        another_tab.get_by_role("button", name="合并我的改动").click()
        expect(another_tab.get_by_label("更正后的变化")).to_have_value("same")
        expect(another_tab.get_by_label("更正后的说明")).to_have_value("合成补充说明，来自第二个标签页。")
        another_tab.get_by_role("button", name="保存更正").click()
        expect(another_tab.get_by_role("status").filter(has_text="更正已保存")).to_be_visible()
        capture(another_tab, "cadence-patient-correction", full_page=False)
        another_tab.close()
        doctor.bring_to_front()
        expect(review.get_by_text("患者后来更正 · 差不多")).to_be_visible()
        expect(review.get_by_text("合成补充说明，来自第二个标签页。", exact=True)).to_be_visible(timeout=8500)
        expect(review_input).to_have_value("演练医生已读，请拨打随访电话核对。")
        expect(review_input).to_be_focused()
        assert review_input.evaluate("node => node === window.originalReview && node.selectionStart === 3 && node.selectionEnd === 8")
        expect(review.get_by_role("button", name="确认复核")).to_be_disabled()
        doctor.evaluate("""async () => {
          window.releaseEarlierReview();
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }""")
        expect(review.get_by_text("合成补充说明，来自第二个标签页。", exact=True)).to_be_visible()
        expect(review.get_by_role("button", name="确认复核")).to_be_disabled()
        capture(doctor, "cadence-doctor-live-correction-keeps-selection", full_page=False)
        review.get_by_role("button", name="已核对更正，继续编辑回复").click()
        assert review_input.evaluate("node => node === window.originalReview")
        capture(doctor, "cadence-doctor-evidence", full_page=False)
        patient.bring_to_front()
        patient.get_by_label("想告诉护士的变化").fill("合成未提交草稿，收到医生回复时要保留。")
        history_link = patient.get_by_role("link", name="查看这次签到的近况", exact=True)
        history_link.focus()
        doctor.bring_to_front()
        store.set_hospital_scope(backup_id, hospital_namespace(hospital), "TEST-A", "")
        with doctor.expect_response("**/cadence/action") as signed_review:
            review.get_by_role("button", name="确认复核").click()
        assert signed_review.value.ok
        request_data = signed_review.value.request.post_data_json
        review_visit = signed_review.value.url.split("/api/visits/", 1)[1].split("/", 1)[0]
        assert request_data["basis"] == next(
            item["basis"] for item in scheduler.status(store.login(doctor_key), review_visit)["tasks"]
            if item["id"] == request_data["task"]
        )
        expect(doctor.get_by_text("已复核", exact=True)).to_be_visible()
        signed = doctor.get_by_role("region", name="复核回复记录")
        note_to_patient = "演练医生已读，请拨打随访电话核对。"
        expect(signed.get_by_text(note_to_patient, exact=True)).to_be_visible()
        expect(signed.get_by_text("已发出 · 待患者确认", exact=True)).to_be_visible()

        patient.bring_to_front()
        reply_inbox = patient.get_by_role("region", name="医生的随访回复")
        expect(reply_inbox.get_by_text(note_to_patient, exact=True)).to_be_visible(timeout=8500)
        expect(history_link).to_be_focused()
        expect(patient.get_by_label("想告诉护士的变化")).to_have_value("合成未提交草稿，收到医生回复时要保留。")
        expect(reply_inbox.get_by_role("link", name="联系随访人员")).to_be_visible()
        expect(reply_inbox.get_by_role("button", name="我有疑问")).to_have_count(0)
        expect(reply_inbox.get_by_role("button", name="我已看到")).to_be_enabled()
        capture(patient, "cadence-doctor-reply-contact-during-handoff", full_page=False)
        cadence_reception = patient.locator("#cadence-reception-status")
        cadence_reception.focus()
        store.set_hospital_scope(backup_id, hospital_namespace(hospital), "TEST-A", "合成随访患者")
        expect(reply_inbox.get_by_role("button", name="我有疑问")).to_be_visible(timeout=8500)
        expect(cadence_reception).to_be_focused()
        for width in (390, 320):
            patient.set_viewport_size({"width": width, "height": 844})
            patient.evaluate("window.scrollTo(0, 0)")
            expect(reply_inbox.get_by_role("heading", name="医生有新回复")).to_be_in_viewport()
            expect(reply_inbox.get_by_role("button", name="我已看到")).to_be_in_viewport()
        capture(patient, "cadence-patient-reply", full_page=False)

        reply_inbox.get_by_role("button", name="我有疑问").click()
        question = patient.get_by_label("想请护士确认什么？")
        expect(question).to_be_focused()
        question.fill("合成追问：这条回复提到的随访电话在哪里？")
        send_question = patient.get_by_role("button", name="确认发送", exact=True)
        send_question.focus()
        store.set_hospital_scope(backup_id, hospital_namespace(hospital), "TEST-A", "")
        expect(send_question).to_be_disabled(timeout=8500)
        expect(patient.locator("#followup-message-reception")).to_be_focused()
        expect(question).to_have_value("合成追问：这条回复提到的随访电话在哪里？")
        store.set_hospital_scope(backup_id, hospital_namespace(hospital), "TEST-A", "合成随访患者")
        expect(send_question).to_be_enabled(timeout=8500)
        send_question.click()
        expect(patient.get_by_text("已发送给接班护士。回复会回到这里。", exact=True)).to_be_visible()
        expect(reply_inbox.get_by_role("button", name="我已看到")).to_be_visible()
        reply_inbox.get_by_role("button", name="我已看到").click()
        receipt = reply_inbox.get_by_role("article")
        expect(receipt).to_be_focused()
        expect(receipt.get_by_text("你已确认看到", exact=False)).to_be_visible()
        expect(receipt.get_by_text(note_to_patient, exact=True)).to_be_visible()
        expect(reply_inbox.get_by_role("button", name="我已看到")).to_have_count(0)
        capture(patient, "cadence-patient-reply-receipt", full_page=False)
        doctor.bring_to_front()
        expect(signed.get_by_text("患者已确认看到", exact=False)).to_be_visible(timeout=8500)
        capture(doctor, "cadence-doctor-reply-receipt", full_page=False)
        backup.bring_to_front()
        reopen = backup.get_by_role("button", name="合成随访患者", exact=False)
        refresh = backup.get_by_role("button", name="更新计划", exact=True)
        expect(reopen.or_(refresh).first).to_be_visible(timeout=8500)
        (reopen if reopen.is_visible() else refresh).click()
        expect(backup.get_by_text("合成追问：这条回复提到的随访电话在哪里？", exact=True)).to_be_visible()
        advance(3, 10)
        doctor.bring_to_front()
        doctor.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            const response = await fetchNow(url, options);
            if (!String(url).endsWith("/checkins")) return response;
            window.fetch = fetchNow;
            return new Promise(resolve => {
              window.releaseSignedReplyRefresh = () => resolve(response);
              document.documentElement.dataset.signedReplyRefresh = "held";
            });
          };
        }""")
        doctor.get_by_role("button", name="更新计划", exact=True).click()
        expect(doctor.locator("html")).to_have_attribute("data-signed-reply-refresh", "held")
        summary = signed.locator("#cadence-reply-summary")
        if signed.locator("#cadence-reply-history").get_attribute("open") is not None:
            summary.click()
        summary.press("Enter")
        expect(signed.get_by_text(note_to_patient, exact=True)).to_be_visible()
        doctor.evaluate("window.releaseSignedReplyRefresh()")
        expect(doctor.get_by_role("button", name="更新计划", exact=True)).to_be_enabled()
        expect(summary).to_be_focused()
        expect(signed.get_by_text(note_to_patient, exact=True)).to_be_visible()
        expect(signed.get_by_text("患者已确认看到", exact=False)).to_be_visible()
        patient.bring_to_front()
        patient.get_by_role("button", name="更新计划", exact=True).click()
        expect(patient.get_by_role("heading", name="今天怎么样？")).to_be_visible()
        quick = patient.get_by_label("选择今天的变化", exact=True)
        expect(quick).to_have_value("")
        patient.set_viewport_size({"width": 320, "height": 900})
        patient.evaluate("document.documentElement.style.fontSize='200%'")
        assert patient.evaluate("document.documentElement.scrollWidth <= innerWidth")
        patient.evaluate("document.documentElement.style.fontSize=''")
        quick.focus()
        expect(quick).to_be_focused()
        quick.select_option("same")
        confirm = patient.get_by_role("button", name="确认签到", exact=True)
        expect(confirm).to_be_visible()
        assert confirm.evaluate("node => node.getBoundingClientRect().height") >= 44
        confirm.focus()
        patient.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            if (options?.method || !url.endsWith("/checkins")) return fetchNow(url, options);
            window.fetch = fetchNow;
            const old = await fetchNow(url, options);
            return new Promise(resolve => {
              window.releaseOldReportRead = () => resolve(old);
              document.documentElement.dataset.oldReportRead = "held";
            });
          };
          const now = Date.now;
          Date.now = () => now() + 31_000;
          document.dispatchEvent(new Event("visibilitychange"));
          Date.now = now;
        }""")
        expect(patient.locator("html")).to_have_attribute("data-old-report-read", "held")
        interrupt_report(patient, "/cadence/report")
        patient.keyboard.press("Enter")
        saved = patient.get_by_role("region", name="本次近况提交")
        expect(saved).to_be_focused()
        expect(saved).to_contain_text("近况已记录")
        expect(confirm).to_have_count(0)
        patient.evaluate("""async () => {
          window.releaseOldReportRead();
          await new Promise(requestAnimationFrame);
          await new Promise(requestAnimationFrame);
        }""")
        expect(saved).to_be_focused()
        expect(confirm).to_have_count(0)
        capture(patient, "cadence-patient-report-saved-offline", full_page=False)
        saved.get_by_role("button", name="重新读取近况").click()
        expect(patient.get_by_role("heading", name="今天已记录")).to_be_visible()
        expect(patient.locator("#cadence-status")).to_be_focused()
        expect(patient.get_by_text("本次只选了变化。", exact=True)).to_be_visible()
        patient.get_by_text("暂停计划签到", exact=True).click()
        expect(patient.get_by_label("暂停到哪一天（含当天）")).to_have_value((first + timedelta(days=3)).isoformat())
        patient.get_by_role("button", name="确认暂停", exact=True).click()
        parked = patient.get_by_role("region", name="计划签到已暂停")
        expect(parked.get_by_text("下次签到", exact=False)).to_contain_text("09:00")
        capture(patient, "cadence-patient-pause", full_page=False)
        backup.get_by_role("button", name="更新计划", exact=True).click()
        expect(backup.get_by_text("患者已暂停计划签到至", exact=False)).to_be_visible()
        expect(backup.get_by_text("已联系并完成回访", exact=True)).to_have_count(0)
        parked.get_by_role("link", name="报一条新近况").click()
        patient.get_by_role("button", name="清空草稿，重新填写").click()
        patient.get_by_label("想告诉护士的变化").fill("这是暂停期间自愿补充的合成近况。")
        patient.get_by_role("button", name="提交近况", exact=True).click()
        expect(patient.get_by_text("这是暂停期间自愿补充的合成近况。", exact=True)).to_be_visible()
        expect(parked).to_be_visible()
        parked.get_by_role("button", name="提前恢复签到").click()
        expect(patient.get_by_role("heading", name="今天已记录")).to_be_visible()
        advance(4, 9)
        patient.get_by_role("button", name="更新计划", exact=True).click()
        expect(patient.get_by_role("heading", name="今天怎么样？")).to_be_visible()
        draft_tab = phone_context.new_page()
        draft_tab.goto(address + "/preparation")
        draft_tab.get_by_role("link", name="填写今天的近况").click()
        paused_draft = "合成草稿，另一页正在暂停计划。"
        draft_tab.get_by_label("想告诉护士的变化").fill(paused_draft)
        patient.bring_to_front()
        patient.get_by_text("暂停计划签到", exact=True).click()
        patient.get_by_role("button", name="确认暂停", exact=True).click()
        expect(parked).to_be_visible()
        draft_tab.bring_to_front()
        expect(draft_tab.get_by_role("button", name="作为独立近况继续")).to_be_visible(timeout=8500)
        expect(draft_tab.get_by_role("button", name="提交近况", exact=True)).to_be_disabled()
        expect(draft_tab.get_by_label("想告诉护士的变化")).to_have_value(paused_draft)
        draft_tab.close()
        patient.goto(destination)
        expect(patient.get_by_role("heading", name="计划签到已暂停")).to_be_focused()
        expect(patient.get_by_role("button", name="确认签到", exact=True)).to_have_count(0)
        staff_reminder = backup_context.new_page()
        staff_reminder.goto(destination)
        expect(staff_reminder).to_have_url(address + "/preparation")
        expect(staff_reminder.get_by_role("heading", name="今天怎么样？")).to_have_count(0)
        expect(staff_reminder.get_by_role("button", name="合成随访患者", exact=False)).to_be_visible()
        staff_reminder.close()
        advance(5, 9)
        patient.bring_to_front()
        expect(patient.locator("#cadence-reception-status")).to_contain_text("本次随访已结束", timeout=8500)
        telephone = patient.locator("#followup-contact a[href='tel:01055550123']")
        expect(telephone).to_be_visible()
        expect(patient.get_by_role("region", name="计划签到已暂停")).to_have_count(0)
        patient.goto(destination)
        expect(patient.get_by_role("heading", name="当前计划已停止使用")).to_be_focused()
        expect(patient.get_by_role("navigation", name="随访常用操作").get_by_role("link", name="查看近况记录")).to_be_visible()
        expect(telephone).to_be_visible()
        expect(patient.get_by_role("button", name="确认签到", exact=True)).to_have_count(0)
        for page in (patient, doctor, nurse, backup, terminal):
            for width in (320, 390, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors


def test_report_recovery_after_page_reload_keeps_one_record(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "report-receipt.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, coordinator = store.login(doctor_key), store.login(nurse_key)
    fields = {
        "kind": "check-appointment", "label": "合成患者", "instruction": "合成安排。",
        "provenance": "合成签署", "contact": "010-55550123，工作日 9–17 点",
        "appointment": (local_day() + timedelta(days=2)).isoformat(),
    }
    visit = store.publish(doctor, fields, uuid4().hex, nurse=nurse)["id"]
    invitation = store.release_invitation(coordinator, visit, 1, uuid4().hex)

    with live_url(store.path, "--pilot") as address, browser.new_context(viewport={"width": 320, "height": 815}) as phone:
        page = phone.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(address + "/preparation#invite=" + invitation)
        note = page.get_by_label("想告诉护士的变化")
        submit = page.get_by_role("button", name="提交近况", exact=True)
        receipt = page.get_by_role("region", name="本次近况提交")
        marker = "() => sessionStorage.getItem('continu-report-receipt')"

        first = "原请求已到达的合成近况。"
        note.fill(first)
        interrupt_report(page, "/checkins", lose_receipt=True)
        submit.press("Enter")
        expect(receipt).to_contain_text("提交结果待确认")
        first_id = page.evaluate("window.syntheticStoredReport")
        assert page.evaluate(marker).startswith(visit + ":")
        assert first not in page.evaluate("JSON.stringify(sessionStorage)")
        page.reload()
        expect(receipt).to_contain_text("上次提交已记录")
        expect(receipt.locator("time")).to_be_visible()
        expect(receipt).to_be_focused()
        expect(note).to_have_value("")
        expect(submit).to_be_disabled()
        capture(page, "1-reloaded-confirmed", full_page=False)
        receipt.get_by_role("button", name="查看这条近况").press("Enter")
        expect(page.locator("#checkin-" + first_id)).to_be_focused()
        expect(page.locator("#checkin-" + first_id)).to_contain_text(first)
        assert page.evaluate(marker) is None
        assert [entry["id"] for entry in store.checkins(coordinator, visit)["entries"]] == [first_id]

        def delayed_submit(body):
            note.fill(body)
            page.evaluate("""() => {
                const send = window.fetch;
                window.fetch = async (url, options) => {
                    if (options?.method === "POST" && url.endsWith("/checkins")) {
                        const { method, headers, body } = options;
                        window.syntheticDelayedReport = { url, options: { method, headers, body } };
                        throw new TypeError("synthetic request disconnect");
                    }
                    return send(url, options);
                };
            }""")
            submit.press("Enter")
            expect(receipt).to_contain_text("提交结果待确认")
            pending = page.evaluate("window.syntheticDelayedReport")
            assert body not in page.evaluate("JSON.stringify(sessionStorage)")
            page.reload()
            expect(receipt).to_contain_text("暂未查到这次提交")
            expect(note).to_have_value("")
            expect(submit).to_be_disabled()
            return pending

        def release(pending):
            return page.evaluate("""async ({ url, options }) => {
                const result = await fetch(url, options);
                return { status: result.status, body: await result.json() };
            }""", pending)

        pending = delayed_submit("已断线且未到达的合成近况。")
        page.get_by_role("link", name="查看提交状态").press("Enter")
        expect(receipt).to_be_focused()
        capture(page, "2-reloaded-unconfirmed", full_page=False)
        page.evaluate("""() => {
            const send = window.fetch;
            window.fetch = async (url, options) => {
                const reply = await send(url, options);
                if (url.endsWith("/checkin-receipt") && JSON.parse(options.body).action === "finish") {
                    window.fetch = send;
                    throw new TypeError("synthetic receipt disconnect");
                }
                return reply;
            };
        }""")
        receipt.get_by_role("button", name="结束这次提交并重新填写").press("Enter")
        expect(receipt).to_contain_text("暂时无法核对")
        expect(receipt).to_be_focused()
        expect(submit).to_be_disabled()
        receipt.get_by_role("button", name="核对这次提交").press("Enter")
        expect(receipt).to_contain_text("上次提交已结束")
        expect(receipt).to_be_focused()
        assert release(pending)["status"] == 409
        assert [entry["id"] for entry in store.checkins(coordinator, visit)["entries"]] == [first_id]
        capture(page, "3-original-closed", full_page=False)
        receipt.get_by_role("button", name="重新填写近况").press("Enter")
        expect(note).to_be_focused()
        expect(submit).to_be_enabled()

        second = "在核对和结束之间到达的合成近况。"
        pending = delayed_submit(second)
        arrived = release(pending)
        assert arrived["status"] == 201
        receipt.get_by_role("button", name="结束这次提交并重新填写").press("Enter")
        expect(receipt).to_contain_text("上次提交已记录")
        expect(receipt).to_be_focused()
        receipt.get_by_role("button", name="查看这条近况").press("Enter")
        saved = page.locator("#checkin-" + arrived["body"]["id"])
        expect(saved).to_be_focused()
        expect(saved).to_contain_text(second)
        assert {entry["id"] for entry in store.checkins(coordinator, visit)["entries"]} == {first_id, arrived["body"]["id"]}
        assert page.evaluate(marker) is None

        pending = delayed_submit("结束后准备重新填写的合成近况。")
        receipt.get_by_role("button", name="结束这次提交并重新填写").press("Enter")
        expect(note).to_be_focused()
        expect(submit).to_be_enabled()
        assert release(pending)["status"] == 409
        assert page.evaluate(marker) is None

        delayed_submit("退出前的合成近况。")
        page.get_by_role("button", name="退出", exact=True).click()
        expect(page.get_by_role("heading", name="查看我的复诊安排")).to_be_visible()
        assert page.evaluate(marker) is None
        assert not errors


@pytest.mark.parametrize("already_separate", [False, True], ids=["ordinary-crosses-day", "separate-retry"])
def test_recovered_patient_report_keeps_original_day_out_of_new_checkin(browser, cadence, already_separate):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成补记医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成补记护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成补记患者", "instruction": "合成复诊说明。", "provenance": "合成签署",
        "appointment": (first + timedelta(days=4)).isoformat(), "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invitation, role="patient")
    marker = "JSON.stringify(sessionStorage)"
    message = "首日已经填过的合成近况，刷新后重新输入。"
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 390, "height": 844},
    ) as phone:
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invitation)
        expect(page.get_by_role("heading", name="合成补记患者", exact=True)).to_be_visible()
        note = page.get_by_label("想告诉护士的变化")
        note.fill(message)
        submit = page.get_by_role("button", name="提交近况", exact=True)
        separate = page.get_by_role("button", name="作为独立近况继续", exact=True)
        if already_separate:
            move(1, 17)
            separate.click(timeout=8500)
        page.evaluate("""() => {
          const send = window.fetch;
          window.fetch = async (url, options) => {
            if (options?.method === "POST" && url.endsWith("/checkins")) {
              window.syntheticOriginalReport = JSON.parse(options.body);
              throw new TypeError("synthetic lost request");
            }
            return send(url, options);
          };
        }""")
        submit.press("Enter")
        receipt = page.get_by_role("region", name="本次近况提交")
        expect(receipt).to_contain_text("提交结果待确认")
        original = page.evaluate("window.syntheticOriginalReport")
        assert original["prepared_day"] == first.isoformat()
        assert (original.get("separate") == "1") == already_separate
        assert message not in page.evaluate(marker)
        assert store.checkins(patient, visit)["entries"] == []
        if not already_separate:
            move(1, 17)
        page.reload()
        expect(receipt).to_contain_text("暂未查到这次提交")
        receipt.get_by_role("button", name="结束这次提交并重新填写", exact=True).press("Enter")
        expect(note).to_be_focused()
        expect(note).to_have_value("")
        if not already_separate:
            expect(submit).to_be_disabled()
            note.fill(message)
            note.clear()
            note.fill(message)
            reload_plan = page.get_by_role("button", name="更新计划", exact=True)
            with page.expect_response(lambda response: response.url.endswith("/checkins") and response.ok):
                reload_plan.click()
            expect(reload_plan).to_be_enabled()
            expect(submit).to_be_disabled()
            separate.click()
        expect(page.get_by_text("将补记 " + first.isoformat() + " 填写的近况。今天的签到可以另填。", exact=True)).to_be_visible()
        note.fill(message)
        note.clear()
        note.fill(message)
        with page.expect_response(lambda response: response.url.endswith("/checkins")
                                  and response.request.method == "POST") as saved:
            submit.press("Enter")
        assert saved.value.status == 201
        sent = saved.value.request.post_data_json
        assert sent["separate"] == "1" and sent["prepared_day"] == first.isoformat()
        records = store.checkins(patient, visit)["entries"]
        assert [(item["body"], item["draft_day"], item["separate"]) for item in records] == [(message, first.isoformat(), True)]
        assert scheduler.status(patient, visit)["today"]["stage"] == "overdue"
        expect(page.get_by_text("原填写日期 " + first.isoformat(), exact=True)).to_be_visible()
        capture(page, "patient-reloaded-prior-day-report-" + ("separate" if already_separate else "ordinary"), full_page=False)


def test_ordinary_report_recovers_after_read_disconnect_and_nurse_handoff(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "patient-report.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse, nurse_key = store.issue_staff("合成当班护士", "nurse")
    backup, _ = store.issue_staff("合成接班护士", "nurse")
    earlier, _ = store.issue_staff("合成临时护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    ops = store.login(terminal_key)
    doctor = store.login(doctor_key)
    fields = {
        "kind": "check-appointment", "label": "合成患者", "instruction": "合成安排。",
        "provenance": "合成签署", "contact": "010-55550123，工作日 9–17 点",
        "appointment": (local_day() + timedelta(days=2)).isoformat(),
    }
    visit = store.publish(doctor, fields, uuid4().hex, nurse=nurse)["id"]
    invitation = store.release_invitation(store.login(nurse_key), visit, 1, uuid4().hex)

    with live_url(store.path, "--pilot") as address, browser.new_context(viewport={"width": 320, "height": 815}) as phone:
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invitation)
        text = page.get_by_label("想告诉护士的变化")
        submit = page.get_by_role("button", name="提交近况", exact=True)
        receipt = page.get_by_role("region", name="本次近况提交")
        first = "已提交的合成普通近况。"
        text.fill(first)
        interrupt_report(page, "/checkins")
        with page.expect_response("**/checkins") as stored:
            submit.press("Enter")
        assert stored.value.status == 201
        expect(receipt).to_be_focused()
        expect(receipt).to_contain_text("近况已记录")
        expect(submit).to_be_disabled()
        with page.expect_response("**/checkins") as reread:
            receipt.get_by_role("button", name="重新读取近况").press("Enter")
        assert reread.value.request.method == "GET"
        expect(page.get_by_role("region", name="近况记录").get_by_text(first, exact=True)).to_be_visible()
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins").fetchone()[0] == 1
        saved = page.locator("#checkin-" + stored.value.json()["id"])
        expect(saved).to_be_focused()
        expect(saved).to_contain_text("已记录 · 等待护士查看")

        second = "护士换班时还没送出的合成草稿。"
        text.fill(second)
        page.get_by_label("和上次比怎么样？").select_option("better")
        page.expose_function("beginSyntheticHandoffPause", lambda: store.terminal_revoke(ops, nurse))
        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            if (options?.method === "POST" && url.endsWith("/checkins")) {
              window.fetch = fetchNow;
              await window.beginSyntheticHandoffPause();
            }
            return fetchNow(url, options);
          };
        }""")
        with page.expect_response("**/checkins") as unavailable:
            submit.press("Enter")
        assert unavailable.value.status == 409
        panel = page.get_by_role("region", name="近况记录")
        expect(panel).to_contain_text("线上近况暂不能提交")
        expect(text).to_have_value(second)
        expect(panel.get_by_role("link", name="查看随访电话")).to_be_visible()
        expect(submit).to_be_disabled()
        state = panel.locator("#checkin-reception-status")
        expect(state).to_be_focused()
        page.keyboard.press("Alt+Tab" if browser.browser_type.name == "webkit" else "Tab")
        recheck = panel.get_by_role("button", name="重新查看能否提交")
        expect(recheck).to_be_focused()
        recheck.press("Enter")
        expect(state).to_be_focused()
        capture(page, "patient-report-preserved-during-handoff", full_page=False)

        text.focus()
        text.evaluate("input => input.setSelectionRange(4, 4)")
        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.recoveryReads = [];
          window.fetch = (url, options) => {
            if (!options?.method && url.startsWith("/api/visits/")) window.recoveryReads.push(url);
            return fetchNow(url, options);
          };
        }""")
        def assign(recipient):
            entry = store.terminal_status(ops)["visits"][0]
            store.terminal_reassign(ops, visit, "nurse", recipient, entry["nurse_basis"], uuid4().hex)

        assign(backup)
        expect(state).to_contain_text("随访人员已可接收", timeout=9000)
        expect(submit).to_be_enabled()
        expect(text).to_be_focused()
        expect(text).to_have_value(second)
        assert text.evaluate("input => input.selectionStart") == 4
        expect(page.get_by_label("和上次比怎么样？")).to_have_value("better")
        expect(page.locator("#followup-contact-heading")).to_contain_text("合成接班护士")
        reads = page.evaluate("() => window.recoveryReads")
        assert reads and all(request.endswith("/cadence") for request in reads)
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins").fetchone()[0] == 1
        capture(page, "patient-report-auto-recovered", full_page=False)

        assign(earlier)
        old_contact = page.evaluate("""async visit => {
          const path = "/api/visits/" + visit + "/cadence";
          const fetchNow = window.fetch;
          const earlier = await (await fetchNow(path)).json();
          window.fetch = (url, options) => {
            if (url !== path) return fetchNow(url, options);
            window.fetch = fetchNow;
            return new Promise(resolve => {
              window.releaseOldReception = () => resolve(Response.json(earlier));
              document.documentElement.dataset.oldReception = "held";
            });
          };
          return earlier.reception.coordinator;
        }""", visit)
        assert old_contact == "合成临时护士"
        expect(page.locator("html")).to_have_attribute("data-old-reception", "held", timeout=8500)
        assign(backup)
        with page.expect_response("**/cadence", timeout=8500):
            pass
        page.evaluate("""async () => {
          await new Promise(requestAnimationFrame);
          window.releaseOldReception();
          await new Promise(requestAnimationFrame);
          await new Promise(requestAnimationFrame);
        }""")
        expect(page.locator("#followup-contact-heading")).to_contain_text("合成接班护士")
        expect(text).to_be_focused()
        submit.press("Enter")
        expect(panel.get_by_text(second, exact=True)).to_be_visible()
        with store.tx() as db:
            assert [row["body"] for row in db.execute("SELECT body FROM followup_checkins ORDER BY rowid")] == [first, second]

        page.expose_function("changeSyntheticPlanDuringRead", lambda: store.replace(
            doctor, visit, 1, False, {**fields, "contact": "010-55550987，工作日 9–17 点"},
        ))
        page.evaluate("""visit => {
          const path = "/api/visits/" + visit;
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            if (url !== path) return fetchNow(url, options);
            window.fetch = fetchNow;
            const old = await fetchNow(url, options);
            await window.changeSyntheticPlanDuringRead();
            return old;
          };
        }""", visit)
        page.get_by_role("button", name="更新计划", exact=True).click()
        call = page.locator("#followup-contact").get_by_role("link", name="现在拨打")
        expect(call).to_have_attribute("href", "tel:01055550987")
        expect(submit).to_be_enabled()
        store.replace(doctor, visit, 2, False, {**fields, "contact": "010-55550876，工作日 9–17 点"})
        expect(panel).to_contain_text("随访安排有更新", timeout=8500)
        expect(call).to_be_hidden()
        expect(submit).to_be_disabled()
        panel.get_by_role("button", name="打开最新随访安排").press("Enter")
        expect(call).to_have_attribute("href", "tel:01055550876")
        expect(submit).to_be_enabled()


def test_patient_knows_what_to_do_when_a_callback_is_due_but_the_nurse_is_being_replaced(browser, cadence):
    from uuid import uuid4

    schedule, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成原护士", "nurse")
    successor, next_key = store.issue_staff("合成接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成医院终端", "terminal")
    doctor, nurse, terminal, next_nurse = map(store.login, (doctor_key, nurse_key, terminal_key, next_key))
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成回访交班患者", "instruction": "合成出院安排。",
        "provenance": "合成签署", "appointment": (first + timedelta(days=4)).isoformat(),
        "contact": "010-55550123，工作日 9–17 点",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, schedule)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    move(0, 17)
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.plan_callback(nurse, visit, task["id"], first.isoformat() + "T17:30", uuid4().hex, task["basis"])
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 320, "height": 820}, has_touch=True,
    ) as context:
        page = context.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        progress = page.get_by_role("region", name="护士回访进展")
        status = progress.get_by_role("status")
        expect(status).to_contain_text("下次回拨安排")
        field = page.get_by_label("想告诉护士的变化")
        draft = "保留正在填写的合成近况，接班后继续。"
        field.fill(draft)
        field.evaluate("node => { window.beforeCallbackHandoff = node; node.setSelectionRange(3, 7); }")
        store.terminal_revoke(terminal, nurse_id)
        move(0, 18)
        expect(status).to_contain_text("回访待交接", timeout=8500)
        expect(status).to_contain_text("17:30")
        expect(status).to_contain_text("交接完成前，回拨时间待确认")
        expect(status).not_to_contain_text("已到回拨时间")
        expect(field).to_be_focused()
        assert field.evaluate("node => node === window.beforeCallbackHandoff && node.selectionStart === 3")
        progress.get_by_role("link", name="查看随访科室联系方式", exact=True).press("Enter")
        contact = page.locator("#followup-contact")
        expect(contact).to_be_focused()
        expect(contact.get_by_role("link", name="现在拨打")).to_have_attribute("href", "tel:01055550123")
        expect(contact).to_contain_text("工作日 9–17 点")
        capture(page, "patient-callback-handoff-has-a-clear-clinic-route", full_page=False)
        field.focus()
        staffing = store.terminal_status(terminal)["visits"][0]
        store.terminal_reassign(terminal, visit, "nurse", successor, staffing["nurse_basis"], uuid4().hex)
        expect(status).to_contain_text("已到回拨时间", timeout=8500)
        expect(status).to_contain_text("17:30")
        expect(status).not_to_contain_text("回访待交接")
        expect(field).to_be_focused()
        expect(field).to_have_value(draft)
        assert field.evaluate("node => node === window.beforeCallbackHandoff && node.selectionStart === 3")
        updated = scheduler.status(next_nurse, visit)["tasks"][0]
        assert updated["id"] == task["id"] and len(updated["bookings"]) == 1 and updated["attempt_count"] == 1


@pytest.mark.parametrize("paused", [False, True], ids=["active", "paused"])
def test_patient_can_reload_changed_phone_from_due_callback(browser, cadence, paused):
    from uuid import uuid4

    schedule, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成电话医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成电话护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    plan = {
        "kind": "check-appointment", "label": "合成电话患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": (first + timedelta(days=4)).isoformat(),
        "contact": "010-55550123，工作日 9–17 点",
    }
    visit = store.publish(doctor, plan, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, schedule)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 390, "height": 844}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        expect(page.get_by_role("heading", name="合成电话患者", exact=True)).to_be_visible()
        move(0, 17)
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.plan_callback(nurse, visit, task["id"], first.isoformat() + "T18:00", uuid4().hex, task["basis"])
        if paused:
            signed = scheduler.status(patient, visit)["schedule"]["id"]
            scheduler.patient_pause(patient, visit, signed, (first + timedelta(days=1)).isoformat(), uuid4().hex)
        move(0, 18)
        progress = page.get_by_role("region", name="护士回访进展")
        expect(progress.get_by_role("status")).to_contain_text("已到回拨时间", timeout=8500)
        draft = page.get_by_label("想告诉护士的变化")
        note = "合成草稿，核对随访电话后继续。"
        draft.fill(note)
        updated = {**plan, "contact": "010-55550987，工作日 8–16 点"}
        store.replace(doctor, visit, 1, False, updated)
        contact = page.locator("#followup-contact")
        expect(contact.get_by_role("link", name="现在拨打", exact=True)).to_be_hidden(timeout=8500)
        progress.get_by_role("link", name="联系随访人员", exact=True).press("Enter")
        expect(contact).to_be_focused()
        assert contact.get_by_text(plan["contact"], exact=True).count() == 0
        refresh = contact.get_by_role("button", name="查看最新随访电话", exact=True)
        expect(refresh).to_be_in_viewport()
        page.evaluate("""visit => {
          const real = window.fetch;
          window.fetch = (url, options) => {
            if (url === "/api/visits/" + visit && !options?.method) {
              window.fetch = real;
              return Promise.reject(new TypeError("synthetic contact refresh interruption"));
            }
            return real(url, options);
          };
        }""", visit)
        refresh.press("Enter")
        expect(contact.get_by_role("status")).to_contain_text("暂时无法读取随访电话。")
        expect(contact.get_by_role("link", name="现在拨打", exact=True)).to_be_hidden()
        expect(refresh).to_be_focused()
        if paused:
            page.evaluate("""visit => {
              const real = window.fetch;
              window.fetch = async (url, options) => {
                if (url === "/api/visits/" + visit && !options?.method) {
                  window.fetch = real;
                  await new Promise(resolve => { window.releaseSyntheticContactRead = resolve; });
                }
                return real(url, options);
              };
            }""", visit)
        refresh.press("Enter")
        if paused:
            page.wait_for_function("() => typeof window.releaseSyntheticContactRead === 'function'")
            draft.focus()
            draft.evaluate("node => node.setSelectionRange(2, 7)")
            page.evaluate("() => window.releaseSyntheticContactRead()")
        call = contact.get_by_role("link", name="现在拨打", exact=True)
        expect(call).to_have_attribute("href", "tel:01055550987")
        if paused:
            expect(draft).to_be_focused()
            assert draft.evaluate("node => node.selectionStart === 2 && node.selectionEnd === 7")
        else:
            expect(call).to_be_focused()
        expect(contact).to_contain_text("工作日 8–16 点")
        expect(draft).to_have_value(note)
        expect(progress.get_by_role("status")).to_contain_text("18:00")
        capture(page, "patient-finds-updated-phone-" + ("paused" if paused else "active"), full_page=False)


@pytest.mark.parametrize("earlier_missing", [False, True])
def test_saved_late_report_does_not_present_stale_missed_checkin_or_callback(browser, cadence, earlier_missing):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    today = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成补报患者", "instruction": "合成随访安排。",
        "provenance": "合成签署", "contact": "010-55550123，工作日 9–17 点",
        "appointment": (today + timedelta(days=2)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    starts = move(-1, 8).date() if earlier_missing else today
    scheduler.sign(doctor, visit, {**fields, "starts": starts.isoformat(), "ends": today.isoformat()})
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    move(0, 17)
    task = scheduler.status(nurse, visit)["tasks"][0]
    assert task["missing"] == 1 + earlier_missing
    scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    updated = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.plan_callback(nurse, visit, task["id"], today.isoformat() + "T18:00", uuid4().hex, updated["basis"])

    with voice_browser_server(store.path, None) as address, browser.new_context(viewport={"width": 390, "height": 844}) as phone:
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invitation)
        checkin = page.get_by_role("region", name="出院计划签到")
        progress = page.get_by_role("region", name="护士回访进展")
        expect(checkin.get_by_role("heading", name="今天的近况还没填写")).to_be_visible()
        expect(progress.get_by_text("下次回拨安排", exact=False)).to_contain_text("18:00")
        page.get_by_label("想告诉护士的变化").fill("今天主动补填的合成近况。")
        page.route("**/cadence", lambda route: route.abort())
        interrupt_report(page, "/checkins")
        with page.expect_response("**/checkins") as stored:
            page.get_by_role("button", name="提交近况", exact=True).click()
        assert stored.value.status == 201
        receipt = page.get_by_role("region", name="本次近况提交")
        expect(receipt).to_be_focused()
        expect(receipt).to_contain_text("近况已记录")
        expect(receipt).to_be_in_viewport()
        actual = scheduler.status(nurse, visit)["tasks"][0]
        assert actual["missing"] == int(earlier_missing)
        assert actual["outcome"] == ("no_answer" if earlier_missing else "reported")
        expect(checkin.get_by_role("heading", name="签到状态待更新")).to_be_visible()
        expect(checkin.get_by_role("button", name="确认签到", exact=True)).to_have_count(0)
        expect(progress.get_by_role("status")).to_have_text("回访状态待更新")
        expect(progress.get_by_role("link", name="联系随访人员")).to_be_visible()
        capture(page, "late-report-ack-without-read" + ("-earlier-missing" if earlier_missing else ""), full_page=False)
        progress.scroll_into_view_if_needed()
        capture(page, "late-report-awaiting-cadence" + ("-earlier-missing" if earlier_missing else ""), full_page=False)

        if earlier_missing:
            awaiting = checkin.get_by_role("link", name="查看提交状态", exact=True)
            awaiting.focus()
            page.unroute("**/cadence")
            expect(progress.get_by_role("status")).to_contain_text("下次回拨安排", timeout=8500)
            expect(progress.get_by_role("status")).to_contain_text("18:00")
            expect(awaiting).to_be_focused()
            page.route("**/cadence", lambda route: route.abort())
            page.get_by_role("button", name="今天先做什么", exact=True).click()
            expect(page.locator("#personal-answer")).to_be_focused()
            expect(checkin.get_by_role("heading", name="签到状态待更新")).to_be_visible()
            expect(progress.get_by_role("status")).to_contain_text("下次回拨安排")
        page.unroute("**/cadence")
        receipt.get_by_role("button", name="重新读取近况").click()
        expect(checkin.get_by_role("heading", name="今天已记录")).to_be_visible()
        record = page.locator("#checkin-" + stored.value.json()["id"])
        expect(record).to_be_focused()
        if earlier_missing:
            expect(progress.get_by_role("status")).to_contain_text("18:00")
        else:
            expect(progress).to_be_hidden()


def test_callback_editor_keeps_time_and_focus_when_another_page_records_no_answer(browser, cadence):
    from datetime import datetime
    from uuid import uuid4

    from continucare_v2.pilot_cadence import SHANGHAI

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成值班护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    now = datetime.now(SHANGHAI).replace(second=0, microsecond=0)
    first = move(-2, 8, tick=False).date().isoformat()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成回访患者", "instruction": "合成随访计划。",
        "provenance": "合成签署", "appointment": (now.date() + timedelta(days=4)).isoformat(),
        "contact": "演练专线，工作日 9–17 点",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, {**fields, "starts": first, "ends": first})
    store.release_invitation(nurse, visit, 1, uuid4().hex)
    move(-2, 17)

    def current_task():
        return scheduler.status(nurse, visit)["tasks"][0]

    task = current_task()
    scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    task = current_task()
    due = (now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M")
    scheduler.plan_callback(nurse, visit, task["id"], due, uuid4().hex, task["basis"])
    move(0, now.hour, now.minute)
    draft_time = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
    revised_time = (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    desk_time = (now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 320, "height": 568}, has_touch=True, locale="zh-CN") as mobile,
        browser.new_context(viewport={"width": 1280, "height": 900}) as web,
    ):
        errors = []

        def open_case(context):
            page = context.new_page()
            page.on("pageerror", lambda problem: errors.append(str(problem)))
            page.goto(address + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(nurse_key)
            page.get_by_role("button", name="进入工作区").click()
            expect(page.get_by_role("region", name="请电话核对近况")).to_be_visible()
            return page

        desk = open_case(web)
        phone = open_case(mobile)
        phone.bring_to_front()
        card = phone.get_by_role("region", name="请电话核对近况")
        desk_card = desk.get_by_role("region", name="请电话核对近况")
        expect(card.get_by_text("已到回拨时间", exact=False)).to_be_visible()
        card.get_by_text("调整下次回拨", exact=True).click()
        time_field = card.get_by_label("回拨时间（上海时间）")
        time_field.fill(draft_time)
        card.get_by_text("添加交班记录", exact=True).click()
        note = card.get_by_label("交班记录", exact=True)
        note.fill("合成文本。家里希望客服再核对可接听时段。")
        time_field.focus()
        time_field.evaluate("node => { window.syntheticCallbackTime = node; }")
        phone.evaluate("""async () => {
          const realFetch = window.fetch;
          const path = "/api/visits/" + new URL(location.href).searchParams.get("visit") + "/cadence";
          const oldResponse = await (await realFetch(path)).json();
          window.fetch = (url, options) => {
            if (url !== path || options?.method) return realFetch(url, options);
            window.fetch = realFetch;
            return new Promise(resolve => {
              document.documentElement.dataset.syntheticOldCallbackHeld = "true";
              window.releaseSyntheticOldCallback = () => resolve(Response.json(oldResponse));
            });
          };
        }""")
        expect(phone.locator("html")).to_have_attribute("data-synthetic-old-callback-held", "true", timeout=8500)
        desk.bring_to_front()
        desk_card.get_by_role("button", name="按约回拨未接", exact=True).click()
        expect(desk_card.get_by_text("查看回访记录（已尝试 2 次）", exact=True)).to_be_visible()
        assert current_task()["attempt_count"] == 2

        phone.bring_to_front()
        expect(card.get_by_text("此回访已新增拨打记录。", exact=False)).to_be_visible(timeout=8500)
        expect(card.get_by_text("已到回拨时间", exact=False)).to_have_count(0)
        expect(card.get_by_text("查看回访记录（已尝试 2 次）", exact=True)).to_be_visible()
        expect(time_field).to_be_focused()
        expect(time_field).to_have_value(draft_time)
        assert time_field.evaluate("node => node === window.syntheticCallbackTime")
        save = card.get_by_role("button", name="保存回拨时间")
        expect(save).to_be_disabled()
        expect(card.get_by_role("button", name="未联系上", exact=True)).to_be_disabled()
        phone.evaluate("""async () => {
          window.releaseSyntheticOldCallback();
          await new Promise(requestAnimationFrame);
        }""")
        expect(card.get_by_text("已到回拨时间", exact=False)).to_have_count(0)
        expect(save).to_be_disabled()
        capture(phone, "nurse-callback-notice-keeps-time", full_page=False)

        summary = card.get_by_text("回访有更新，先核对", exact=True)
        summary.click()
        expect(summary).to_be_visible()
        expect(card.get_by_role("button", name="未联系上", exact=True)).to_be_disabled()
        summary.click()
        expect(time_field).to_have_value(draft_time)
        time_field.fill(revised_time)
        review = card.get_by_role("button", name="已核对，继续调整回拨")
        review.press("Enter")
        expect(time_field).to_be_focused()
        expect(time_field).to_have_value(revised_time)
        expect(note).to_have_value("合成文本。家里希望客服再核对可接听时段。")
        expect(card.get_by_role("button", name="已核对，继续登记交班记录", exact=True)).to_have_count(0)
        expect(save).to_be_enabled()
        save.focus()
        desk.bring_to_front()
        desk_card.get_by_text("安排下次回拨", exact=True).click()
        desk_card.get_by_label("回拨时间（上海时间）").fill(desk_time)
        desk_card.get_by_role("button", name="保存回拨时间").click()
        expect(desk_card.get_by_text("下次回拨 ·", exact=False)).to_contain_text(desk_time[-5:])
        phone.bring_to_front()
        expect(card.get_by_text("回访已有更新。", exact=False)).to_be_visible(timeout=8500)
        expect(card.get_by_text("此回访已新增拨打记录。", exact=False)).to_have_count(0)
        expect(review).to_be_focused()
        expect(time_field).to_have_value(revised_time)
        expect(save).to_be_disabled()
        review.press("Enter")
        with phone.expect_response("**/cadence/callback") as booked:
            save.press("Enter")
        assert booked.value.ok
        expect(card.get_by_text("下次回拨 ·", exact=False)).to_contain_text(revised_time[-5:])
        task = current_task()
        assert task["attempt_count"] == 2
        assert len(task["bookings"]) == 3
        assert not errors


def test_callback_receipts_keep_saved_read_failure_and_unknown_booking_separate(browser, cadence):
    from datetime import datetime
    from uuid import uuid4

    from continucare_v2.pilot_cadence import SHANGHAI

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成登记护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    now = datetime.now(SHANGHAI).replace(second=0, microsecond=0)
    first = move(-2, 8, tick=False).date().isoformat()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成回访回执", "instruction": "合成计划。",
        "provenance": "合成签署", "appointment": (now.date() + timedelta(days=4)).isoformat(),
        "contact": "演练专线，工作日 9–17 点",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, {**fields, "starts": first, "ends": first})
    store.release_invitation(nurse, visit, 1, uuid4().hex)
    move(-2, 17)

    def current_task():
        return scheduler.status(nurse, visit)["tasks"][0]

    task = current_task()
    scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    task = current_task()
    due = (now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M")
    scheduler.plan_callback(nurse, visit, task["id"], due, uuid4().hex, task["basis"])
    move(0, now.hour, now.minute)
    draft = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
    alternate = (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    with live_url(store.path, "--pilot") as address, browser.new_context(
        viewport={"width": 320, "height": 620}, locale="zh-CN",
    ) as phone:
        page = phone.new_page()
        errors = []
        page.on("pageerror", lambda problem: errors.append(str(problem)))
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区").click()
        card = page.get_by_role("region", name="请电话核对近况")
        receipt = card.get_by_role("region", name="回访提交回执")
        expect(card.get_by_text("已到回拨时间", exact=False)).to_contain_text(due[-5:])
        with page.expect_response("**/cadence/action") as earlier:
            card.get_by_role("button", name="提前拨打未接", exact=True).press("Enter")
        assert earlier.value.ok and earlier.value.request.post_data_json["disposition"] == "keep"
        expect(card.get_by_text("已到回拨时间", exact=False)).to_contain_text(due[-5:])
        expect(card.get_by_text("最近一次处理", exact=False)).to_contain_text("提前拨打未接")
        capture(page, "nurse-earlier-attempt-keeps-due-booking", full_page=False)
        card.get_by_text("调整下次回拨", exact=True).click()
        time_field = card.get_by_label("回拨时间（上海时间）")
        time_field.fill(draft)
        interrupt_report(page, "/cadence/action")
        with page.expect_response("**/cadence/action") as handled:
            card.get_by_role("button", name="按约回拨未接", exact=True).press("Enter")
        assert handled.value.ok and handled.value.request.post_data_json["disposition"] == "due"
        expect(receipt).to_contain_text("本次联系结果已记录")
        expect(receipt).to_be_focused()
        expect(card.get_by_text("已到回拨时间", exact=False)).to_have_count(0)
        expect(card.get_by_role("button", name="按约回拨未接", exact=True)).to_be_disabled()
        expect(card.get_by_role("button", name="保存回拨时间")).to_be_disabled()
        expect(card.get_by_text("上次读取的回访记录", exact=False)).to_be_visible()
        expect(time_field).to_have_value(draft)
        capture(page, "nurse-confirmed-attempt-waits-for-read", full_page=False)
        page.get_by_role("button", name="返回计划列表").click()
        row = page.get_by_role("button", name="合成回访回执", exact=False)
        expect(row).to_contain_text("回访提交待核对")
        row.press("Enter")
        expect(receipt).to_be_focused()
        expect(receipt).to_contain_text("本次联系结果已记录")
        expect(time_field).to_have_value(draft)

        requests = []
        page.on("request", lambda outgoing: requests.append(outgoing.method))
        receipt.get_by_role("button", name="重新读取回访").press("Enter")
        expect(card.get_by_text("未安排下次回拨", exact=True)).to_be_visible()
        expect(receipt).to_have_count(0)
        assert requests and set(requests) == {"GET"}
        assert current_task()["attempt_count"] == 3
        assert len(current_task()["bookings"]) == 1 and current_task()["next_callback"] is None
        expect(time_field).to_have_value(draft)
        card.get_by_role("button", name="已核对，继续调整回拨").press("Enter")

        interrupt_report(page, "/cadence/callback", lose_receipt=True)
        with page.expect_response("**/cadence/callback") as placed:
            card.get_by_role("button", name="保存回拨时间").press("Enter")
        assert placed.value.ok
        expect(receipt).to_contain_text("回拨安排保存待确认")
        expect(receipt).to_contain_text(draft.replace("T", " "))
        expect(time_field).to_have_value(draft)
        expect(card.get_by_role("button", name="未联系上", exact=True)).to_be_disabled()
        capture(page, "nurse-booking-receipt-unknown", full_page=False)
        page.get_by_role("button", name="返回计划列表").click()
        expect(row).to_contain_text("回访提交待核对")
        expect(row).not_to_contain_text("下次回拨")
        row.press("Enter")
        expect(receipt).to_be_focused()
        expect(receipt).to_contain_text(draft.replace("T", " "))
        with page.expect_response("**/cadence/callback") as retried:
            receipt.get_by_role("button", name="重试保存原时点").press("Enter")
        assert retried.value.ok and retried.value.request.post_data_json == placed.value.request.post_data_json
        expect(card.get_by_text("下次回拨 ·", exact=False)).to_contain_text(draft[-5:])
        assert len(current_task()["bookings"]) == 2

        card.get_by_text("调整下次回拨", exact=True).click()
        time_field.fill(alternate)
        interrupt_report(page, "/cadence/callback", lose_receipt=True)
        with page.expect_response("**/cadence/callback") as changed:
            card.get_by_role("button", name="保存回拨时间").press("Enter")
        expect(receipt).to_contain_text("回拨安排保存待确认")
        with page.expect_response("**/cadence/contact-receipt") as checked:
            receipt.get_by_role("button", name="核对本次提交").press("Enter")
        assert checked.value.request.post_data_json["request_id"] == changed.value.request.post_data_json["request_id"]
        expect(receipt).to_contain_text("回拨安排已保存")
        expect(receipt.get_by_role("button", name="重试保存原时点")).to_have_count(0)
        requests.clear()
        receipt.get_by_role("button", name="重新读取回访").press("Enter")
        expect(card.get_by_text("下次回拨 ·", exact=False)).to_contain_text(alternate[-5:])
        assert requests and set(requests) == {"GET"}
        assert len(current_task()["bookings"]) == 3 and current_task()["attempt_count"] == 3

        new_time = (now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")

        def change_in_other_session():
            latest = current_task()
            scheduler.plan_callback(nurse, visit, latest["id"], new_time, uuid4().hex, latest["basis"])

        page.expose_function("syntheticChangeCallback", change_in_other_session)
        page.evaluate("""() => {
          const realFetch = window.fetch;
          let rejected = false;
          window.fetch = async (url, options) => {
            if (rejected && !options?.method && url.endsWith("/checkins")) {
              window.fetch = realFetch;
              return new Promise((_, reject) => {
                window.releaseSyntheticCallbackRead = () => reject(new TypeError("synthetic read interrupted"));
                document.documentElement.dataset.syntheticCallbackReadHeld = "true";
              });
            }
            if (options?.method === "POST" && url.endsWith("/cadence/action")) {
              await window.syntheticChangeCallback();
              const response = await realFetch(url, options);
              rejected = response.status === 409;
              return response;
            }
            return realFetch(url, options);
          };
        }""")
        with page.expect_response("**/cadence/action") as conflict:
            card.get_by_role("button", name="提前拨打未接", exact=True).press("Enter")
        assert conflict.value.status == 409
        expect(receipt).to_contain_text("本次登记未受理")
        expect(card.get_by_text("下次回拨 ·", exact=False)).to_have_count(0)
        expect(card.get_by_role("button", name="提前拨打未接", exact=True)).to_be_disabled()
        expect(receipt.get_by_role("button", name="重试原登记")).to_have_count(0)
        expect(page.locator("html")).to_have_attribute("data-synthetic-callback-read-held", "true")
        reread = receipt.get_by_role("button", name="重新读取回访")
        expect(reread).to_be_disabled()
        expect(receipt).to_contain_text("正在读取回访的最新状态")
        page.evaluate("window.releaseSyntheticCallbackRead()")
        expect(reread).to_be_enabled()
        reread.press("Enter")
        expect(card.get_by_text("下次回拨 ·", exact=False)).to_contain_text(new_time[-5:])
        assert current_task()["attempt_count"] == 3 and len(current_task()["bookings"]) == 4
        assert not errors


@pytest.mark.parametrize("operation,width", [("attempt", 390), ("booking", 1280)], ids=["phone-reload", "desktop-booking"])
def test_nurse_can_finish_an_unknown_callback_request_and_continue(browser, cadence, operation, width):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成回执医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成回执护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成回访登记患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": (first + timedelta(days=4)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient_token = store.login(invitation, role="patient")
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": width, "height": 844},
    ) as context:
        with browser.new_context() as patient_context:
            patient = patient_context.new_page()
            patient.goto(address + "/preparation#invite=" + invitation)
            expect(patient.get_by_role("heading", name="合成回访登记患者", exact=True)).to_be_visible()
        move(0, 17)

        def current():
            return scheduler.status(nurse, visit)["tasks"][0]

        task = current()
        scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        task = current()
        scheduler.plan_callback(nurse, visit, task["id"], first.isoformat() + "T18:00", uuid4().hex, task["basis"])
        original_booking = current()["next_callback"]
        page = context.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区").click()
        card = page.get_by_role("region", name="请电话核对近况")
        receipt = page.get_by_role("region", name="回访提交回执")
        time_box = card.get_by_label("回拨时间（上海时间）")
        intended = first.isoformat() + "T19:00"
        expect(card.get_by_text("下次回拨 ·", exact=False)).to_contain_text("18:00")
        endpoint = "/cadence/action" if operation == "attempt" else "/cadence/callback"
        page.evaluate("""endpoint => {
          const send = window.fetch;
          window.fetch = async (url, options) => {
            if (options?.method === "POST" && url.endsWith(endpoint)) {
              window.syntheticDelayedCallback = { url, options };
              window.fetch = send;
              throw new TypeError("synthetic lost registration");
            }
            return send(url, options);
          };
        }""", endpoint)
        if operation == "attempt":
            card.get_by_role("button", name="已接通，需继续", exact=True).press("Enter")
        else:
            card.get_by_text("调整下次回拨", exact=True).click()
            time_box.fill(intended)
            card.get_by_role("button", name="保存回拨时间", exact=True).press("Enter")
        expect(receipt).to_contain_text("保存待确认")
        delayed = page.evaluate("window.syntheticDelayedCallback")
        original = json.loads(delayed["options"]["body"])
        finish = receipt.get_by_role("button", name="结束旧提交，继续处理回访", exact=True)
        expect(finish).to_have_count(0)
        marker_key = "continu-nurse-callback-receipts"
        marker = page.evaluate("key => JSON.parse(sessionStorage.getItem(key))", marker_key)
        assert marker == [{"actor": nurse_id, "visit": visit, "operation": operation,
                           "task": task["id"], "requestId": original["request_id"]}]
        if operation == "attempt":
            page.reload()
            expect(receipt).to_be_focused()
            expect(receipt).to_be_in_viewport()
            expect(receipt.get_by_role("button", name="重试原登记", exact=True)).to_have_count(0)

        lookup = receipt.get_by_role("button", name="核对本次提交", exact=True)
        lookup.press("Enter")
        expect(finish).to_be_visible()
        expect(receipt).to_contain_text("暂未查到本次提交的记录。")
        if operation == "booking":
            task = current()
            scheduler.plan_callback(nurse, visit, task["id"], first.isoformat() + "T18:30", uuid4().hex, task["basis"])
        before = current()
        page.evaluate("""() => {
          const send = window.fetch;
          window.fetch = async (url, options) => {
            const result = await send(url, options);
            if (url.endsWith("/cadence/contact-receipt") && JSON.parse(options.body).action === "finish") {
              window.syntheticFinishReceipt = await result.json();
              window.fetch = send;
              throw new TypeError("synthetic lost finish response");
            }
            return result;
          };
        }""")
        with page.expect_response("**/cadence/contact-receipt") as answered:
            finish.press("Enter")
        assert answered.value.ok
        expect(receipt).to_contain_text("暂时无法核对本次提交。")
        assert page.evaluate("window.syntheticFinishReceipt") == {"saved": False, "finished": True}
        expect(receipt.get_by_role("button", name="重试原登记" if operation == "attempt" else "重试保存原时点")).to_have_count(0)
        assert current() == before
        if operation == "attempt":
            page.reload()
            expect(receipt).to_be_focused()
        else:
            page.evaluate("""() => {
              const send = window.fetch;
              window.fetch = (url, options) => {
                if (url.endsWith("/checkins") && !options?.method) {
                  window.fetch = send;
                  return Promise.reject(new TypeError("synthetic lost callback refresh"));
                }
                return send(url, options);
              };
            }""")
        with page.expect_response("**/cadence/contact-receipt") as verified:
            lookup.press("Enter")
        assert verified.value.request.post_data_json["request_id"] == original["request_id"]
        if operation == "booking":
            reread = receipt.get_by_role("button", name="重新读取回访", exact=True)
            expect(receipt).to_contain_text("旧提交已结束")
            expect(reread).to_be_enabled()
            expect(finish).to_have_count(0)
            expect(time_box).to_have_value(intended)
            with page.expect_response("**/checkins") as latest:
                reread.press("Enter")
            assert latest.value.request.method == "GET" and latest.value.ok
        expect(receipt).to_have_count(0)
        expect(card.get_by_text("旧提交已结束。", exact=True)).to_be_visible()
        assert page.evaluate("key => sessionStorage.getItem(key)", marker_key) is None
        late = page.evaluate("""async ({ url, options }) => {
          const result = await fetch(url, options);
          return { status: result.status, body: await result.json() };
        }""", delayed)
        assert late["status"] == 409 and late["body"]["code"] == "contact_request_closed"
        assert current() == before
        assert scheduler.status(patient_token, visit)["callback"]["at"] == before["next_callback"]
        capture(page, "nurse-recovered-closed-" + operation, full_page=False)
        if operation == "booking":
            expect(card.get_by_text("下次回拨 ·", exact=False)).to_contain_text("18:30")
            expect(time_box).to_have_value(intended)
            save = card.get_by_role("button", name="保存回拨时间", exact=True)
            expect(save).to_be_disabled()
            card.get_by_role("button", name="已核对，继续调整回拨", exact=True).press("Enter")
        else:
            assert scheduler.status(patient_token, visit)["callback"]["at"] == original_booking
            save = card.get_by_role("button", name="已接通，需继续", exact=True)
        with page.expect_response("**" + endpoint) as resubmitted:
            save.press("Enter")
        assert resubmitted.value.ok and resubmitted.value.request.post_data_json["request_id"] != original["request_id"]
        assert current()["closed_at"] is None
        assert current()["attempt_count"] == before["attempt_count"] + (operation == "attempt")
        assert len(current()["bookings"]) == len(before["bookings"]) + (operation == "booking")
        if operation == "attempt":
            expect(receipt).to_have_count(0)
            page.evaluate("""() => {
              const send = window.fetch;
              window.fetch = (url, options) => {
                if (options?.method === "POST" && url.endsWith("/cadence/action")) {
                  return Promise.reject(new TypeError("synthetic lost followup registration"));
                }
                return send(url, options);
              };
            }""")
            card.get_by_role("button", name="已联系并完成回访", exact=True).click()
            expect(receipt).to_contain_text("保存待确认")
            assert page.evaluate("key => sessionStorage.getItem(key)", marker_key)
            successor_id, successor_key = store.issue_staff("合成回执接班护士", "nurse")
            _, terminal_key = store.issue_staff("合成回执终端", "terminal")
            terminal = store.login(terminal_key)
            assignment = store.terminal_status(terminal)["visits"][0]["nurse_basis"]
            store.terminal_reassign(terminal, visit, "nurse", successor_id, assignment, uuid4().hex)
            page.reload()
            expect(page.get_by_role("heading", name="今日随访", exact=True)).to_be_visible()
            expect(page.get_by_role("alert")).to_contain_text("当前账号无法打开这项随访")
            expect(receipt).to_have_count(0)
            assert page.evaluate("key => sessionStorage.getItem(key)", marker_key) is None
            with browser.new_context() as successor_context:
                successor = successor_context.new_page()
                successor.goto(address + "/preparation?visit=" + visit)
                successor.get_by_label("访问码", exact=True).fill(successor_key)
                successor.get_by_role("button", name="进入工作区").click()
                followup = successor.get_by_role("region", name="请电话核对近况")
                expect(followup.get_by_text("最近一次处理", exact=False)).to_contain_text("已接通，需继续")
                expect(successor.get_by_role("region", name="回访提交回执")).to_have_count(0)
                followup.get_by_role("button", name="已联系并完成回访", exact=True).click()
                expect(successor.get_by_role("region", name="回访已结束")).to_be_visible()


@pytest.mark.parametrize("login_path", ["same-account", "second-tab", "different-account"])
def test_nurse_callback_receipt_reauthenticates_only_its_owner(browser, cadence, login_path):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成回执医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成原账号护士", "nurse")
    _, other_key = store.issue_staff("合成其他账号护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成会话过期患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": (first + timedelta(days=4)).isoformat(), "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    store.release_invitation(nurse, visit, 1, uuid4().hex)
    move(0, 17)
    with voice_browser_server(store.path, None) as address, browser.new_context(
        viewport={"width": 390, "height": 844},
    ) as context:
        page = context.new_page()

        def sign_in(screen, key):
            screen.get_by_label("访问码", exact=True).fill(key)
            screen.get_by_role("button", name="进入工作区", exact=True).click()

        page.goto(address + "/preparation?visit=" + visit)
        sign_in(page, nurse_key)
        task = page.get_by_role("region", name="请电话核对近况")
        contact = task.get_by_role("button", name="已接通，需继续", exact=True)
        expect(contact).to_be_enabled()
        page.evaluate("""() => {
          const real = window.fetch;
          window.fetch = async (url, options) => {
            const result = await real(url, options);
            if (options?.method === "POST" && url.endsWith("/cadence/action") && result.ok) {
              await result.json();
              window.fetch = real;
              throw new TypeError("synthetic lost accepted registration");
            }
            return result;
          };
        }""")
        with page.expect_response("**/cadence/action") as accepted:
            contact.press("Enter")
        assert accepted.value.ok
        request_id = accepted.value.request.post_data_json["request_id"]
        receipt = page.get_by_role("region", name="回访提交回执")
        expect(receipt).to_contain_text("联系结果保存待确认")
        stored = next(cookie["value"] for cookie in context.cookies() if cookie["name"] == "continucare_pilot")
        store.logout(stored)
        lookup = receipt.get_by_role("button", name="核对本次提交", exact=True)
        with page.expect_response("**/cadence/contact-receipt") as expired:
            lookup.press("Enter")
        assert expired.value.status == 401
        expect(page.get_by_role("heading", name="查看我的复诊安排")).to_be_visible()
        expect(receipt).to_have_count(0)
        assert page.evaluate("sessionStorage.getItem('continu-nurse-callback-receipts')") is None

        if login_path == "second-tab":
            another = context.new_page()
            another.goto(address + "/preparation")
            sign_in(another, nurse_key)
            expect(another.get_by_role("heading", name="今日随访", exact=True)).to_be_visible()
            page.bring_to_front()
        else:
            sign_in(page, other_key if login_path == "different-account" else nurse_key)
        if login_path != "different-account":
            expect(receipt).to_be_in_viewport()
            with page.expect_response("**/cadence/contact-receipt") as confirmed:
                lookup.press("Enter")
            assert confirmed.value.request.post_data_json["request_id"] == request_id
            assert confirmed.value.json()["saved"] is True
            expect(receipt).to_contain_text("本次联系结果已记录")
            receipt.get_by_role("button", name="重新读取回访", exact=True).press("Enter")
            expect(receipt).to_have_count(0)
            capture(page, "nurse-registration-recovered-after-" + login_path, full_page=False)
        else:
            expect(page.get_by_role("heading", name="今日随访", exact=True)).to_be_visible()
            expect(receipt).to_have_count(0)
            assert page.evaluate("sessionStorage.getItem('continu-nurse-callback-receipts')") is None
            page.get_by_role("button", name="退出", exact=True).click()
            page.goto(address + "/preparation?visit=" + visit)
            sign_in(page, nurse_key)
            expect(task.get_by_text("最近一次处理", exact=False)).to_contain_text("已接通，需继续")
            expect(receipt).to_have_count(0)
        assert scheduler.status(nurse, visit)["tasks"][0]["attempt_count"] == 1


def test_phone_staff_can_find_a_known_followup_outside_the_current_queue_filter(browser, cadence):
    from uuid import uuid4

    setup, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    original_id, original_key = store.issue_staff("合成原护士", "nurse")
    relief_id, relief_key = store.issue_staff("合成接手护士", "nurse")
    _, terminal_key = store.issue_staff("合成医院终端", "terminal")
    doctor, original, relief = map(store.login, (doctor_key, original_key, relief_key))
    first = move(0, 8).date()

    def publish(name, nurse, days):
        return store.publish(doctor, {
            "kind": "check-appointment", "label": name, "instruction": "合成复诊说明。",
            "provenance": "合成签署", "appointment": (first + timedelta(days=days)).isoformat(),
            "contact": "科室电话见合成出院小结",
        }, uuid4().hex, nurse=nurse)["id"]

    for index in range(30):
        publish("合成背景随访" + str(index), original_id, 4)
    earlier = publish("合成同名患者", original_id, 4)
    target = publish("合成同名患者", original_id, 5)
    other = publish("合成不同护士随访", relief_id, 5)
    for case in (earlier, target):
        scheduler.sign(doctor, case, setup)
        store.release_invitation(original, case, 1, uuid4().hex)
    move(0, 17)
    old_callback = scheduler.status(original, earlier)["tasks"][0]
    scheduler.act(original, earlier, old_callback["id"], "no_answer", uuid4().hex, "", old_callback["basis"])
    old_callback = scheduler.status(original, earlier)["tasks"][0]
    scheduler.plan_callback(original, earlier, old_callback["id"], first.isoformat() + "T17:30", uuid4().hex,
                            old_callback["basis"])
    move(0, 18)
    case_ref = target[:12].upper()

    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as phone,
        browser.new_context(viewport={"width": 320, "height": 820}, has_touch=True) as operations,
    ):
        def enter(context, key):
            page = context.new_page()
            page.goto(address + "/preparation")
            page.get_by_label("访问码", exact=True).fill(key)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            return page

        nursing = enter(phone, original_key)
        nursing.get_by_role("button", name="到时回拨 · 1", exact=True).click()
        old_queue = nursing.get_by_role("region", name="患者队列")
        expect(old_queue.get_by_role("button")).to_have_count(1)
        nurse_search = nursing.get_by_role("search", name="查找随访")
        nurse_query = nurse_search.get_by_label("患者姓名或随访编号")
        nurse_query.fill("合成同名患者")
        nurse_query.press("Enter")
        found = nursing.get_by_role("heading", name="查找结果 · 2 例", exact=True)
        expect(found).to_be_focused()
        expect(old_queue.get_by_role("button", name="合成同名患者", exact=False)).to_have_count(2)
        expect(old_queue.get_by_text(case_ref, exact=False)).to_be_visible()
        expect(old_queue.get_by_text(earlier[:12].upper(), exact=False)).to_be_visible()
        nurse_query.fill("随访编号 " + case_ref[:6] + "-" + case_ref[6:])
        nurse_query.press("Enter")
        expect(nursing.get_by_role("heading", name="查找结果 · 1 例", exact=True)).to_be_focused()
        entry = old_queue.get_by_role("button", name=case_ref, exact=False)
        expect(entry).to_be_visible()
        capture(nursing, "nurse-finds-known-case-in-current-scope", full_page=False)
        entry.click()
        expect(nursing.get_by_role("region", name="请电话核对近况")).to_be_focused()
        assert nursing.url.endswith("visit=" + target)
        nursing.get_by_role("button", name="返回计划列表", exact=True).click()
        expect(entry).to_be_visible()
        nurse_search.get_by_role("button", name="清除查找", exact=True).click()
        expect(nursing.get_by_role("heading", name="到时回拨 · 1", exact=True)).to_be_visible()
        expect(nurse_query).to_have_value("")
        expect(old_queue.get_by_role("button")).to_have_count(1)
        nurse_query.fill(case_ref)
        nurse_query.press("Enter")
        expect(nursing.get_by_role("heading", name="查找结果 · 1 例", exact=True)).to_be_focused()
        nurse_query.evaluate("(node) => { node.focus(); node.setSelectionRange(1, 7); window.syntheticCaseSearch = node; }")

        terminal = enter(operations, terminal_key)
        terminal.get_by_label("按负责护士查看").select_option(label="合成接手护士")
        expect(terminal.get_by_text(other[:12].upper(), exact=False)).to_be_visible()
        terminal_search = terminal.get_by_role("search", name="查找随访")
        term_query = terminal_search.get_by_label("随访编号", exact=True)
        term_query.fill("合成同名患者")
        term_query.press("Enter")
        expect(terminal.get_by_role("heading", name="查找结果 · 0 例", exact=True)).to_be_focused()
        expect(terminal.get_by_role("region", name="随访运营")).not_to_contain_text("合成同名患者")
        term_query.fill(case_ref.lower())
        term_query.press("Enter")
        expect(terminal.get_by_role("heading", name="查找结果 · 1 例", exact=True)).to_be_focused()
        result = terminal.get_by_role("region", name="随访运营")
        expect(result.get_by_text(case_ref, exact=False)).to_be_visible()
        with terminal.expect_response("**/api/team/desk-search", timeout=9000) as polled:
            term_query.evaluate("(node) => { node.focus(); node.setSelectionRange(2, 6); }")
        assert polled.value.status == 204 and polled.value.request.method == "POST"
        expect(term_query).to_be_focused()
        assert term_query.evaluate("(node) => node.selectionStart === 2 && node.selectionEnd === 6")
        expect(result.get_by_label("接手护士", exact=True)).to_have_count(0)
        result.get_by_text("交接给另一位护士", exact=True).press("Enter")
        result.get_by_label("接手护士", exact=True).select_option(label="合成接手护士")
        capture(terminal, "terminal-finds-case-without-patient-name", full_page=False)
        with terminal.expect_response("**/api/terminal/reassign") as reassigned:
            result.get_by_role("button", name="确认交接", exact=True).click()
        assert reassigned.value.ok
        expect(result.get_by_text("合成医生 · 合成接手护士", exact=True)).to_be_visible()
        assert scheduler.status(relief, target)["tasks"][0]["kind"] == "contact"
        terminal_search.get_by_role("button", name="清除查找", exact=True).click()
        expect(terminal.get_by_label("按负责护士查看")).to_have_value(relief_id)
        expect(terminal.get_by_text(case_ref, exact=False)).to_be_visible()
        assert terminal.evaluate("document.documentElement.scrollWidth <= innerWidth")

        nursing.bring_to_front()
        empty = nursing.get_by_role("heading", name="查找结果 · 0 例", exact=True)
        expect(empty).to_be_visible(timeout=9000)
        expect(old_queue.get_by_text(case_ref, exact=False)).to_have_count(0)
        expect(nurse_query).to_be_focused()
        assert nurse_query.evaluate("(node) => node === window.syntheticCaseSearch && node.selectionStart === 1 && node.selectionEnd === 7")
        nurse_query.press("Enter")
        expect(empty).to_be_focused()
        assert case_ref not in nursing.evaluate("JSON.stringify(sessionStorage)")


def test_callback_queue_preserves_due_order_and_new_terminal_assignment(browser, cadence):
    from contextlib import ExitStack
    from datetime import datetime
    from uuid import uuid4

    from continucare_v2.pilot_cadence import SHANGHAI

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("演练医生", "doctor")
    store.issue_staff("接班医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("当班护士", "nurse")
    backup_id, backup_key = store.issue_staff("接班护士", "nurse")
    store.issue_staff("另一班护士", "nurse")
    _, terminal_key = store.issue_staff("演练运维", "terminal")
    doctor = store.login(doctor_key)
    nurse = store.login(nurse_key)
    now = datetime.now(SHANGHAI).replace(second=0, microsecond=0)
    first = move(-2, 8, tick=False).date().isoformat()
    visits = {}
    labels = ("较晚复诊", "较早复诊", "未来回拨", "待首次联系", "到时已尝试", "已结案")
    for index, label in enumerate(labels):
        visit_id = store.publish(doctor, {
            "kind": "check-appointment", "label": label, "instruction": "合成计划。",
            "provenance": "合成签署", "appointment": (now.date() + timedelta(days=6 - index)).isoformat(),
            "contact": "演练专线，工作日 9–17 点",
        }, uuid4().hex, nurse=nurse_id)["id"]
        visits[label] = visit_id
        scheduler.sign(doctor, visit_id, {**fields, "starts": first, "ends": first})
    move(-2, 17)
    to_book = {labels[0]: -45, labels[1]: -15, labels[2]: 120, labels[4]: -40, labels[5]: -30}
    for label, minutes in to_book.items():
        visit_id = visits[label]
        task = scheduler.status(nurse, visit_id)["tasks"][0]
        scheduler.act(nurse, visit_id, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        task = scheduler.status(nurse, visit_id)["tasks"][0]
        booking = (now + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M")
        scheduler.plan_callback(nurse, visit_id, task["id"], booking, uuid4().hex, task["basis"])
    move(0, now.hour, now.minute)
    for label, outcome in ((labels[4], "no_answer"), (labels[5], "contacted")):
        visit_id = visits[label]
        task = scheduler.status(nurse, visit_id)["tasks"][0]
        scheduler.act(nurse, visit_id, task["id"], outcome, uuid4().hex, "", task["basis"],
                      disposition="due" if outcome == "no_answer" else "")

    with live_url(store.path, "--pilot") as address, ExitStack() as sessions:
        def enter(credential, width, height=860):
            context = sessions.enter_context(browser.new_context(viewport={"width": width, "height": height}))
            page = context.new_page()
            page.goto(address)
            page.get_by_label("访问码", exact=True).fill(credential)
            page.get_by_role("button", name="进入工作区").click()
            return page

        queue = enter(nurse_key, 320, 568)
        filter_button = queue.get_by_role("button", name="到时回拨 · 2", exact=True)
        expect(filter_button).to_be_in_viewport()
        filter_button.press("Enter")
        show_all = queue.get_by_role("button", name="查看全部患者", exact=True)
        expect(show_all).to_be_focused()
        cards = queue.get_by_role("region", name="患者队列").locator(".pilot-visit-button")
        expect(cards).to_have_count(2)
        expect(cards.nth(0)).to_contain_text(labels[0])
        expect(cards.first).to_be_in_viewport()
        expect(cards.nth(1)).to_contain_text(labels[1])
        capture(queue, "callback-nurse-queue", full_page=False)
        cards.first.click()
        expect(queue.get_by_role("region", name="请电话核对近况")).to_be_focused()
        queue.get_by_role("button", name="返回计划列表").click()
        expect(show_all).to_be_visible()
        show_all.click()
        expect(cards).to_have_count(6)
        expect(cards.nth(0)).to_contain_text(labels[0], timeout=2500)
        expect(cards.nth(1)).to_contain_text(labels[1])
        expect(cards.nth(2)).to_contain_text(labels[3])
        attempted = cards.filter(has_text=labels[4])
        expect(attempted).to_contain_text("未接通 · 待安排回拨")
        expect(attempted).not_to_contain_text("需要电话回访")
        filter_button.click()

        terminal = enter(terminal_key, 1280)
        terminal.get_by_role("button", name="到时回拨 · 2", exact=True).click()
        rows = terminal.get_by_role("region", name="随访运营").get_by_role("listitem")
        expect(rows).to_have_count(2)
        expect(rows.first).to_contain_text(visits[labels[0]][:12].upper())
        expect(rows.first).to_contain_text("已到回拨时间")
        expect(rows.first).not_to_contain_text(labels[0])
        capture(terminal, "callback-terminal-queue", full_page=False)
        competing = enter(terminal_key, 390)
        target = visits[labels[0]]
        initial_row = competing.get_by_role("region", name="随访运营").get_by_role("listitem").filter(
            has_text=target[:12].upper(),
        )
        initial_row.get_by_text("交接给另一位护士", exact=True).click()
        selected = initial_row.get_by_label("接手护士")
        selected.select_option(label="另一班护士")
        initial_row.get_by_text("交接给另一位医生", exact=True).click()
        doctor_choice = initial_row.get_by_label("接手医生")
        doctor_choice.select_option(label="接班医生")

        def hold_poll(*, conditional=False):
            snapshot = terminal.evaluate("""async conditional => {
              const path = "/api/terminal";
              const fetchNow = window.fetch;
              const old = await (await fetchNow(path)).json();
              delete document.body.dataset.testDeskPoll;
              window.fetch = async (url, options) => {
                if (url !== path) return fetchNow(url, options);
                window.fetch = fetchNow;
                const response = conditional ? await fetchNow(url, options) : Response.json(old);
                return new Promise(resolve => {
                  window.releaseDeskPoll = () => resolve(response);
                  document.body.dataset.testDeskPoll = String(response.status);
                });
              };
              return old;
            }""", conditional)
            expect(terminal.locator("body")).to_have_attribute(
                "data-test-desk-poll", "304" if conditional else "200", timeout=12_000,
            )
            return snapshot

        def release_poll():
            terminal.evaluate("""async () => {
              window.releaseDeskPoll();
              await new Promise(requestAnimationFrame);
              await new Promise(requestAnimationFrame);
            }""")

        terminal.bring_to_front()
        hold_poll(conditional=True)
        row = rows.first
        row.get_by_text("交接给另一位护士", exact=True).click()
        row.get_by_label("接手护士").select_option(label="接班护士")
        row.get_by_role("button", name="确认交接", exact=True).click()
        expect(row).to_contain_text("演练医生 · 接班护士")
        release_poll()
        terminal.get_by_role("button", name="查看全部随访", exact=True).click()
        terminal.get_by_role("button", name="到时回拨 · 2", exact=True).click()
        expect(row).to_contain_text("演练医生 · 接班护士")

        ops = store.login(terminal_key)

        def move_owner(recipient):
            version = next(item for item in store.terminal_status(ops)["visits"] if item["id"] == target)["nurse_basis"]
            store.terminal_reassign(ops, target, "nurse", recipient, version, uuid4().hex)

        move_owner(nurse_id)
        held = next(item for item in hold_poll()["visits"] if item["id"] == target)
        assert held["nurse"] == "当班护士"
        move_owner(backup_id)
        with terminal.expect_response(lambda res: res.url.endswith("/api/terminal") and res.status == 200,
                                      timeout=12_000) as current:
            pass
        fresh = next(item for item in current.value.json()["visits"] if item["id"] == target)
        assert fresh["nurse"] == "接班护士"
        terminal.evaluate("() => new Promise(resolve => requestAnimationFrame(resolve))")
        release_poll()
        expect(row).to_contain_text("演练医生 · 接班护士")
        queue.get_by_role("button", name="立即更新").click()
        expect(cards).to_have_count(1)
        expect(cards.first).to_contain_text(labels[1])
        backup = enter(backup_key, 390)
        backup.get_by_role("button", name="到时回拨 · 1", exact=True).click()
        incoming = backup.get_by_role("region", name="患者队列").locator(".pilot-visit-button")
        expect(incoming).to_have_count(1)
        expect(incoming.first).to_contain_text(labels[0])

        competing.bring_to_front()
        submit = initial_row.get_by_role("button", name="确认交接", exact=True)
        competing.evaluate("""() => {
          const load = window.fetch;
          let rejected = false;
          window.fetch = async (url, options) => {
            if (url === "/api/terminal/reassign" && options?.method === "POST") {
              const response = await load(url, options);
              rejected = response.status === 409;
              return response;
            }
            if (url !== "/api/terminal" || !rejected) return load(url, options);
            window.fetch = load;
            throw new TypeError("synthetic read disconnect");
          };
        }""")
        with competing.expect_response("**/api/terminal/reassign") as conflict:
            submit.click()
        assert conflict.value.status == 409
        review = initial_row.get_by_role("status")
        expect(review).to_contain_text("暂时无法更新当前责任人")
        expect(review).to_be_focused()
        expect(submit).to_be_disabled()
        expect(selected.locator("option:checked")).to_have_text("另一班护士")
        initial_row.get_by_role("button", name="重新读取交接").click()
        expect(review).to_contain_text("当前负责护士是 接班护士。你选择了 另一班护士。")
        expect(review).to_be_focused()
        expect(submit).to_be_disabled()
        expect(selected.locator("option:checked")).to_have_text("另一班护士")
        capture(competing, "callback-terminal-conflicting-draft", full_page=False)
        initial_row.get_by_role("button", name="已核对，继续交接").click()
        expect(selected).to_be_focused()
        expect(selected.locator("option:checked")).to_have_text("另一班护士")
        competing.evaluate("""() => {
          const load = window.fetch;
          window.syntheticHandoffRequests = [];
          window.fetch = async (url, options) => {
            if (url !== "/api/terminal/reassign") return load(url, options);
            window.syntheticHandoffRequests.push(JSON.parse(options.body).request_id);
            const response = await load(url, options);
            if (window.syntheticHandoffRequests.length === 1 && response.ok) {
              throw new TypeError("synthetic write response lost");
            }
            return response;
          };
        }""")
        with competing.expect_response("**/api/terminal/reassign") as committed:
            submit.click()
        assert committed.value.status == 200
        expect(initial_row.get_by_text("交接结果待确认。原接手人选择为 另一班护士。", exact=True)).to_be_focused()
        expect(selected.locator("option:checked")).to_have_text("另一班护士")
        initial_row.get_by_role("button", name="重试原交接", exact=True).click()
        expect(initial_row).to_contain_text("演练医生 · 另一班护士")
        first_try, retry = competing.evaluate("() => window.syntheticHandoffRequests")
        assert first_try == retry
        backup.get_by_role("button", name="立即更新").click()
        expect(incoming).to_have_count(0)

        initial_row.get_by_text("交接给另一位护士", exact=True).click()
        selected.select_option(label="接班护士")
        store.terminal_revoke(ops, backup_id)
        with competing.expect_response("**/api/terminal/reassign") as rejected:
            submit.click()
        assert rejected.value.status == 400
        expect(review).to_contain_text("该接手人已不可用，请重新选择。")
        initial_row.get_by_role("button", name="重新选择接手人").click()
        expect(selected).to_be_focused()
        expect(selected).to_have_value("")
        expect(selected.get_by_role("option", name="接班护士", exact=True)).to_have_count(0)
        expect(doctor_choice.locator("option:checked")).to_have_text("接班医生")
        competing.evaluate("""() => {
          const load = window.fetch;
          window.syntheticDoctorHandoffWrites = 0;
          let interrupt = false;
          window.fetch = async (url, options) => {
            if (url === "/api/terminal/reassign-doctor") {
              window.syntheticDoctorHandoffWrites++;
              const response = await load(url, options);
              interrupt = response.ok;
              return response;
            }
            if (url === "/api/terminal" && interrupt) {
              interrupt = false;
              return new Response("{", { status: 200 });
            }
            return load(url, options);
          };
        }""")
        assign_doctor = initial_row.get_by_role("button", name="确认交接医生", exact=True)
        with competing.expect_response("**/api/terminal/reassign-doctor") as assigned:
            assign_doctor.click()
        assert assigned.value.status == 200
        known = initial_row.get_by_text("交接已保存，列表暂时无法更新。", exact=True)
        expect(known).to_be_focused()
        expect(assign_doctor).to_be_disabled()
        initial_row.get_by_role("button", name="读取最新责任人", exact=True).click()
        expect(initial_row).to_contain_text("接班医生 · 另一班护士")
        assert competing.evaluate("window.syntheticDoctorHandoffWrites") == 1

        expect(selected).to_be_visible()
        selected.select_option(label="当班护士")
        store.terminal_revoke(ops, nurse_id)
        competing.get_by_role("button", name="立即更新", exact=True).click()
        expect(review).to_contain_text("你选择了 当班护士。该接手人已不可用")
        expect(submit).to_be_disabled()


def test_terminal_surfaces_work_outside_callback_filter_without_interrupting_handoff(browser, cadence):
    from contextlib import ExitStack
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("演练医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("当班护士", "nurse")
    backup_id, _ = store.issue_staff("接班护士", "nurse")
    _, terminal_key = store.issue_staff("演练终端", "terminal")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    now = move(0, 8, tick=False)

    def publish(label):
        return store.publish(doctor, {
            "kind": "check-appointment", "label": label, "instruction": "合成出院安排。",
            "provenance": "合成签署", "appointment": (now.date() + timedelta(days=6)).isoformat(),
            "contact": "演练专线，工作日 9–17 点",
        }, uuid4().hex, nurse=nurse_id)["id"]

    first, second = publish("已有回拨"), publish("患者新近况")
    invite = store.release_invitation(nurse, second, 1, uuid4().hex)
    patient = store.login(invite, role="patient")

    def report(note):
        return store.record_checkin(patient, second, 1, "same", note, uuid4().hex)

    original = report("合成旧近况。")
    scheduler.sign(doctor, first, {**fields, "ends": fields["starts"]})
    move(0, 17)
    task = scheduler.status(nurse, first)["tasks"][0]
    scheduler.act(nurse, first, task["id"], "no_answer", uuid4().hex, "", task["basis"])
    task = scheduler.status(nurse, first)["tasks"][0]
    callback = now.strftime("%Y-%m-%dT18:00")
    scheduler.plan_callback(nurse, first, task["id"], callback, uuid4().hex, task["basis"])
    move(0, 18)

    with voice_browser_server(store.path, None) as address, ExitStack() as sessions:
        context = sessions.enter_context(browser.new_context(viewport={"width": 390, "height": 780}))
        page = context.new_page()
        page.add_init_script("""(() => {
          window.syntheticDeskReads = [];
          const load = window.fetch;
          window.fetch = async (url, options) => {
            const response = await load(url, options);
            if (url === "/api/terminal") {
              window.syntheticDeskReads.push({
                status: response.status,
                etag: response.headers.get("ETag"),
                sent: new Headers(options?.headers).get("If-None-Match"),
              });
            }
            return response;
          };
        })()""")
        page.goto(address)
        page.get_by_label("访问码", exact=True).fill(terminal_key)
        page.get_by_role("button", name="进入工作区").click()
        page.get_by_role("button", name="到时回拨 · 1", exact=True).click()
        rows = page.get_by_role("region", name="随访运营").get_by_role("listitem")
        edited = rows.filter(has_text=first[:12].upper())
        incoming = rows.filter(has_text=second[:12].upper())
        edited.get_by_text("交接给另一位护士", exact=True).click()
        selected = edited.get_by_label("接手护士")
        selected.select_option(backup_id)
        selected.focus()
        selected.evaluate("(node) => { window.syntheticHandoffControl = node; }")
        expect(incoming).to_have_count(0)

        def desk_response(response, code):
            return response.url.endswith("/api/terminal") and response.status == code

        def unchanged_read(tag=None, offset=0):
            return page.wait_for_function("""({ tag, offset }) => window.syntheticDeskReads.slice(offset).find(read =>
              read.status === 304 && (!tag || read.etag === tag))""", arg={"tag": tag, "offset": offset},
                                          timeout=11_000).json_value()

        page.bring_to_front()
        unchanged = unchanged_read()
        validator = unchanged["etag"]
        assert unchanged["sent"] == validator
        notice = page.get_by_text("筛选外有新待办。", exact=True)
        view_updates = page.get_by_role("button", name="查看筛选外待办", exact=True)
        temporary = report("合成随后被其他护士核对的近况。")
        expect(notice).to_be_visible(timeout=11_000)
        expect(selected).to_be_focused()
        view_updates.focus()
        observed = page.evaluate("window.syntheticDeskReads.length")
        store.review_checkin(nurse, second, temporary)
        assert unchanged_read(validator, observed)["sent"] == validator
        expect(notice).to_have_count(0)
        expect(page.get_by_role("button", name="查看全部随访", exact=True)).to_be_focused()
        selected.focus()

        with page.expect_response(lambda res: desk_response(res, 200), timeout=11_000) as detected:
            store.review_checkin(nurse, second, original)
            replacement = report("合成同数替换后的新近况。")
        assert detected.value.headers["etag"] != validator
        assert detected.value.request.headers["if-none-match"] == validator
        assert next(row for row in detected.value.json()["visits"] if row["id"] == second)["unread_checkins"] == 1
        expect(notice).to_be_visible(timeout=11_000)
        with page.expect_response(lambda res: desk_response(res, 200), timeout=11_000) as deferred:
            pass
        assert deferred.value.request.headers["if-none-match"] == validator
        expect(incoming).to_have_count(0)
        expect(selected).to_be_focused()
        expect(selected).to_have_value(backup_id)
        assert selected.evaluate("(node) => node === window.syntheticHandoffControl")
        expect(notice).to_be_in_viewport()
        capture(page, "terminal-live-work-during-handoff", full_page=False)

        task = scheduler.status(nurse, first)["tasks"][0]
        scheduler.act(nurse, first, task["id"], "no_answer", uuid4().hex, "", task["basis"], disposition="due")
        page.evaluate("""() => {
          const load = window.fetch;
          window.fetch = (url, options) => {
            if (url !== "/api/terminal" || !document.querySelector("#desk-outside-action").disabled) {
              return load(url, options);
            }
            window.fetch = load;
            return Promise.reject(new TypeError("synthetic read disconnect"));
          };
        }""")
        view_updates.click()
        expect(page.get_by_role("alert")).to_have_text("连接暂时中断，请重试。")
        expect(notice).to_be_visible()
        expect(incoming).to_have_count(0)
        expect(selected).to_have_value(backup_id)
        with page.expect_response(lambda res: desk_response(res, 200) and "if-none-match" not in res.request.headers) as opened:
            view_updates.click()
        assert "if-none-match" not in opened.value.request.headers
        expect(incoming).to_contain_text("1 条近况未核对")
        expect(edited).to_contain_text("未接通 · 待安排回拨")
        expect(selected).to_have_value(backup_id)
        expect(notice).to_have_count(0)
        stable = unchanged_read(opened.value.headers["etag"])
        assert stable["sent"] == opened.value.headers["etag"]
        assert next(row for row in store.terminal_status(store.login(terminal_key))["visits"]
                    if row["id"] == first)["nurse_id"] == nurse_id

        task = scheduler.status(nurse, first)["tasks"][0]
        scheduler.plan_callback(nurse, first, task["id"], now.strftime("%Y-%m-%dT18:07"), uuid4().hex, task["basis"])
        move(0, 18, 7)
        second_old = report("合成另一个旧的待核对近况。")
        nurse_context = sessions.enter_context(browser.new_context(viewport={"width": 390, "height": 780}))
        nurse_page = nurse_context.new_page()
        nurse_page.goto(address)
        nurse_page.get_by_label("访问码", exact=True).fill(nurse_key)
        nurse_page.get_by_role("button", name="进入工作区").click()
        expect(nurse_page.get_by_role("button", name="患者新近况", exact=False)).to_contain_text("2 条待核对")
        nurse_page.get_by_role("button", name="到时回拨 · 1", exact=True).click()
        nurse_page.bring_to_front()
        store.review_checkin(nurse, second, replacement)
        store.review_checkin(nurse, second, second_old)
        during_list = report("合成筛选期间的新近况。")
        nurse_notice = nurse_page.get_by_text("筛选外有新待办。", exact=True)
        expect(nurse_notice).to_be_visible(timeout=11_000)
        callback_card = nurse_page.get_by_role("button", name="已有回拨", exact=False)
        back = nurse_page.get_by_role("button", name="返回计划列表", exact=True)
        callback_card.click()
        back.click()
        expect(nurse_notice).to_be_visible()
        callback_card.click()
        store.review_checkin(nurse, second, during_list)
        latest = report("合成需要护士核对的最新近况。")
        back.click()
        expect(nurse_notice).to_be_visible()
        nurse_page.get_by_role("button", name="查看筛选外待办", exact=True).click()
        card = nurse_page.get_by_role("button", name="患者新近况", exact=False)
        expect(card).to_contain_text("1 条待核对")
        card.click()
        new_report = nurse_page.locator("#checkin-" + latest)
        expect(new_report).to_be_focused()
        expect(nurse_page.locator("li[id^='checkin-']").first).to_have_attribute("id", "checkin-" + latest)
        expect(new_report).to_contain_text("合成需要护士核对的最新近况。")
        capture(nurse_page, "nurse-opens-replacement-checkin", full_page=False)


def test_terminal_shift_handoff_covers_quiet_followups_and_keeps_ineligible_cases(browser, cadence):
    from contextlib import ExitStack
    from urllib.parse import parse_qs, urlsplit
    from uuid import uuid4

    from test_handoff_review import stub_api

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader
    from continucare_v2.handoff_bench import appointment, bundle

    fields, move, scheduler = cadence
    store = scheduler.store
    doctor_id, doctor_key = store.issue_staff("合成负责医生", "doctor")
    early_id, early_key = store.issue_staff("早班护士", "nurse")
    late_id, late_key = store.issue_staff("晚班护士", "nurse")
    third_id, third_key = store.issue_staff("晚班护士", "nurse")
    late_label = "晚班护士 · " + late_id[:12].upper()
    third_label = "晚班护士 · " + third_id[:12].upper()
    _, terminal_key = store.issue_staff("合成院内终端", "terminal")
    doctor, early, late, third, terminal = (
        store.login(key) for key in (doctor_key, early_key, late_key, third_key, terminal_key)
    )
    now = move(0, 8, tick=False)
    day = (now.date() + timedelta(days=6)).isoformat()
    subjects = {code: "SHIFT-" + code for code in "ABCD"}

    def his(_method, path, *_):
        patient = parse_qs(urlsplit(path).query).get("patient", [""])[0].removeprefix("Patient/")
        if patient not in subjects.values():
            return 404, {}
        return 200, bundle(appointment("AP-" + patient, patient=patient, start=day + "T09:40:00+08:00"))

    with stub_api(his) as upstream, ExitStack() as sessions:
        hospital = HospitalReader(upstream)
        namespace = hospital_namespace(upstream)
        visits, invites = {}, {}
        for code, subject in subjects.items():
            for owner in (doctor_id, early_id):
                store.set_hospital_scope(owner, namespace, subject, "合成病例 " + code)
            if code in "ABD":
                store.set_hospital_scope(late_id, namespace, subject, "合成病例 " + code)
            if code in "AD":
                store.set_hospital_scope(third_id, namespace, subject, "合成病例 " + code)
            visits[code] = store.publish(doctor, {
                "kind": "check-appointment", "instruction": "请带上出院小结。",
                "provenance": "合成签署", "appointment": day, "contact": "010-55550123",
            }, uuid4().hex, read_visit(hospital, subject), nurse=early_id)["id"]
            invites[code] = store.release_invitation(early, visits[code], 1, uuid4().hex)
        scheduler.sign(doctor, visits["A"], {**fields, "ends": fields["starts"]})
        move(0, 17)
        task = scheduler.status(early, visits["A"])["tasks"][0]
        scheduler.act(early, visits["A"], task["id"], "no_answer", uuid4().hex, "", task["basis"])
        task = scheduler.status(early, visits["A"])["tasks"][0]
        scheduler.plan_callback(early, visits["A"], task["id"], now.strftime("%Y-%m-%dT18:00"), uuid4().hex, task["basis"])
        move(0, 18)
        booked = scheduler.status(early, visits["A"])["tasks"][0]

        address = sessions.enter_context(voice_browser_server(store.path, None, hospital=hospital))

        def page_for(width, credential=None):
            context = sessions.enter_context(browser.new_context(viewport={"width": width, "height": 800}))
            page = context.new_page()
            if credential:
                page.goto(address)
                page.get_by_label("访问码", exact=True).fill(credential)
                page.get_by_role("button", name="进入工作区").click()
            return page

        page = page_for(390, terminal_key)
        page.get_by_role("button", name="到时回拨 · 1", exact=True).click()
        picker = page.get_by_label("按负责护士查看")
        expect(picker).to_be_visible(timeout=3_000)
        picker.select_option(early_id)
        expect(picker).to_be_focused()
        queue = page.get_by_role("region", name="随访运营")
        expect(queue.get_by_role("heading", name="早班护士的交班清单")).to_be_visible()

        def row(code):
            return queue.get_by_role("listitem").filter(has_text=visits[code][:12].upper())

        expect(row("A")).to_contain_text("已到回拨时间")
        expect(row("B")).to_contain_text("暂无护士待办")
        expect(row("C")).to_contain_text("暂无可接手的护士。请核对院内授权。")
        expect(row("C").get_by_label("接手护士")).to_have_count(0)
        capture(page, "hospital-terminal-shift-list", full_page=False)

        def choose(code):
            row(code).get_by_text("交接给另一位护士", exact=True).click()
            row(code).get_by_label("接手护士").select_option(late_id)

        def transfer_from_other_terminal(code, recipient):
            current = next(row for row in store.terminal_status(terminal)["visits"] if row["id"] == visits[code])
            store.terminal_reassign(terminal, visits[code], "nurse", recipient, current["nurse_basis"], uuid4().hex)

        def confirmation(code, label):
            return queue.get_by_text(f"随访 {visits[code][:12].upper()} 交接已保存。当前由{label}负责。", exact=True)

        page.evaluate("""() => {
          const fetchNow = window.fetch;
          let saved = false;
          window.shiftSyntheticSaves = 0;
          window.fetch = async (url, options) => {
            if (url === "/api/terminal/reassign") {
              window.shiftSyntheticSaves++;
              const response = await fetchNow(url, options);
              saved = response.ok;
              return response;
            }
            if (url === "/api/terminal" && saved) {
              window.fetch = fetchNow;
              throw new TypeError("synthetic read disconnect");
            }
            return fetchNow(url, options);
          };
        }""")
        choose("A")
        a_recipient = row("A").get_by_label("接手护士")
        expect(a_recipient.get_by_role("option", name=late_label, exact=True)).to_have_count(1)
        expect(a_recipient.get_by_role("option", name=third_label, exact=True)).to_have_count(1)
        row("A").get_by_role("button", name="确认交接", exact=True).click()
        expect(row("A").get_by_text("交接已保存，列表暂时无法更新。", exact=True)).to_be_focused()
        expect(row("A").get_by_role("button", name="确认交接", exact=True)).to_be_disabled()
        page.get_by_role("button", name="立即更新", exact=True).click()
        assert page.evaluate("window.shiftSyntheticSaves") == 1
        expect(row("A")).to_have_count(0)
        expect(confirmation("A", late_label)).to_be_focused()
        expect(picker).to_have_value(early_id)

        transfer_from_other_terminal("A", third_id)
        expect(confirmation("A", third_label)).to_be_focused(timeout=11_000)
        transfer_from_other_terminal("A", late_id)

        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.shiftSyntheticRequests = [];
          window.shiftSyntheticCommit = null;
          window.fetch = async (url, options) => {
            if (url !== "/api/terminal/reassign") return fetchNow(url, options);
            window.shiftSyntheticRequests.push(JSON.parse(options.body));
            const response = await fetchNow(url, options);
            if (window.shiftSyntheticRequests.length === 1) {
              window.shiftSyntheticCommit = { status: response.status, body: await response.clone().json() };
              if (response.ok) return Response.json({}, { status: 502 });
            }
            return response;
          };
        }""")
        choose("B")
        row("B").get_by_role("button", name="确认交接", exact=True).click()
        expect(row("B").get_by_text("交接结果待确认。", exact=False)).to_be_focused()
        assert page.evaluate("window.shiftSyntheticCommit") == {"status": 200, "body": {"saved": True}}
        committed = page.evaluate("window.shiftSyntheticRequests[0]")
        with store.tx() as db:
            saved = db.execute(
                "SELECT visit_id,new_owner,basis FROM followup_staff_transfers WHERE request_id=?",
                (committed["request_id"].replace("-", ""),),
            ).fetchone()
            assert saved and tuple(saved) == (visits["B"], late_id, committed["basis"])
        page.get_by_role("button", name="立即更新", exact=True).click()
        expect(row("B")).to_contain_text("清单当前显示由 " + late_label + " 负责。")
        expect(row("B").get_by_role("button", name="确认交接", exact=True)).to_have_count(0)
        row("B").get_by_role("button", name="重试原交接", exact=True).click()
        expect(confirmation("B", late_label)).to_be_focused()
        expect(row("B")).to_have_count(0)
        first, replay = page.evaluate("window.shiftSyntheticRequests")
        assert first == replay

        choose("D")
        transfer_from_other_terminal("D", third_id)
        page.get_by_role("button", name="立即更新", exact=True).click()
        expect(row("D")).to_contain_text("当前负责护士是 " + third_label)
        expect(row("D").get_by_role("button", name="确认交接", exact=True)).to_have_count(0)
        row("D").get_by_role("button", name="完成核对", exact=True).click()
        expect(row("D")).to_have_count(0)
        expect(queue.get_by_role("heading", name="早班护士的交班清单")).to_be_focused()
        expect(row("C")).to_be_visible()
        expect(picker).to_have_value(early_id)

        patient = page_for(390)
        patient.goto(address + "/preparation#invite=" + invites["B"])
        expect(patient.get_by_role("heading", name="合成病例 B")).to_be_visible()
        patient.get_by_label("和上次比怎么样？").select_option("worse")
        patient.get_by_label("想告诉护士的变化").fill("合成晚班近况。")
        with patient.expect_response("**/checkins") as saved:
            patient.get_by_role("button", name="提交近况", exact=True).click()
        assert saved.value.status == 201

        late_desk = page_for(1280, late_key)
        expect(late_desk.get_by_role("button", name="到时回拨 · 1", exact=True)).to_be_visible()
        b_card = late_desk.get_by_role("button", name="合成病例 B", exact=False)
        expect(b_card).to_contain_text("1 条待核对")
        b_card.click()
        expect(late_desk.get_by_text("合成晚班近况。", exact=True)).to_be_visible()
        early_desk = page_for(1280, early_key)
        expect(early_desk.get_by_role("button", name="合成病例 C", exact=False)).to_be_visible()
        expect(early_desk.get_by_role("button", name="合成病例 B", exact=False)).to_have_count(0)
        assert {row["id"] for row in store.overview(early)["visits"]} == {visits["C"]}
        assert {row["id"] for row in store.overview(third)["visits"]} == {visits["D"]}
        after = scheduler.status(late, visits["A"])["tasks"][0]
        assert all(after[key] == booked[key] for key in ("id", "next_callback", "bookings", "attempts"))
        store.terminal_revoke(terminal, early_id)
        page.get_by_role("button", name="立即更新", exact=True).click()
        expect(picker.locator("option:checked")).to_have_text("早班护士（已停用）")
        expect(row("C")).to_contain_text("护士需交接")


def test_terminal_stale_tab_cannot_create_staff_under_new_session(tmp_path, browser):
    store = PilotStore(tmp_path / "terminal-account.sqlite")
    first_id, first_key = store.issue_staff("交班前终端", "terminal")
    _, second_key = store.issue_staff("接班终端", "terminal")
    with live_url(store.path, "--pilot") as address, browser.new_context() as context:
        page = context.new_page()
        page.goto(address)
        page.get_by_label("访问码", exact=True).fill(first_key)
        page.get_by_role("button", name="进入工作区").click()
        page.get_by_label("医护姓名").fill("合成待创建护士")
        page.get_by_label("岗位").select_option("nurse")

        # A shared browser can replace its cookie before this tab hears about it.
        assert page.evaluate("""async credential => (await fetch("/api/login", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ code: credential }),
        })).ok""", second_key)
        with page.expect_response("**/api/terminal/staff") as recorded:
            page.get_by_role("button", name="创建账号", exact=True).click()
        assert recorded.value.status == 401
        assert recorded.value.json()["code"] == "session_changed"
        assert recorded.value.request.headers["x-continu-actor"] == first_id
        expect(page.get_by_role("banner")).to_contain_text("接班终端")
        expect(page.get_by_label("医护姓名")).to_have_value("")
        expect(page.get_by_label("新医护账号访问码")).to_have_count(0)
        assert store.terminal_status(store.login(second_key))["staff"] == []


def test_reply_linked_question_keeps_the_original_context_after_lost_receipts(browser, cadence):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, origin_key = store.issue_staff("合成原签发医生", "doctor")
    other_id, other_key = store.issue_staff("合成第二位医生", "doctor")
    successor_id, successor_key = store.issue_staff("合成接班医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成值班护士", "nurse")
    _, terminal_key = store.issue_staff("合成院内终端", "terminal")
    first_doctor, second_doctor, successor = map(store.login, (origin_key, other_key, successor_key))
    nurse, terminal = store.login(nurse_key), store.login(terminal_key)
    plan = {
        "kind": "check-appointment", "label": "合成追问患者", "instruction": "合成出院安排。",
        "provenance": "合成签署", "appointment": (local_day() + timedelta(days=3)).isoformat(), "contact": "010-55550123",
    }
    visit = store.publish(first_doctor, plan, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient_token = store.login(invite, role="patient")

    def assign_doctor(doctor_id):
        basis = store.terminal_status(terminal)["visits"][0]["doctor_basis"]
        store.terminal_reassign(terminal, visit, "doctor", doctor_id, basis, uuid4().hex)

    def signed_reply(doctor, first_day, note, prior="0"):
        day = move(first_day, 8).date()
        scheduler.sign(doctor, visit, {**fields, "schedule": prior, "starts": day.isoformat(),
                                       "ends": (day + timedelta(days=1)).isoformat()})
        for offset in (0, 1):
            move(first_day + offset, 10)
            store.record_checkin(patient_token, visit, 1, "worse", f"第 {first_day + offset + 5} 条合成依据。",
                                 uuid4().hex)
        state = scheduler.status(doctor, visit)
        task = next(item for item in state["tasks"] if item["kind"] == "trend" and not item["closed_at"])
        action = uuid4().hex
        scheduler.act(doctor, visit, task["id"], "reviewed", action, note, task["basis"])
        return action, str(state["schedule"]["id"])

    note_a = "请核对原随访科室的合成安排。"
    note_b = "这是另一位医生署名的合成回复。"
    reply_a, first_schedule = signed_reply(first_doctor, -4, note_a)
    assign_doctor(other_id)
    reply_b, _ = signed_reply(second_doctor, -2, note_b, first_schedule)
    move(0, 10)
    question_text = "原医生这条回复提到的安排，能帮我确认吗？"
    answer_text = "合成接班医生已经核对这条回复和你的追问。"

    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 320, "height": 640}, locale="zh-CN") as mobile,
        browser.new_context(viewport={"width": 1280, "height": 900}) as desktop,
        browser.new_context(viewport={"width": 1280, "height": 900}) as doctor_web,
    ):
        errors = []

        def track(page):
            page.on("pageerror", lambda problem: errors.append(str(problem)))
            return page

        def open_staff(context, key):
            page = track(context.new_page())
            page.goto(address + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(key)
            page.get_by_role("button", name="进入工作区").click()
            return page

        patient = track(mobile.new_page())
        patient.goto(address + "/preparation#invite=" + invite)
        inbox = patient.get_by_role("region", name="医生的随访回复")
        first = inbox.locator("#cadence-reply-" + reply_a)
        latest = inbox.locator("#cadence-reply-" + reply_b)
        expect(inbox.locator("#cadence-reply-summary")).to_contain_text("1 条待确认")
        expect(first.get_by_text(note_a, exact=True)).to_be_hidden()
        inbox.get_by_text("其他医生回复", exact=True).click()
        first_ask = first.get_by_role("button", name="我有疑问")
        first_ask.press("Enter")
        message = patient.get_by_label("想请护士确认什么？")
        expect(message).to_be_focused()
        message.fill(question_text)
        patient.get_by_role("button", name="收起草稿", exact=True).press("Enter")
        expect(first_ask).to_be_focused()
        latest.get_by_role("button", name="我有疑问").press("Enter")
        expect(patient.locator("#question-switch")).to_be_focused()
        patient.evaluate("""visit => {
          const realFetch = window.fetch;
          window.fetch = (url, options) => {
            if (url !== "/api/visits/" + visit || options?.method) return realFetch(url, options);
            window.fetch = realFetch;
            return new Promise(resolve => {
              document.documentElement.dataset.syntheticQuestionReadHeld = "true";
              window.releaseSyntheticQuestionRead = () => resolve(realFetch(url, options));
            });
          };
        }""", visit)
        refresh = patient.get_by_role("button", name="更新计划", exact=True)
        refresh.click()
        expect(patient.locator("html")).to_have_attribute("data-synthetic-question-read-held", "true")
        patient.get_by_role("button", name="切换并清空原草稿").press("Enter")
        patient.evaluate("window.releaseSyntheticQuestionRead()")
        expect(refresh).to_be_enabled()
        expect(message).to_have_value(question_text)
        patient.get_by_role("button", name="继续原草稿").press("Enter")
        expect(message).to_be_focused()
        expect(message).to_have_value(question_text)
        composer = patient.locator("#message").locator("xpath=ancestor::form")
        expect(composer.locator(".question-source")).to_contain_text("合成原签发医生")
        expect(composer.get_by_text(note_a, exact=True)).to_be_visible()
        capture(patient, "patient-question-shows-linked-reply", full_page=False)
        latest.get_by_role("button", name="我有疑问").press("Enter")
        patient.get_by_role("button", name="切换并清空原草稿").press("Enter")
        expect(message).to_have_value("")
        expect(composer.get_by_text(note_b, exact=True)).to_be_visible()
        if not first_ask.is_visible():
            inbox.get_by_text("其他医生回复", exact=True).click()
        first_ask.press("Enter")
        message.fill(question_text)

        patient.evaluate("""() => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            const response = await realFetch(url, options);
            if (url.endsWith("/action") && options?.method === "POST" && response.ok) {
              window.fetch = realFetch;
              return new Response("{", { status: response.status });
            }
            return response;
          };
        }""")
        with patient.expect_response("**/action") as original:
            patient.get_by_role("button", name="确认发送", exact=True).press("Enter")
        assert original.value.ok
        original_request = original.value.request.post_data_json
        assert original_request["reply_id"] == reply_a
        pending = patient.get_by_role("region", name="留言发送结果")
        expect(pending).to_be_focused()
        expect(pending).to_contain_text("留言发送结果待确认")
        expect(message).to_have_value(question_text)

        nurse_page = open_staff(desktop, nurse_key)
        nurse_history = nurse_page.get_by_role("region", name="协助记录")
        expect(nurse_history).to_contain_text(question_text)
        expect(nurse_history).to_contain_text(note_a)
        expect(nurse_history).not_to_contain_text(note_b)
        nurse_history.get_by_role("button", name="查看复核依据").click()
        nurse_evidence = nurse_history.get_by_role("region", name="本次复核依据")
        expect(nurse_evidence).to_be_focused()
        expect(nurse_evidence.get_by_text("第 1 条合成依据。", exact=True)).to_be_visible()
        nurse_page.get_by_role("button", name="转交负责医生").click()
        expect(nurse_history.get_by_text("合成值班护士 于", exact=False)).to_contain_text("转交")
        destination = nurse_page.locator("#staff-question-destination")
        expect(destination).to_be_focused()
        assign_doctor(successor_id)
        expect(destination).to_contain_text("当前由 合成接班医生 接续处理。", timeout=8500)
        store.replace(successor, visit, 1, False, {**plan, "instruction": "合成计划换版。"})
        nurse_page.get_by_role("button", name="更新计划", exact=True).click()
        expect(nurse_evidence).to_be_focused()
        expect(nurse_evidence.get_by_text("第 1 条合成依据。", exact=True)).to_be_visible()

        patient.bring_to_front()
        patient.get_by_role("button", name="更新计划", exact=True).click()
        expect(patient.get_by_text("合成计划换版。", exact=True)).to_be_visible()
        expect(pending).to_contain_text("留言发送结果待确认")
        patient.evaluate("""visit => {
          const realFetch = window.fetch;
          let wrote = false;
          window.fetch = async (url, options) => {
            if (wrote && url === "/api/visits/" + visit && !options?.method) {
              window.fetch = realFetch;
              throw new TypeError("synthetic disconnect while rereading the sent question");
            }
            const response = await realFetch(url, options);
            if (url.endsWith("/action") && options?.method === "POST" && response.ok) wrote = true;
            return response;
          };
        }""", visit)
        with patient.expect_response("**/action") as retried:
            pending.get_by_role("button", name="重试原留言").press("Enter")
        assert retried.value.request.post_data_json == original_request
        assert retried.value.ok
        expect(pending).to_be_focused()
        expect(pending).to_contain_text("留言已保存")
        expect(pending.get_by_role("button", name="重试原留言")).to_have_count(0)
        extra_writes = []
        patient.on("request", lambda outgoing: extra_writes.append(outgoing.url) if outgoing.url.endswith("/action") else None)
        pending.get_by_role("button", name="重新读取留言").press("Enter")
        expect(patient.locator("#patient-waiting-message")).to_be_focused()
        expect(patient.get_by_text("护士已转给负责医生。", exact=True)).to_be_visible()
        assert not extra_writes
        assert all(reply["seen_at"] is None for reply in scheduler.status(patient_token, visit)["replies"])

        clinician = open_staff(doctor_web, successor_key)
        clinical_history = clinician.get_by_role("region", name="协助记录")
        expect(clinical_history).to_contain_text(note_a)
        expect(clinical_history).to_contain_text(question_text)
        expect(clinical_history.get_by_text("合成值班护士 于", exact=False)).to_contain_text("转交")
        for viewport in (1280, 390):
            clinician.set_viewport_size({"width": viewport, "height": 880})
            assert clinician.evaluate("document.documentElement.scrollWidth <= innerWidth")
        with clinician.expect_request("**/cadence/reply-evidence") as opened:
            clinical_history.get_by_role("button", name="查看复核依据").click()
        assert opened.value.post_data_json == {"reply": reply_a}
        expect(clinical_history.get_by_role("region", name="本次复核依据")).to_be_focused()
        capture(clinician, "doctor-sees-original-question-evidence", full_page=False)
        patient.bring_to_front()
        phone_draft = patient.get_by_label("想告诉护士的变化")
        phone_draft.fill("合成近况草稿，收到回复后要保留。")
        phone_draft.evaluate("node => node.setSelectionRange(3, 3)")
        clinician.bring_to_front()
        clinician.get_by_label("发给患者的回复").fill(answer_text)
        clinician.get_by_role("button", name="发送给患者").click()
        expect(clinical_history.get_by_text(answer_text, exact=True)).to_be_visible()
        patient.bring_to_front()
        expect(patient.get_by_role("region", name="协助记录")).to_contain_text(answer_text, timeout=8500)
        expect(patient.get_by_role("button", name="查看留言回复")).to_be_in_viewport()
        expect(phone_draft).to_be_focused()
        expect(phone_draft).to_have_value("合成近况草稿，收到回复后要保留。")
        assert phone_draft.evaluate("node => node.selectionStart") == 3
        expect(latest.get_by_role("button", name="我已看到")).to_be_visible()
        assert all(reply["seen_at"] is None for reply in scheduler.status(patient_token, visit)["replies"])
        with store.tx() as db:
            assert [row[0] for row in db.execute(
                "SELECT reply_id FROM followup_question_replies WHERE visit_id=? ORDER BY revision", (visit,),
            )] == [reply_a, reply_a]
        assert not errors


def test_doctor_draft_stays_editable_and_late_suggestion_cannot_replace_written_reply(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "doctor-question-draft.sqlite")
    _, doctor_key = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成拟稿随访",
        "instruction": "报到时间：09:40\n到诊地点：西区门诊三楼",
        "provenance": "合成签署的复诊安排", "appointment": (local_day() + timedelta(days=3)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    access = store.release_invitation(nurse, visit, 1, uuid4().hex)
    final = "您好，本次请 09:40 到西区门诊三楼报到。"
    handwritten = "这是医生自己写下的第二条合成草稿。"
    other_answer = "另一端已核对这条合成问单。"

    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 320, "height": 640}) as phones,
        browser.new_context(viewport={"width": 414, "height": 840}) as medical,
    ):
        errors = []

        def open_page(context, suffix):
            page = context.new_page()
            page.on("pageerror", lambda problem: errors.append(str(problem)))
            page.goto(address + suffix)
            return page

        def ask(page, question):
            page.get_by_role("button", name="给随访护士留言").click()
            page.get_by_label("想请护士确认什么？").fill(question)
            with page.expect_response("**/action") as requested:
                page.get_by_role("button", name="确认发送", exact=True).click()
            assert requested.value.ok

        patient = open_page(phones, "/preparation#invite=" + access)
        ask(patient, "复诊几点到？在哪里报到？")
        store.escalate(nurse, visit, 1, 1)
        clinical_path = "/preparation?visit=" + visit
        clinician = open_page(medical, clinical_path)
        clinician.get_by_label("访问码", exact=True).fill(doctor_key)
        clinician.get_by_role("button", name="进入工作区").click()
        editor = clinician.get_by_label("发给患者的回复")
        editor.fill("您好。")
        preview = clinician.get_by_role("region", name="回复建议")
        request_draft = clinician.locator("#staff-suggestion-request")
        request_draft.focus()
        with clinician.expect_response("**/question-draft") as generated:
            request_draft.press("Enter")
        result = generated.value.json()
        assert generated.value.request.post_data_json == {
            "revision": "1", "version": "1", "assignment": store.detail(doctor, visit)["reply_draft_scope"],
        }
        expect(preview).to_contain_text("报到时间是09:40")
        expect(preview).to_contain_text("报到地点是西区门诊三楼")
        expect(preview).to_contain_text("合成签署的复诊安排")
        expect(editor).to_have_value("您好。")
        capture(clinician, "doctor-previews-checked-appointment-reply", full_page=False)
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM actions WHERE visit_id=? AND action='answer'", (visit,)).fetchone()[0] == 0
        use = preview.get_by_role("button", name="加入回复草稿")
        expect(use).to_be_focused()
        clinician.keyboard.press("Enter")
        expect(editor).to_be_focused()
        expect(editor).to_have_value("您好。\n\n" + result["text"])
        clinician.once("dialog", lambda dialog: dialog.accept())
        clinician.get_by_role("button", name="还原手写草稿").click()
        expect(editor).to_have_value("您好。")
        clinician.get_by_role("button", name="起草回复").click()
        use.click()
        editor.fill(final)
        with clinician.expect_response("**/action") as sent:
            clinician.get_by_role("button", name="发送给患者").click()
        assert sent.value.ok and sent.value.request.post_data_json["draft_basis"] == result["basis"]

        patient.bring_to_front()
        history = patient.get_by_role("region", name="协助记录")
        expect(history.get_by_text(final, exact=True)).to_have_count(1, timeout=8500)
        expect(history).to_contain_text("合成负责医生 · 医生回复")
        expect(history.get_by_text(result["text"], exact=True)).to_have_count(0)
        expect(patient.get_by_role("region", name="回复建议")).to_have_count(0)
        capture(patient, "patient-only-sees-doctors-final-text", full_page=False)

        ask(patient, "复诊几点到？")
        store.escalate(nurse, visit, 1, 3)
        clinician.bring_to_front()
        expect(editor).to_have_value("", timeout=8500)
        editor.fill(handwritten)
        clinician.evaluate("""() => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (!url.endsWith("/question-draft")) return realFetch(url, options);
            window.fetch = realFetch;
            const response = await realFetch(url, options);
            return new Promise(resolve => {
              window.releaseQuestionDraft = () => resolve(response);
              document.documentElement.dataset.questionDraftHeld = "true";
            });
          };
        }""")
        clinician.get_by_role("button", name="起草回复").click()
        expect(clinician.locator("html")).to_have_attribute("data-question-draft-held", "true")
        sibling = open_page(medical, clinical_path)
        sibling.get_by_label("发给患者的回复").fill(other_answer)
        with sibling.expect_response("**/action") as sent:
            sibling.get_by_role("button", name="发送给患者").click()
        assert sent.value.ok
        clinician.bring_to_front()
        expect(clinician.locator("#staff-question-destination")).to_contain_text("这条留言已有回复", timeout=8500)
        clinician.evaluate("""async () => {
          window.releaseQuestionDraft();
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }""")
        expect(preview).to_have_count(0)
        expect(editor).to_have_value(handwritten)
        expect(clinician.get_by_role("button", name="发送给患者")).to_be_disabled()
        patient.bring_to_front()
        expect(history.get_by_text(other_answer, exact=True)).to_have_count(1, timeout=8500)
        assert not errors


def test_staff_answer_receipt_recovers_reads_and_separates_same_text_submissions(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "staff-answer-receipts.sqlite")
    _, doctor_key = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    plan = {
        "kind": "check-appointment", "label": "合成答复回执", "instruction": "合成出院计划。",
        "provenance": "合成签署", "appointment": (local_day() + timedelta(days=3)).isoformat(),
        "contact": "010-55550123",
    }
    visit = store.publish(doctor, plan, uuid4().hex, nurse=nurse_id)["id"]
    access = store.release_invitation(nurse, visit, 1, uuid4().hex)
    first_question = "这是第一条合成问题。"
    second_question = "这是第二条合成问题。"
    first_answer = "医生已经确认第一条合成留言。"
    same_answer = "两个标签页输入的合成答复完全相同。"

    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 320, "height": 640}) as phones,
        browser.new_context(viewport={"width": 1280, "height": 900}) as medical,
    ):
        errors = []

        def open_page(context, suffix):
            page = context.new_page()
            page.on("pageerror", lambda problem: errors.append(str(problem)))
            page.goto(address + suffix)
            return page

        def ask(page, message):
            page.get_by_role("button", name="给随访护士留言").click()
            page.get_by_label("想请护士确认什么？").fill(message)
            page.get_by_role("button", name="确认发送", exact=True).click()

        def answer(page, message):
            page.get_by_label("发给患者的回复").fill(message)
            page.get_by_role("button", name="发送给患者").click()

        def drop_action(page):
            page.evaluate("""() => {
              const realFetch = window.fetch;
              window.fetch = (url, options) => {
                if (!url.endsWith("/action") || options?.method !== "POST") return realFetch(url, options);
                window.fetch = realFetch;
                window.syntheticBlockedAction = JSON.parse(options.body);
                return Promise.reject(new TypeError("synthetic write never reached the server"));
              };
            }""")

        patient = open_page(phones, "/preparation#invite=" + access)
        with patient.expect_response("**/action") as sent:
            ask(patient, first_question)
        assert sent.value.ok
        store.escalate(nurse, visit, 1, 1)
        expect(patient.get_by_text("护士已转给负责医生。", exact=True)).to_be_visible(timeout=8500)

        clinical_path = "/preparation?visit=" + visit
        clinician = open_page(medical, clinical_path)
        clinician.get_by_label("访问码", exact=True).fill(doctor_key)
        clinician.get_by_role("button", name="进入工作区").click()
        expect(clinician.get_by_label("发给患者的回复")).to_be_visible()
        interrupt_report(clinician, "/action")
        with clinician.expect_response("**/action") as sent:
            answer(clinician, first_answer)
        assert sent.value.ok
        first_request = sent.value.request.post_data_json["request_id"].replace("-", "")
        receipt = clinician.get_by_role("region", name="医护答复回执")
        expect(receipt).to_contain_text("这次回复已保存")
        expect(receipt).to_contain_text(first_question)
        expect(receipt.get_by_role("button", name="核对本次回复")).to_have_count(0)
        capture(clinician, "doctor-confirmed-answer-read-disconnected", full_page=False)

        patient.bring_to_front()
        notice = patient.get_by_role("button", name="查看留言回复")
        expect(notice).to_be_in_viewport(timeout=8500)
        expect(patient.get_by_role("region", name="协助记录")).to_contain_text(first_answer)
        expect(patient.get_by_role("button", name="撤回求助")).to_have_count(0)
        drop_action(patient)
        ask(patient, "本次合成新留言从未送达。")
        expect(patient.get_by_role("region", name="留言发送结果")).to_contain_text("留言发送结果待确认")
        expect(notice).to_be_visible()
        capture(patient, "patient-can-see-prior-reply-after-next-send-fails", full_page=False)
        notice.press("Enter")
        expect(patient.locator("#question-latest-reply")).to_be_focused()
        expect(notice).to_have_count(0)

        clinician.bring_to_front()
        api_calls = []
        clinician.on("request", lambda outgoing: api_calls.append((outgoing.method, outgoing.url)))
        receipt.get_by_role("button", name="重新读取问单").press("Enter")
        expect(receipt).to_have_count(0)
        expect(clinician.locator("#staff-question-destination")).to_be_focused()
        expect(clinician.get_by_text(first_answer, exact=True)).to_be_visible()
        assert api_calls and all(method == "GET" for method, _ in api_calls)

        another_patient = open_page(phones, "/preparation")
        refresh = another_patient.get_by_role("button", name="更新计划", exact=True)
        ask_nurse = another_patient.get_by_role("button", name="给随访护士留言")
        question = another_patient.get_by_label("想请护士确认什么？")
        expect(another_patient.get_by_role("region", name="协助记录")).to_contain_text(first_answer)
        expect(ask_nurse).to_be_enabled()
        another_patient.evaluate("""visit => {
          const originalFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (url !== "/api/visits/" + visit || options?.method) return originalFetch(url, options);
            window.fetch = originalFetch;
            const response = await originalFetch(url, options);
            document.documentElement.dataset.patientPlanReadHeld = "true";
            await new Promise(resolve => { window.releasePatientPlanRead = resolve; });
            return response;
          };
        }""", visit)
        refresh.click()
        expect(another_patient.locator("html")).to_have_attribute("data-patient-plan-read-held", "true")
        expect(ask_nurse).to_be_visible()
        expect(ask_nurse).to_be_disabled()
        expect(question).to_have_count(0)
        another_patient.evaluate("window.releasePatientPlanRead()")
        expect(refresh).to_be_enabled()
        expect(ask_nurse).to_be_enabled()
        with another_patient.expect_response("**/action") as sent:
            ask(another_patient, second_question)
        assert sent.value.ok
        store.escalate(nurse, visit, 1, 3)
        clinician.bring_to_front()
        expect(clinician.get_by_label("发给患者的回复")).to_be_visible(timeout=8500)
        drop_action(clinician)
        answer(clinician, same_answer)
        expect(receipt).to_contain_text("回复发送结果待核对")
        expect(receipt.get_by_role("button", name="重试原回复")).to_be_visible()
        blocked = clinician.evaluate("window.syntheticBlockedAction")

        same_account = open_page(medical, clinical_path)
        with same_account.expect_response("**/action") as sent:
            answer(same_account, same_answer)
        assert sent.value.ok
        second_request = sent.value.request.post_data_json["request_id"].replace("-", "")
        assert second_request != blocked["request_id"].replace("-", "")
        clinician.bring_to_front()
        expect(clinician.locator("#staff-question-destination")).to_contain_text("已有回复", timeout=8500)
        expect(receipt.get_by_role("button", name="重试原回复")).to_have_count(0)
        with clinician.expect_response("**/question-answer-receipt") as checked:
            receipt.get_by_role("button", name="核对本次回复").press("Enter")
        assert checked.value.request.post_data_json == {
            "request_id": blocked["request_id"], "assignment": blocked["assignment"],
        }
        assert checked.value.json() == {"saved": False}
        expect(receipt).to_contain_text("暂未查到本次提交的记录")
        expect(receipt).to_contain_text(second_question)
        capture(clinician, "doctor-same-text-different-original-request", full_page=False)

        store.replace(doctor, visit, 1, False, {**plan, "instruction": "第二版合成出院计划。"})
        clinician.evaluate("""visit => {
          const originalFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (url !== "/api/visits/" + visit || options?.method) return originalFetch(url, options);
            window.fetch = originalFetch;
            const response = await originalFetch(url, options);
            document.documentElement.dataset.staffPlanReadHeld = "true";
            await new Promise(resolve => { window.releaseStaffPlanRead = resolve; });
            return response;
          };
        }""", visit)
        refresh_doctor = clinician.get_by_role("button", name="更新计划", exact=True)
        refresh_doctor.click()
        expect(clinician.locator("html")).to_have_attribute("data-staff-plan-read-held", "true")
        expect(receipt).to_contain_text("第 1 版计划的问单")
        expect(receipt).to_contain_text(second_question)
        expect(receipt.get_by_role("button", name="重试原回复")).to_have_count(0)
        receipt.get_by_text("查看本次提交的原文", exact=True).click()
        expect(receipt.get_by_text(same_answer, exact=True)).to_be_visible()
        clinician.evaluate("window.releaseStaffPlanRead()")
        expect(clinician.get_by_text("第二版合成出院计划。", exact=True)).to_be_visible()
        expect(refresh_doctor).to_be_enabled()
        expect(receipt.get_by_text(same_answer, exact=True)).to_be_visible()
        receipt.get_by_role("button", name="收起本次记录").press("Enter")
        folded = clinician.get_by_text("已收起的答复回执", exact=False)
        expect(folded).to_be_focused()
        expect(receipt).not_to_be_visible()

        third_question = "这是新计划收到的合成问单。"
        third_answer = "这是回执被截断的合成答复。"
        clinician.evaluate("""(question) => {
          const originalFetch = window.fetch;
          window.fetch = async (url, options) => {
            const response = await originalFetch(url, options);
            if (!url.endsWith("/cadence") || !response.ok || window.releaseQuestionRead) return response;
            const payload = await response.clone().json();
            if (!payload.inbox?.escalated || !payload.inbox.task?.events.some(event => event.detail === question)) return response;
            window.fetch = originalFetch;
            document.documentElement.dataset.questionReadPending = "true";
            await new Promise(resolve => { window.releaseQuestionRead = resolve; });
            return response;
          };
        }""", third_question)
        another_patient.bring_to_front()
        with another_patient.expect_response(
            lambda response: response.request.method == "GET" and response.url == address + "/api/visits/" + visit,
        ) as refreshed:
            refresh.click()
        assert refreshed.value.ok and refreshed.value.json()["revision"] == 2
        expect(refresh).to_be_enabled()
        expect(ask_nurse).to_be_enabled()
        with another_patient.expect_response("**/action") as sent:
            ask(another_patient, third_question)
        assert sent.value.ok
        store.escalate(nurse, visit, 2, 1)
        clinician.bring_to_front()
        expect(clinician.locator("html")).to_have_attribute("data-question-read-pending", "true", timeout=8500)
        expect(folded).to_be_focused()
        folded.evaluate("""summary => {
          summary.addEventListener("blur", () => { document.documentElement.dataset.receiptBlurred = "true"; });
        }""")
        clinician.keyboard.down("Space")
        clinician.evaluate("window.releaseQuestionRead()")
        expect(clinician.get_by_label("发给患者的回复")).to_be_visible()
        expect(folded).to_be_focused()
        assert clinician.locator("html").get_attribute("data-receipt-blurred") is None
        clinician.keyboard.up("Space")
        old_receipt = receipt.filter(has_text=second_question)
        expect(old_receipt.get_by_text(same_answer, exact=True)).to_be_visible()
        interrupt_report(clinician, "/action", lose_receipt=True)
        with clinician.expect_response("**/action") as sent:
            answer(clinician, third_answer)
        assert sent.value.ok
        third_submission = sent.value.request.post_data_json
        third_request = third_submission["request_id"]
        original = receipt.filter(has_text=third_question)
        expect(original).to_contain_text("回复发送结果待核对")
        with clinician.expect_response("**/question-answer-receipt") as checked:
            original.get_by_role("button", name="核对本次回复").press("Enter")
        assert checked.value.request.post_data_json == {
            "request_id": third_request, "assignment": third_submission["assignment"],
        }
        assert checked.value.json()["saved"] is True
        expect(original).to_contain_text("这次回复已保存")
        expect(original.get_by_role("button", name="重试原回复")).to_have_count(0)
        expect(old_receipt).to_contain_text("本次提交暂未查到保存记录")
        capture(clinician, "doctor-exact-answer-receipt-recovered", full_page=False)
        original.get_by_role("button", name="重新读取问单").press("Enter")
        expect(original).to_have_count(0)
        expect(clinician.get_by_text(third_answer, exact=True)).to_be_visible()
        expect(folded).to_be_visible()
        expect(old_receipt).not_to_be_visible()
        folded.press("Enter")
        old_receipt.get_by_text("查看本次提交的原文", exact=True).click()
        expect(old_receipt.get_by_text(same_answer, exact=True)).to_be_visible()
        assert not errors
        with store.tx() as db:
            rows = db.execute(
                "SELECT request_id FROM actions WHERE visit_id=? AND action='answer' ORDER BY revision, sequence", (visit,),
            ).fetchall()
            assert [row["request_id"] for row in rows] == [first_request, second_request, third_request.replace("-", "")]


@pytest.mark.parametrize("switch", ["stale-write", "ui-switch"])
def test_staff_answer_receipt_cannot_carry_a_draft_to_another_clinician_session(tmp_path, browser, switch):
    from uuid import uuid4

    store = PilotStore(tmp_path / "staff-answer-account.sqlite")
    original_id, original_key = store.issue_staff("合成原医生", "doctor")
    successor_id, successor_key = store.issue_staff("合成接班医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成转交护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    original, nurse, terminal = (store.login(key) for key in (original_key, nurse_key, terminal_key))
    visit = store.publish(original, {
        "kind": "check-appointment", "label": "合成接班病例", "instruction": "合成出院计划。",
        "provenance": "合成签署", "appointment": (local_day() + timedelta(days=3)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    store.detail(patient, visit)
    store.advance(patient, visit, 1, 0, uuid4().hex, "ask", "合成接班前问单。")
    store.escalate(nurse, visit, 1, 1)
    draft = "原医生尚未送达的合成答复。"
    replacement = "接班医生核对后收到的合成答复。"

    with live_url(store.path, "--pilot") as address, browser.new_context() as workstation:
        details = "/preparation?visit=" + visit
        page = workstation.new_page()
        page.goto(address + details)
        page.get_by_label("访问码", exact=True).fill(original_key)
        page.get_by_role("button", name="进入工作区").click()
        editor = page.get_by_label("发给患者的回复")
        editor.fill(draft)
        page.evaluate("""() => {
          const realFetch = window.fetch;
          let firstAction = true;
          window.fetch = (url, options) => {
            if (url.endsWith("/cadence")) return Promise.reject(new TypeError("synthetic poll unavailable"));
            if (url.endsWith("/action") && options?.method === "POST" && firstAction) {
              firstAction = false;
              return Promise.reject(new TypeError("synthetic write never reached the server"));
            }
            return realFetch(url, options);
          };
        }""")
        page.get_by_role("button", name="发送给患者").click()
        receipt = page.get_by_role("region", name="医护答复回执")
        expect(receipt).to_contain_text("回复发送结果待核对")

        with store.tx() as db:
            basis = db.execute("SELECT doctor_basis FROM followup_staffing_current WHERE id=?", (visit,)).fetchone()[0]
        store.terminal_reassign(terminal, visit, "doctor", successor_id, basis, uuid4().hex)
        other = workstation.new_page()
        other.goto(address + "/preparation")
        if switch == "stale-write":
            assert other.evaluate("""async code => (await fetch("/api/login", {
              method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code })
            })).ok""", successor_key)
            page.bring_to_front()
            with page.expect_response("**/action") as attempted:
                receipt.get_by_role("button", name="重试原回复").press("Enter")
            assert attempted.value.status == 401 and attempted.value.json()["code"] == "session_changed"
            assert attempted.value.request.headers["x-continu-actor"] == original_id
        else:
            page.evaluate("""() => {
              const realFetch = window.fetch;
              window.fetch = (url, options) => {
                if (!url.endsWith("/question-answer-receipt")) return realFetch(url, options);
                return new Promise((_, reject) => {
                  window.releaseSyntheticReceipt = () => reject(new TypeError("synthetic read interrupted"));
                  document.documentElement.dataset.syntheticReceiptHeld = "true";
                });
              };
            }""")
            receipt.get_by_text("查看本次提交的原文", exact=True).click()
            expect(receipt.get_by_text(draft, exact=True)).to_be_visible()
            receipt.get_by_role("button", name="核对本次回复").press("Enter")
            expect(page.locator("html")).to_have_attribute("data-synthetic-receipt-held", "true")
            other.get_by_role("button", name="退出", exact=True).click()
            expect(receipt).to_have_count(0)
            other.get_by_label("访问码", exact=True).fill(successor_key)
            other.get_by_role("button", name="进入工作区").click()
            expect(editor).to_have_value("")
        expect(page.get_by_text("合成接班医生", exact=True).first).to_be_visible()
        expect(receipt).to_have_count(0)
        expect(editor).to_have_value("")
        capture(page, "successor-session-clears-original-answer-" + switch, full_page=False)
        editor.fill(replacement)
        with page.expect_response("**/action") as sent:
            page.get_by_role("button", name="发送给患者").click()
        assert sent.value.ok and sent.value.request.headers["x-continu-actor"] == successor_id
        expect(page.get_by_text(replacement, exact=True)).to_be_visible()
        if switch == "ui-switch":
            page.evaluate("window.releaseSyntheticReceipt()")
        with store.tx() as db:
            assert [tuple(row) for row in db.execute(
                "SELECT actor_id,detail FROM actions WHERE visit_id=? AND action='answer'", (visit,),
            )] == [(successor_id, replacement)]


def test_live_question_update_preserves_role_drafts_and_exact_patient_receipt(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "live-question.sqlite")
    _, doctor_key = store.issue_staff("合成接手医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成转交护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成实时问单", "instruction": "合成出院计划。",
        "provenance": "合成签署", "appointment": (local_day() + timedelta(days=3)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    access = store.release_invitation(nurse, visit, 1, uuid4().hex)
    text = "两台设备上写了相同的合成问题。"
    answer = "这是接手医生对已收到问单的合成答复。"
    nurse_draft = "护士的合成草稿尚未发送。"

    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 320, "height": 640}) as phones,
        browser.new_context(viewport={"width": 390, "height": 760}) as nursing,
        browser.new_context(viewport={"width": 1280, "height": 900}) as medical,
    ):
        errors = []

        def page_in(context, suffix):
            page = context.new_page()
            page.on("pageerror", lambda problem: errors.append(str(problem)))
            page.goto(address + suffix)
            return page

        def ask(page, message):
            page.get_by_role("button", name="给随访护士留言").click()
            page.get_by_label("想请护士确认什么？").fill(message)
            page.get_by_role("button", name="确认发送", exact=True).click()

        patient = page_in(phones, "/preparation#invite=" + access)
        patient.evaluate("""() => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (url.endsWith("/action") && options?.method === "POST") {
              window.fetch = realFetch;
              window.syntheticBlockedQuestion = JSON.parse(options.body);
              throw new TypeError("synthetic action never reached the server");
            }
            return realFetch(url, options);
          };
        }""")
        ask(patient, text)
        pending = patient.get_by_role("region", name="留言发送结果")
        expect(pending).to_contain_text("留言发送结果待确认")
        blocked = patient.evaluate("window.syntheticBlockedQuestion")
        checkin = patient.get_by_label("想告诉护士的变化")
        checkin.fill("近况草稿不能被问单更新打断。")
        checkin.evaluate("node => { node.setSelectionRange(4, 4); window.syntheticCheckinInput = node; }")
        other = page_in(phones, "/preparation")
        with other.expect_response("**/action") as sent:
            ask(other, text)
        assert sent.value.ok
        committed_id = sent.value.request.post_data_json["request_id"].replace("-", "")
        assert committed_id != blocked["request_id"].replace("-", "")

        nurse_page = page_in(nursing, "/preparation?visit=" + visit)
        nurse_page.get_by_label("访问码", exact=True).fill(nurse_key)
        nurse_page.get_by_role("button", name="进入工作区").click()
        editor = nurse_page.get_by_label("发给患者的回复")
        editor.fill(nurse_draft)
        editor.evaluate("node => { node.setSelectionRange(5, 5); window.syntheticNurseInput = node; }")
        forwarding = page_in(nursing, "/preparation?visit=" + visit)
        forwarding.get_by_role("button", name="转交负责医生").click()
        expect(forwarding.locator("#staff-question-destination")).to_contain_text("当前由 合成接手医生")
        nurse_page.bring_to_front()
        expect(nurse_page.get_by_role("button", name="发送给患者")).to_be_disabled(timeout=8500)
        expect(nurse_page.get_by_role("button", name="转交负责医生")).to_be_disabled()
        expect(nurse_page.locator("#staff-question-destination")).to_contain_text("尚未发送")
        expect(editor).to_be_focused()
        expect(editor).to_have_value(nurse_draft)
        assert editor.evaluate("node => node === window.syntheticNurseInput && node.selectionStart === 5")
        capture(nurse_page, "nurse-transfer-keeps-original-reply-draft", full_page=False)

        patient.bring_to_front()
        expect(patient.get_by_text("护士已转给负责医生。", exact=True)).to_be_visible(timeout=8500)
        expect(pending).to_contain_text("留言发送结果待确认")
        expect(checkin).to_be_focused()
        patient.evaluate("""async visit => {
          const realFetch = window.fetch;
          const endpoint = "/api/visits/" + visit + "/cadence";
          const earlier = await (await realFetch(endpoint, {
            headers: { "X-Continu-Inbox": "1:" + "0".repeat(64) },
          })).json();
          window.fetch = (url, options) => {
            if (url !== endpoint) return realFetch(url, options);
            window.fetch = (path, fields) => {
              if (path !== endpoint) return realFetch(path, fields);
              window.fetch = realFetch;
              document.documentElement.dataset.syntheticInboxFailed = "true";
              return Promise.resolve(new Response("{}", { status: 503 }));
            };
            return new Promise(resolve => {
              document.documentElement.dataset.syntheticInboxOldHeld = "true";
              window.releaseSyntheticInbox = () => resolve(Response.json(earlier));
            });
          };
        }""", visit)
        expect(patient.locator("html")).to_have_attribute("data-synthetic-inbox-old-held", "true", timeout=8500)
        background_reads = []
        patient.on("request", lambda outgoing: background_reads.append((outgoing.method, outgoing.url)))
        clinician = page_in(medical, "/preparation?visit=" + visit)
        clinician.get_by_label("访问码", exact=True).fill(doctor_key)
        clinician.get_by_role("button", name="进入工作区").click()
        clinician.get_by_label("发给患者的回复").fill(answer)
        clinician.get_by_role("button", name="发送给患者").click()
        expect(clinician.get_by_text(answer, exact=True)).to_be_visible()

        patient.bring_to_front()
        expect(patient.locator("html")).to_have_attribute("data-synthetic-inbox-failed", "true", timeout=8500)
        history = patient.get_by_role("region", name="协助记录")
        expect(history).to_contain_text(answer, timeout=8500)
        expect(history).to_contain_text("合成接手医生 · 医生回复")
        expect(patient.get_by_role("button", name="查看留言回复")).to_be_in_viewport()
        expect(pending).to_contain_text("留言发送结果待确认")
        expect(patient.get_by_role("button", name="撤回求助")).to_have_count(0)
        patient.evaluate("""async () => {
          window.releaseSyntheticInbox();
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }""")
        expect(history).to_contain_text(answer)
        expect(pending).to_contain_text("留言发送结果待确认")
        expect(checkin).to_be_focused()
        assert checkin.evaluate("node => node === window.syntheticCheckinInput && node.selectionStart === 4")
        assert background_reads and all(method == "GET" and url.endswith("/cadence") for method, url in background_reads)
        capture(patient, "patient-live-answer-keeps-unconfirmed-message", full_page=False)
        patient.get_by_role("button", name="查看留言回复").press("Enter")
        expect(patient.locator("#question-latest-reply")).to_be_focused()
        other.bring_to_front()
        expect(other.get_by_text(answer, exact=True)).to_be_visible(timeout=8500)
        other.get_by_role("checkbox", name="核对到诊地点").click()
        expect(other.get_by_role("checkbox", name="核对到诊地点")).to_be_checked()
        patient.bring_to_front()
        expect(patient.get_by_role("checkbox", name="核对到诊地点")).to_be_checked(timeout=8500)
        expect(patient.get_by_role("button", name="查看留言回复")).to_have_count(0)
        with patient.expect_response("**/action") as retried:
            pending.get_by_role("button", name="重试原留言").press("Enter")
        assert retried.value.status == 409 and retried.value.request.post_data_json == blocked
        expect(patient.get_by_label("想请护士确认什么？")).to_have_value(text)
        with store.tx() as db:
            assert [row[0] for row in db.execute(
                "SELECT request_id FROM actions WHERE visit_id=? AND action='ask'", (visit,),
            )] == [committed_id]
            assert db.execute("SELECT count(*) FROM escalations WHERE visit_id=?", (visit,)).fetchone()[0] == 1

        nurse_page.bring_to_front()
        expect(nurse_page.locator("#staff-question-destination")).to_contain_text("这条留言已有回复。", timeout=8500)
        expect(editor).to_have_value(nurse_draft)
        nurse_page.get_by_role("button", name="更新计划", exact=True).click()
        expect(editor).to_have_value(nurse_draft)
        expect(nurse_page.get_by_role("button", name="发送给患者")).to_be_disabled()
        other.bring_to_front()
        expect(other.get_by_text(answer, exact=True)).to_be_visible(timeout=8500)
        ask(other, "下一条合成问单。")
        nurse_page.bring_to_front()
        expect(nurse_page.get_by_role("button", name="发送给患者")).to_be_enabled(timeout=8500)
        expect(editor).to_have_value("")
        nurse_page.get_by_text("其他问单留在本页的草稿", exact=True).click()
        expect(nurse_page.get_by_text(nurse_draft, exact=True)).to_be_visible()
        other.bring_to_front()
        store.withdraw(doctor, visit, 1)
        expect(other.get_by_text("本次随访已结束。可以查看原记录或联系科室。", exact=True).first).to_be_visible(timeout=8500)
        with store.tx() as db:
            version = db.execute("SELECT max(sequence) FROM actions WHERE visit_id=?", (visit,)).fetchone()[0]
        final_answer = "计划结束后保留的合成答复。"
        store.advance(nurse, visit, 1, version, uuid4().hex, "answer", final_answer)
        expect(other.get_by_role("region", name="协助记录")).to_contain_text(final_answer, timeout=8500)
        expect(other.get_by_role("button", name="给随访护士留言")).to_have_count(0)
        assert not errors


@pytest.mark.parametrize("submitter", ["other-tab", "lost-receipt", "lost-read", "revision-retry"])
def test_trend_review_distinguishes_other_tab_completion_from_a_lost_receipt(browser, cadence, submitter):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成原复核医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成当班护士", "nurse")
    _, successor_key = store.issue_staff("合成接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成院内终端", "terminal")
    doctor = store.login(doctor_key)
    nurse = store.login(nurse_key)
    today = local_day()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成连续变化交班", "instruction": "合成出院计划。",
        "provenance": "合成签署", "appointment": (today + timedelta(days=3)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient_token = store.login(invite, role="patient")
    move(-2, 8)
    scheduler.sign(doctor, visit, {
        **fields, "starts": (today - timedelta(days=2)).isoformat(), "ends": (today - timedelta(days=1)).isoformat(),
    })
    first_report = "合成首日自报变化。"
    move(-2, 10)
    store.record_checkin(patient_token, visit, 1, "worse", first_report, uuid4().hex)
    move(-1, 10)
    store.record_checkin(patient_token, visit, 1, "worse", "合成次日自报变化。", uuid4().hex)
    move(0, 10)

    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 414, "height": 840}) as doctors,
        browser.new_context(viewport={"width": 320, "height": 640}) as phones,
        browser.new_context(viewport={"width": 320, "height": 640}) as nurses,
        browser.new_context(viewport={"width": 1280, "height": 900}) as terminals,
    ):
        errors = []
        details = "/preparation?visit=" + visit

        def open_page(context, path, key=""):
            page = context.new_page()
            page.on("pageerror", lambda problem: errors.append(str(problem)))
            page.goto(address + path)
            if key:
                page.get_by_label("访问码", exact=True).fill(key)
                page.get_by_role("button", name="进入工作区").click()
            return page

        original = open_page(doctors, details, doctor_key)
        editor = original.get_by_label("如需回复患者，可写在这里")
        draft = "医生仍在撰写、没有发送的合成原稿。"
        editor.fill(draft)
        editor.evaluate("node => { node.setSelectionRange(2, 5); window.firstReviewEditor = node; }")
        if submitter == "revision-retry":
            original.evaluate("""() => {
              const realFetch = window.fetch;
              window.fetch = (url, options) => {
                if (url.endsWith("/cadence")) return Promise.reject(new TypeError("synthetic poll paused"));
                if (!window.heldReview && url.endsWith("/cadence/action")) {
                  window.heldReview = { url, options };
                  window.releaseOriginalReview = () => realFetch(url, options).then(result => result.ok);
                  throw new TypeError("synthetic write interrupted before response");
                }
                return realFetch(url, options);
              };
            }""")
            original.get_by_role("button", name="确认复核", exact=True).click()
            expect(original.get_by_text("本页提交结果待核对。", exact=False)).to_be_visible()
            pending = original.evaluate("JSON.parse(window.heldReview.options.body)")
            store.replace(doctor, visit, 1, False, {
                "kind": "check-appointment", "instruction": "第二版合成出院计划。", "provenance": "合成续签",
                "appointment": (today + timedelta(days=3)).isoformat(), "contact": "010-55550123",
            })
            original.get_by_role("button", name="更新计划", exact=True).click()
            expect(original.get_by_text("第二版合成出院计划。", exact=True)).to_be_visible()
            expect(editor).to_have_value(draft)
            assert not original.evaluate("window.releaseOriginalReview()")
            with store.tx() as db:
                assert not db.execute(
                    "SELECT id FROM followup_cadence_actions WHERE task_id=?", (pending["task"],),
                ).fetchone()
            original.get_by_role("button", name="已核对当前安排，继续编辑回复", exact=True).click()
            expect(editor).to_have_value(draft)
            with original.expect_response("**/cadence/action") as rechecked:
                original.get_by_role("button", name="确认复核", exact=True).click()
            checked = rechecked.value.request.post_data_json
            assert rechecked.value.ok and checked["revision"] == "2" and checked["message"] == draft
            assert checked["request_id"] != pending["request_id"]
            expect(original.get_by_role("region", name="复核回复记录")).to_contain_text(draft)
            with store.tx() as db:
                assert [row[0] for row in db.execute(
                    "SELECT id FROM followup_cadence_actions WHERE task_id=?", (pending["task"],),
                )] == [checked["request_id"].replace("-", "")]
            assert not errors
            return
        if submitter == "other-tab":
            writer = open_page(doctors, details)
        else:
            writer = original
            if submitter == "lost-receipt":
                interrupt_report(writer, "/cadence/action", lose_receipt=True)
            else:
                writer.evaluate("""() => {
                  const realFetch = window.fetch;
                  let saved = false;
                  window.fetch = async (url, options) => {
                    if (saved && !options?.method && url.endsWith("/checkins")) {
                      window.fetch = realFetch;
                      return new Promise((_, reject) => {
                        window.releaseReviewRead = () => reject(new TypeError("synthetic read disconnected"));
                        document.documentElement.dataset.reviewReadHeld = "true";
                      });
                    }
                    const result = await realFetch(url, options);
                    if (url.endsWith("/cadence/action") && options?.method === "POST" && result.ok) saved = true;
                    return result;
                  };
                }""")
        with writer.expect_response("**/cadence/action") as response:
            writer.get_by_role("button", name="确认复核", exact=True).click()
        assert response.value.ok
        signed = response.value.request.post_data_json
        assert signed["message"] == ("" if submitter == "other-tab" else draft)

        original.bring_to_front()
        if submitter == "lost-read":
            expect(original.locator("html")).to_have_attribute("data-review-read-held", "true")
            reread = original.get_by_role("button", name="重新读取复核", exact=True)
            expect(reread).to_be_disabled()
            expect(original.get_by_text("本页提交的复核已保存。正在读取最新记录。", exact=True)).to_be_visible()
            expect(original.get_by_role("button", name="确认复核", exact=True)).to_have_count(0)
            original.evaluate("window.releaseReviewRead()")
            expect(reread).to_be_enabled()
            followups = []
            original.on("request", lambda outgoing: followups.append(outgoing.method))
            reread.press("Enter")
            expect(reread).to_have_count(0)
            expect(original.get_by_role("region", name="复核回复记录")).to_contain_text(draft)
            assert followups and set(followups) == {"GET"}
        else:
            note = ("这项复核已完成。本页草稿未发送，可查看或复制。" if submitter == "other-tab"
                    else "这项复核已完成。本页提交的复核已保存。")
            expect(original.get_by_text(note, exact=True)).to_be_visible(timeout=8500)
            expect(original.get_by_role("button", name="确认复核", exact=True)).to_have_count(0)
            expect(editor).to_have_value(draft)
            assert editor.evaluate("node => node.readOnly")
        if submitter == "other-tab":
            expect(editor).to_be_focused()
            assert editor.evaluate(
                "node => node === window.firstReviewEditor && node.selectionStart === 2 && node.selectionEnd === 5",
            )
        capture(original, "doctor-review-" + submitter, full_page=False)

        patient = open_page(phones, "/preparation#invite=" + invite)
        inbox = patient.get_by_role("region", name="医生的随访回复")
        if submitter == "other-tab":
            expect(inbox).to_have_count(0)
        else:
            expect(inbox.get_by_text(draft, exact=True)).to_have_count(1)
        expect(patient.get_by_role("region", name="最近一次连续变化复核")).to_have_count(0)
        report = patient.locator("#checkin-history > li").filter(has_text=first_report)
        report.get_by_role("button", name="更正这条近况").click()
        patient.get_by_label("更正后的变化").select_option("same")
        amended = "合成复核后才加入的更正。"
        patient.get_by_label("更正后的说明").fill(amended)
        patient.get_by_role("button", name="保存更正").click()
        expect(patient.get_by_text("更正已保存", exact=False)).to_be_visible()
        expect(patient.get_by_role("button", name="我已看到", exact=True)).to_have_count(0 if submitter == "other-tab" else 1)

        terminal = open_page(terminals, "/preparation", terminal_key)
        terminal.get_by_text("交接给另一位护士", exact=True).click()
        terminal.get_by_label("接手护士").select_option(label="合成接班护士")
        terminal.get_by_role("button", name="确认交接", exact=True).click()
        expect(terminal.get_by_text("合成原复核医生 · 合成接班护士", exact=True)).to_be_visible()
        successor = open_page(nurses, details, successor_key)
        summary = successor.get_by_role("region", name="最近一次连续变化复核")
        expect(summary).to_contain_text("合成原复核医生")
        expect(summary).to_contain_text("未向患者发送回复" if submitter == "other-tab" else "已发出回复 · 待患者确认")
        assert summary.locator("time").get_attribute("datetime")
        with successor.expect_response("**/cadence/review-evidence") as recovered:
            summary.get_by_role("button", name="查看复核依据").press("Enter")
        assert recovered.value.ok and recovered.value.request.post_data_json == {"review": signed["request_id"].replace("-", "")}
        evidence = summary.get_by_role("region", name="本次复核依据")
        expect(evidence).to_be_focused()
        expect(evidence.get_by_text("复核时沿用触发版本。").first).to_be_visible()
        expect(evidence.get_by_text("复核后患者更正 · 差不多", exact=True)).to_be_visible()
        expect(evidence.get_by_text(amended, exact=True)).to_be_visible()
        if submitter == "other-tab":
            patient.bring_to_front()
            report.get_by_role("button", name="更正这条近况").click()
            patient.get_by_label("更正后的变化").select_option("unsure")
            newest = "护士已打开依据后，患者补充的第二条合成更正。"
            patient.get_by_label("更正后的说明").fill(newest)
            patient.get_by_role("button", name="保存更正").click()
            expect(patient.get_by_text("更正已保存", exact=False)).to_be_visible()
            successor.bring_to_front()
            new_evidence = summary.get_by_role("button", name="读取新的更正", exact=True)
            expect(new_evidence).to_be_visible(timeout=8500)
            expect(evidence).to_be_focused()
            expect(evidence.get_by_text(amended, exact=True)).to_be_visible()
            expect(evidence.get_by_text(newest, exact=True)).to_have_count(0)
            new_evidence.focus()
            expect(new_evidence).to_be_focused()
            with successor.expect_response("**/cadence/review-evidence") as refreshed:
                new_evidence.press("Enter")
            assert refreshed.value.ok and refreshed.value.request.post_data_json == recovered.value.request.post_data_json
            expect(evidence.get_by_text(newest, exact=True)).to_be_visible()
        capture(successor, "nurse-handoff-review-" + submitter, full_page=False)
        assert not errors
    with store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_cadence_actions WHERE task_id=?", (signed["task"],)).fetchone()[0] == 1


def test_continuing_worsening_keeps_doctor_drafts_and_signed_patient_replies_separate(browser, cadence):
    from contextlib import ExitStack
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成复核医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成接收护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    today = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成持续变化患者", "instruction": "合成出院计划。",
        "provenance": "合成签署", "appointment": (today + timedelta(days=4)).isoformat(),
        "contact": "010-55550123，工作日 9–17 点",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient_token = store.login(invite, role="patient")
    notes = [f"第 {day + 1} 天新报告的合成近况。" for day in range(4)]
    for day in (0, 1):
        move(day, 10)
        store.record_checkin(patient_token, visit, 1, "worse", notes[day], uuid4().hex)
    initial_task = scheduler.status(doctor, visit)["tasks"][0]

    with voice_browser_server(store.path, None) as address, ExitStack() as sessions:
        def page(width, key=None):
            context = sessions.enter_context(browser.new_context(viewport={"width": width, "height": 844}, has_touch=width < 800))
            view = context.new_page()
            if key:
                view.goto(address + "/preparation?visit=" + visit)
                view.get_by_label("访问码", exact=True).fill(key)
                view.get_by_role("button", name="进入工作区").click()
            else:
                view.goto(address + "/preparation#invite=" + invite)
            return view

        def submit_day(patient, day):
            move(day, 10)
            patient.bring_to_front()
            link = patient.get_by_role("link", name="填写今天的近况", exact=True)
            expect(link).to_be_visible(timeout=8500)
            link.click()
            patient.get_by_label("和上次比怎么样？").select_option("worse")
            patient.get_by_label("想告诉护士的变化").fill(notes[day])
            with patient.expect_response("**/cadence/report") as stored:
                patient.get_by_role("button", name="提交近况", exact=True).click()
            assert stored.value.status == 201
            expect(patient.locator("#checkin-" + stored.value.json()["id"])).to_be_focused()

        patient = page(390)
        mobile = page(390, doctor_key)
        original = mobile.locator("#cadence-work-" + initial_task["id"])
        draft = original.get_by_label("如需回复患者，可写在这里")
        original_draft = "复核终端的合成草稿，请保留本页编辑。"
        draft.fill(original_draft)
        original.get_by_role("button", name="起草回复", exact=True).click()
        previous_suggestion = original.get_by_role("region", name="回复建议")
        expect(previous_suggestion.locator("time")).to_have_count(2)
        expect(draft).to_have_value(original_draft)
        draft.focus()
        draft.evaluate("node => { window.originalInput = node; node.setSelectionRange(2, 6); }")

        submit_day(patient, 2)
        mobile.bring_to_front()
        expect(original.get_by_text(notes[2], exact=True)).to_be_visible(timeout=8500)
        expect(original.get_by_text("后续签到", exact=False)).to_be_visible()
        expect(previous_suggestion).to_have_count(0)
        expect(draft).to_be_focused()
        expect(draft).to_have_value(original_draft)
        assert draft.evaluate("node => node === window.originalInput && node.selectionStart === 2 && node.selectionEnd === 6")
        expect(original.get_by_role("button", name="确认复核")).to_be_disabled()
        capture(mobile, "doctor-review-keeps-draft-after-new-day", full_page=False)
        original.get_by_role("button", name="已核对近况，继续编辑回复").click()
        expect(draft).to_be_focused()
        expect(original.get_by_role("button", name="确认复核")).to_be_enabled()
        original.get_by_role("button", name="起草回复", exact=True).press("Enter")
        expect(previous_suggestion.get_by_role("button", name="加入回复草稿")).to_be_focused()

        desktop = page(1280, doctor_key)
        signing = desktop.locator("#cadence-work-" + initial_task["id"])
        message = "合成签署回复，已核对前三天的近况。"
        signing_draft = signing.get_by_label("如需回复患者，可写在这里")
        signing_draft.fill(message)
        signing.get_by_role("button", name="起草回复", exact=True).click()
        suggestion = signing.get_by_role("region", name="回复建议")
        expect(suggestion.locator("time")).to_have_count(3)
        text = suggestion.locator("blockquote").inner_text()
        expect(signing_draft).to_have_value(message)
        assert scheduler.status(patient_token, visit)["replies"] == []
        capture(desktop, "doctor-trend-draft-current-three-days", full_page=False)
        suggestion.get_by_role("button", name="加入回复草稿").click()
        message += "\n\n" + text
        expect(signing_draft).to_have_value(message)
        message += "请按实际情况填写。"
        signing_draft.fill(message)
        with desktop.expect_response("**/cadence/action") as sent:
            signing.get_by_role("button", name="确认复核").click()
        assert sent.value.ok
        assert sent.value.request.post_data_json["draft_basis"]
        old_reply = sent.value.request.post_data_json["request_id"].replace("-", "")
        patient.bring_to_front()
        replies = patient.get_by_role("region", name="医生的随访回复")
        expect(replies.get_by_text(message, exact=True)).to_be_visible(timeout=8500)
        replies.get_by_role("button", name="我已看到", exact=True).click()
        expect(replies.get_by_text("合成复核医生", exact=False)).to_be_visible()

        submit_day(patient, 3)
        mobile.bring_to_front()
        subsequent = mobile.get_by_role("region", name="连续变化复核").filter(has_text="复核后仍自报变差")
        expect(subsequent.get_by_text(notes[3], exact=True)).to_be_visible(timeout=8500)
        expect(subsequent.get_by_text(notes[2], exact=True)).to_be_visible()
        expect(subsequent.get_by_text("前次近况", exact=False)).to_be_visible()
        expect(subsequent.get_by_role("button", name="起草回复", exact=True)).to_be_visible()
        expect(subsequent.get_by_text(notes[0], exact=True)).to_have_count(0)
        expect(previous_suggestion).to_have_count(0)
        expect(draft).to_have_value(original_draft)
        expect(draft).to_be_focused()
        assert draft.evaluate("node => node === window.originalInput && node.readOnly")
        subsequent.scroll_into_view_if_needed()
        capture(mobile, "doctor-followup-review-appears-after-signature", full_page=False)

        staff = page(1280, nurse_key)
        staff.get_by_text("已发出的复核回复", exact=True).click()
        archived = staff.locator("#cadence-reply-" + old_reply)
        expect(archived).to_contain_text(message)
        archived.get_by_role("button", name="查看复核依据").click()
        evidence = archived.get_by_role("region", name="本次复核依据")
        expect(evidence.get_by_text("后续加入的近况", exact=False)).to_be_visible()
        expect(evidence.get_by_text(notes[2], exact=True)).to_be_visible()
        expect(evidence.get_by_text(notes[3], exact=True)).to_have_count(0)
        assert [item["id"] for item in scheduler.status(patient_token, visit)["replies"]] == [old_reply]

        mobile.bring_to_front()
        next_message = "合成后续回复，已核对第四天近况。"
        subsequent.get_by_label("如需回复患者，可写在这里").fill(next_message)
        with mobile.expect_response("**/cadence/action") as followed:
            subsequent.get_by_role("button", name="确认复核").click()
        assert followed.value.ok
        patient.bring_to_front()
        expect(replies.get_by_text(next_message, exact=True)).to_be_visible(timeout=8500)
        expect(replies.locator("#cadence-reply-history")).to_have_attribute("open", "")
        expect(replies.get_by_text(message, exact=True)).to_be_visible()
        expect(replies.get_by_text("你已确认看到", exact=False)).to_be_visible()


def test_handoff_reply_keeps_signed_evidence_and_patient_receipt_on_mobile(browser, cadence):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    doctor_id, original_key = store.issue_staff("合成签发医生", "doctor")
    next_doctor_id, next_key = store.issue_staff("合成接班医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成原值班护士", "nurse")
    next_nurse_id, next_nurse_key = store.issue_staff("合成接班护士", "nurse")
    _, ops_key = store.issue_staff("合成终端", "terminal")
    doctor, nurse, ops = store.login(original_key), store.login(nurse_key), store.login(ops_key)
    appointment = (local_day() + timedelta(days=3)).isoformat()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成历史患者", "instruction": "合成出院安排。",
        "provenance": "合成签署", "appointment": appointment, "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient_token = store.login(invite, role="patient")
    first_date = move(-10, 8).date()
    scheduler.sign(doctor, visit, {**fields, "starts": first_date.isoformat(), "ends": (first_date + timedelta(days=1)).isoformat()})
    move(-10, 10)
    first = store.record_checkin(patient_token, visit, 1, "worse", "触发前的合成原稿。", uuid4().hex)
    trigger_note = "触发时采用的合成更正。"
    captured = store.amend_checkin(patient_token, visit, first, "", "worse", trigger_note, uuid4().hex)
    move(-9, 10)
    second_note = "第二天的合成原话。"
    second = store.record_checkin(patient_token, visit, 1, "worse", second_note, uuid4().hex)
    sign_note = "签发时采用的合成更正。"
    sign_version = store.amend_checkin(patient_token, visit, first, captured, "same", sign_note, uuid4().hex)
    review = next(task for task in scheduler.status(doctor, visit)["tasks"] if task["kind"] == "trend")
    reply, message = uuid4().hex, "合成签发回复，请联系原随访科室。"
    scheduler.act(doctor, visit, review["id"], "reviewed", reply, message, review["basis"])
    at = scheduler.status(doctor, visit)["replies"][0]["at"]
    move(-8, 10)
    later_note = "签发后追加的合成更正。"
    latest = store.amend_checkin(patient_token, visit, first, sign_version, "unsure", later_note, uuid4().hex)
    store.act_on_amendment(nurse, visit, first, latest, "review", "")
    store.review_checkin(nurse, visit, second)
    def seed_confirmed_replies(start, end):
        with store.tx(write=True) as db:
            schedule, patient_id = db.execute(
                "SELECT c.id,v.patient_id FROM followup_cadences c JOIN visits v ON v.id=c.visit_id WHERE v.id=?", (visit,),
            ).fetchone()
            for number in range(start, end):
                task_id, entry_id = uuid4().hex, uuid4().hex
                date = (first_date + timedelta(days=number + 2)).isoformat()
                db.execute("INSERT INTO followup_cadence_tasks VALUES (?,?,?,'trend',?,'consecutive_worse',?,?,'reviewed')",
                           (task_id, schedule, visit, date, at, at))
                db.execute("INSERT INTO followup_cadence_actions VALUES (?,?,?,'reviewed',?,?)",
                           (entry_id, task_id, doctor_id, at, f"合成档案条目 {number + 1}"))
                db.execute("INSERT INTO followup_cadence_reply_receipts VALUES (?,?,?)", (entry_id, patient_id, at))

    seed_confirmed_replies(0, 13)
    move(0, 10)
    for role, recipient in (("doctor", next_doctor_id), ("nurse", next_nurse_id)):
        row = store.terminal_status(ops)["visits"][0]
        store.terminal_reassign(ops, visit, role, recipient, row[role + "_basis"], uuid4().hex)

    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 320, "height": 620}, locale="zh-CN") as mobile,
        browser.new_context(viewport={"width": 1280, "height": 900}) as desktop,
        browser.new_context(viewport={"width": 390, "height": 820}) as patient_context,
    ):
        errors = []

        def open_staff(context, key):
            page = context.new_page()
            page.on("pageerror", lambda problem: errors.append(str(problem)))
            page.goto(address + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(key)
            page.get_by_role("button", name="进入工作区").click()
            page.get_by_text("已发出的复核回复", exact=True).click()
            return page

        clinician = open_staff(mobile, next_key)
        staff_history = clinician.get_by_role("region", name="复核回复记录")
        authored = staff_history.locator("#cadence-reply-" + reply)
        expect(authored).to_contain_text("合成签发医生 · 医生回复")
        expect(authored).to_contain_text("已发出 · 待患者确认")
        expect(clinician.get_by_role("region", name="连续变化复核", exact=True)).to_have_count(0)
        expect(clinician.get_by_role("region", name="最近一次连续变化复核", exact=True)).to_be_visible()
        clinician.evaluate("""() => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (url.endsWith("/cadence/reply-evidence")) {
              window.fetch = realFetch;
              return new Response("{}", { status: 503 });
            }
            return realFetch(url, options);
          };
        }""")
        authored.get_by_role("button", name="查看复核依据").press("Enter")
        evidence = authored.get_by_role("region", name="本次复核依据")
        expect(evidence).to_be_focused()
        expect(evidence.get_by_role("status")).to_contain_text("复核依据暂时无法读取")
        expect(authored.get_by_text(message, exact=True)).to_be_visible()
        clinician.keyboard.press("Alt+Tab" if browser.browser_type.name == "webkit" else "Tab")
        expect(evidence.get_by_role("button", name="重新读取复核依据")).to_be_focused()
        clinician.keyboard.press("Enter")
        expect(evidence).to_be_focused()
        for note in (trigger_note, sign_note, later_note, second_note):
            expect(evidence.get_by_text(note, exact=True)).to_be_visible()
        expect(evidence.get_by_text("签发时沿用触发版本。")).to_be_visible()
        expect(evidence.get_by_text("触发前的合成原稿。")).to_have_count(0)
        assert clinician.evaluate("document.documentElement.scrollWidth <= innerWidth")
        capture(clinician, "doctor-handoff-signed-evidence", full_page=False)

        successor_nurse = open_staff(desktop, next_nurse_key)
        nurse_history = successor_nurse.get_by_role("region", name="复核回复记录")
        nurse_history.get_by_role("button", name="浏览全部复核回复").click()
        expect(nurse_history.get_by_text("合成档案条目 13", exact=True)).to_be_visible()
        expect(nurse_history.get_by_text(message, exact=True)).to_have_count(0)
        successor_nurse.evaluate("""() => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (url.endsWith("/cadence/reply-history")) {
              window.fetch = realFetch;
              throw new TypeError("synthetic reply archive disconnect");
            }
            return realFetch(url, options);
          };
        }""")
        nurse_history.get_by_role("button", name="加载更早的回复").click()
        expect(successor_nurse.locator("#staff-archive-more-status")).to_be_focused()
        expect(nurse_history.get_by_text("合成档案条目 13", exact=True)).to_be_visible()
        successor_nurse.get_by_role("button", name="加载更早的回复").click()
        older = nurse_history.locator("#cadence-reply-" + reply)
        expect(older.get_by_text(message, exact=True)).to_be_visible()
        expect(older).to_contain_text("已发出 · 待患者确认")
        older.get_by_role("button", name="查看复核依据").click()
        nurse_evidence = older.get_by_role("region", name="本次复核依据")
        expect(nurse_evidence.get_by_text(later_note, exact=True)).to_be_visible()
        expect(nurse_history.get_by_role("article")).to_have_count(14)

        patient = patient_context.new_page()
        patient.goto(address + "/preparation#invite=" + invite)
        received = patient.get_by_role("region", name="医生的随访回复").locator("#cadence-reply-" + reply)
        expect(received.get_by_text(message, exact=True)).to_be_visible()
        expect(patient.get_by_role("button", name="查看复核依据")).to_have_count(0)
        expect(received.get_by_role("button", name="我已看到")).to_be_enabled()
        received.get_by_role("button", name="我已看到").click()
        expect(received).to_contain_text("你已确认看到")
        clinician.bring_to_front()
        expect(authored).to_contain_text("患者已确认看到", timeout=8500)
        expect(evidence).to_be_focused()
        expect(evidence.get_by_text(sign_note, exact=True)).to_be_visible()

        successor_nurse.bring_to_front()
        expect(older).to_contain_text("患者已确认看到", timeout=8500)
        successor_nurse.evaluate("""reply => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            const response = await realFetch(url, options);
            if (url.endsWith("/cadence") && !options?.method && response.ok) {
              const state = await response.clone().json();
              if (!state.replies.some(item => item.id === reply)) {
                window.fetch = realFetch;
                document.documentElement.dataset.syntheticReplyLeftWindow = "true";
              }
            }
            return response;
          };
        }""", reply)
        seed_confirmed_replies(13, 25)
        expect(successor_nurse.locator("html")).to_have_attribute("data-synthetic-reply-left-window", "true", timeout=8500)
        successor_nurse.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        expect(older).to_contain_text("患者已确认看到")
        expect(nurse_evidence).to_be_focused()
        capture(successor_nurse, "nurse-older-signed-reply-evidence", full_page=False)
        assert not errors


@pytest.mark.parametrize("with_speech", [False, True])
def test_mobile_reply_preview_keeps_appointment_reachable_and_reveals_full_signed_text(browser, cadence, with_speech):
    from uuid import uuid4

    from continucare_v2.pilot_cadence import stamp

    fields, move, scheduler = cadence
    store = scheduler.store
    now = move(0, 10, tick=False)
    doctor, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse, nurse_key = store.issue_staff("合成护士", "nurse")
    token = store.login(doctor_key)
    day = now.date()
    end = (day + timedelta(days=2)).isoformat()
    visit = store.publish(token, {"kind": "check-appointment", "label": "合成患者",
                                  "instruction": "携带合成记录。", "provenance": "合成签署",
                                  "appointment": end, "contact": "010-55550123"}, uuid4().hex, nurse=nurse)["id"]
    invite = store.release_invitation(store.login(nurse_key), visit, 1, uuid4().hex)
    day_text = day.isoformat()
    scheduler.sign(token, visit, {**fields, "ends": end})
    at = stamp(now)
    message = "合成医生署名回复。\n" + "这是合成文本，用于核对长回复在手机上的阅读和确认。" * 28 + "完整回复的最后一句。"
    task, reply = uuid4().hex, uuid4().hex
    with store.tx(write=True) as db:
        schedule = db.execute("SELECT id FROM followup_cadences WHERE visit_id=?", (visit,)).fetchone()[0]
        db.execute(
            """INSERT INTO followup_cadence_tasks VALUES (?,?,?,'trend',?,'consecutive_worse',?,?,'reviewed')""",
            (task, schedule, visit, day_text, at, at),
        )
        db.execute("INSERT INTO followup_cadence_actions VALUES (?,?,?,'reviewed',?,?)", (reply, task, doctor, at, message))
    with voice_browser_server(store.path, None) as address, browser.new_context(viewport={"width": 320, "height": 820}) as phone:
        page = phone.new_page()
        if with_speech:
            page.add_init_script("""(() => {
              const engine = new EventTarget();
              const voices = [
                {name: "remote-mandarin", lang: "zh-CN", localService: false},
                {name: "local-cantonese", lang: "zh-HK", localService: true},
              ];
              engine.getVoices = () => voices;
              engine.speak = utterance => {
                window.syntheticRead = {text: utterance.text, voice: utterance.voice.name};
                window.syntheticSpeaking = true;
              };
              engine.cancel = () => { window.syntheticSpeaking = false; };
              Object.defineProperty(window, "speechSynthesis", {value: engine});
              window.SpeechSynthesisUtterance = class {
                constructor(text) { this.text = text; }
              };
              window.addSyntheticMandarinVoice = () => {
                voices.push({name: "local-mandarin", lang: "zh-Hans-CN", localService: true});
                engine.dispatchEvent(new Event("voiceschanged"));
              };
            })();""")
        page.goto(address + "/preparation#invite=" + invite)
        section = page.get_by_role("region", name="医生的随访回复")
        disclosure = section.get_by_text("阅读完整回复", exact=True)
        expect(disclosure).to_be_in_viewport()
        expect(page.get_by_role("heading", name="本次复诊")).to_be_in_viewport()
        expect(section.get_by_role("button", name="我已看到")).to_have_count(0)
        expect(section.get_by_text(message, exact=True)).to_be_hidden()
        disclosure.focus()
        page.keyboard.press("Enter")
        full_reply = section.get_by_text(message, exact=True)
        expect(full_reply).to_be_visible()
        expect(section.get_by_text("合成医生 · 医生回复", exact=True)).to_be_visible()
        assert full_reply.evaluate("""node => parseFloat(getComputedStyle(node).fontSize) /
            parseFloat(getComputedStyle(document.documentElement).fontSize) >= 1.25""")
        page.evaluate("document.documentElement.style.fontSize = '200%'")
        assert full_reply.evaluate("""node => getComputedStyle(node).fontSize === '40px'
            && node.scrollWidth <= node.clientWidth && document.documentElement.scrollWidth === innerWidth""")
        expect(full_reply).to_contain_text("完整回复的最后一句。")
        capture(page, "patient-large-type-signed-reply-200-percent", full_page=False)
        page.evaluate("document.documentElement.style.removeProperty('font-size')")
        if with_speech:
            read = section.get_by_role("button", name="本机朗读", exact=True)
            expect(read).to_have_count(0)
            expect(full_reply).to_be_visible()
            page.evaluate("window.addSyntheticMandarinVoice()")
            expect(read).to_be_visible()
            assert read.bounding_box()["height"] >= 44
            writes = []
            page.on("request", lambda sent: writes.append(sent.url) if sent.method == "POST" else None)
            read.click()
            assert page.evaluate("window.syntheticRead") == {"text": message, "voice": "local-mandarin"}
            expect(section.get_by_role("button", name="停止朗读", exact=True)).to_be_visible()
            capture(page, "patient-starts-reading-signed-text-with-local-voice", full_page=False)
            page.evaluate("window.dispatchEvent(new Event('blur'))")
            expect(read).to_be_visible()
            assert not page.evaluate("window.syntheticSpeaking") and not writes
            assert not scheduler.status(token, visit)["replies"][0]["seen_at"]
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill("这条是刚出现的新变化。")
        section.get_by_role("link", name="查看随访科室联系方式", exact=True).click()
        contact = page.locator("#followup-contact")
        expect(contact).to_be_focused()
        expect(contact.get_by_role("link", name="现在拨打", exact=True)).to_have_attribute("href", "tel:01055550123")
        section.get_by_role("link", name="报个新近况", exact=True).click()
        expect(page.locator("#checkin-title")).to_be_focused()
        expect(draft).to_have_value("这条是刚出现的新变化。")
        assert not store.checkins(store.login(invite, role="patient"), visit)["entries"]
        assert not scheduler.status(token, visit)["replies"][0]["seen_at"]
        section.get_by_role("button", name="我已看到").click()
        expect(section.get_by_text("你已确认看到", exact=False)).to_be_visible()
        expect(section.get_by_role("article")).to_be_focused()
        expect(section.get_by_text(message, exact=True)).to_be_visible()


@pytest.mark.parametrize("viewport_kind", ["layout", "visual"])
def test_patient_can_keep_writing_when_two_replies_arrive_above_an_open_keyboard(browser, cadence, viewport_kind):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成小屏患者", "instruction": "合成出院说明。",
        "provenance": "合成签署", "contact": "科室电话见出院小结",
        "appointment": (day + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    checkin = store.record_checkin(patient, visit, 1, "same", "合成已保存近况。", uuid4().hex)
    store.refer_checkin(nurse, visit, checkin)
    store.advance(patient, visit, 1, 0, uuid4().hex, "ask", "合成留言请核对。")
    note_reply = "合成护士对原留言的回复。"
    report_reply = "合成医生对已保存近况的回复。"
    draft = "合成未提交近况。如果键盘打开，新的回复仍不应遮住正在编辑的文字。" * 12
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 820}, has_touch=True) as context,
    ):
        page = context.new_page()
        if viewport_kind == "visual":
            page.add_init_script("""(() => {
              const view = window.visualViewport;
              const originalHeight = view.height;
              let height, top = 0;
              Object.defineProperties(view, {
                height: { get: () => height ?? originalHeight },
                offsetTop: { get: () => top },
              });
              window.setSyntheticVisibleHeight = (value, offset = 0) => {
                height = value;
                top = offset;
                view.dispatchEvent(new Event("resize"));
              };
            })()""")
        page.goto(address + "/preparation#invite=" + invite)
        editor = page.get_by_label("想告诉护士的变化", exact=True)
        editor.fill(draft)
        if viewport_kind == "layout":
            page.set_viewport_size({"width": 320, "height": 300})
        editor.evaluate("""node => {
          node.setSelectionRange(7, 13);
          window.originalNearStatusEditor = node;
          window.scrollBy(0, node.getBoundingClientRect().top - 30);
        }""")
        if viewport_kind == "visual":
            editor.evaluate("node => window.setSyntheticVisibleHeight(300, node.getBoundingClientRect().top - 30)")
            assert page.evaluate("innerHeight") == 820
        assert editor.evaluate("""node => {
          const box = node.getBoundingClientRect();
          return document.elementFromPoint(box.left + 25, box.top + 10) === node;
        }""")
        store.advance(nurse, visit, 1, 1, uuid4().hex, "answer", note_reply)
        store.reply_checkin(doctor, visit, checkin, report_reply)
        note_notice = page.get_by_role("button", name="查看留言回复", exact=True)
        report_notice = page.get_by_role("button", name="查看近况回复", exact=True)
        expect(note_notice).to_be_visible(timeout=8500)
        expect(report_notice).to_be_visible()
        expect(editor).to_be_focused()
        expect(editor).to_have_value(draft)
        hit = editor.evaluate("""node => {
          const box = node.getBoundingClientRect();
          const y = box.top + 10;
          const owner = document.elementFromPoint(box.left + 25, y);
          const notices = document.querySelector(".patient-followup-notices");
          return {same: node === window.originalNearStatusEditor, start: node.selectionStart, end: node.selectionEnd,
            bounded: y > visualViewport.offsetTop && y < visualViewport.offsetTop + visualViewport.height,
            editable: owner === node, owner: owner?.tagName, y,
            visual: visualViewport.height, width: innerWidth, notices: getComputedStyle(notices).position,
            compact: document.querySelector("#workspace").hasAttribute("data-compact-viewport")};
        }""")
        assert hit["same"] and (hit["start"], hit["end"]) == (7, 13), hit
        assert hit["bounded"] and hit["editable"] and hit["notices"] == "static", hit
        capture(page, "patient-keeps-editing-with-two-replies-" + viewport_kind, full_page=False)
        page.locator("#checkin-title").focus()
        if viewport_kind == "layout":
            page.set_viewport_size({"width": 320, "height": 820})
        else:
            page.evaluate("window.setSyntheticVisibleHeight(null)")
        expect(note_notice).to_be_in_viewport()
        expect(report_notice).to_be_in_viewport()
        with page.expect_response("**/question-answer-open") as opened_note:
            note_notice.press("Enter")
        assert opened_note.value.ok
        expect(page.locator("#question-latest-reply")).to_contain_text(note_reply)
        with page.expect_response("**/checkins/reply-open") as opened_report:
            report_notice.press("Enter")
        assert opened_report.value.ok and opened_report.value.request.post_data_json["checkin"] == checkin
        expect(page.locator("#report-reply-" + checkin)).to_contain_text(report_reply)
        expect(editor).to_have_value(draft)
        assert len(store.checkins(patient, visit)["entries"]) == 1


def test_notification_entry_reauthorizes_shared_browser_without_focusing_an_old_patient(tmp_path, browser):
    from uuid import uuid4

    database = tmp_path / "reminder-identity.sqlite"
    store = PilotStore(database)
    _, key = store.coordinator("合成协调员")
    token = store.login(key)
    fields = {"kind": "check-appointment", "provenance": "合成签署", "instruction": "带上合成记录。",
              "appointment": (local_day() + timedelta(days=2)).isoformat(), "contact": "010-55550123"}
    a = store.publish(token, {**fields, "label": "合成患者甲"}, uuid4().hex)
    b = store.publish(token, {**fields, "label": "合成患者乙"}, uuid4().hex)
    with live_url(database, "--pilot") as address, browser.new_context() as shared:
        old = shared.new_page()
        old.goto(address + "/preparation#invite=" + a["access_code"])
        expect(old.get_by_role("heading", name="合成患者甲", exact=True)).to_be_visible()
        current = shared.new_page()
        current.goto(address + "/preparation#invite=" + b["access_code"])
        expect(current.get_by_role("heading", name="合成患者乙", exact=True)).to_be_visible()
        fresh = shared.new_page()
        fresh.goto(address + "/preparation?entry=check-in&visit=" + a["id"])
        expect(fresh).to_have_url(address + "/preparation")
        expect(fresh.get_by_role("heading", name="合成患者乙", exact=True)).to_be_focused()
        expect(fresh.get_by_text("合成患者甲", exact=False)).to_have_count(0)
        assert fresh.request.get(address + "/api/visits/" + a["id"]).status == 404


def test_delayed_reminder_focuses_reception_during_nurse_handoff(browser, cadence):
    from uuid import uuid4

    signed, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成原护士", "nurse")
    successor, _ = store.issue_staff("合成接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    doctor, nurse, terminal = map(store.login, (doctor_key, nurse_key, terminal_key))
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成提醒接班患者", "instruction": "合成安排。",
        "provenance": "合成签署", "appointment": (first + timedelta(days=4)).isoformat(),
        "contact": "010-55550123，工作日 9–17 点",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, signed)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    with voice_browser_server(store.path, None) as address, browser.new_context(viewport={"width": 320, "height": 640}) as phone:
        patient = phone.new_page()
        patient.goto(address + "/preparation#invite=" + invite)
        expect(patient.get_by_role("heading", name="今天的随访签到")).to_be_visible()
        target = address + "/preparation?entry=check-in"
        move(0, 9)
        store.terminal_revoke(terminal, nurse_id)
        patient.goto(target)
        blocked = patient.locator("#cadence-reception-status")
        expect(blocked).to_be_focused()
        expect(blocked).to_contain_text("签到暂不能提交")
        expect(blocked).to_be_in_viewport()
        expect(patient.locator("#cadence-reception-phone")).to_be_in_viewport()
        submit = patient.get_by_role("button", name="确认签到", exact=True)
        expect(submit).to_be_disabled()
        instructions = patient.get_by_text("选一下和上次比的变化就能签到。", exact=False)
        expect(instructions).to_be_hidden()
        capture(patient, "reminder-starts-at-blocked-reception", full_page=False)

        owner = next(item for item in store.terminal_status(terminal)["visits"] if item["id"] == visit)
        store.terminal_reassign(terminal, visit, "nurse", successor, owner["nurse_basis"], uuid4().hex)
        patient.goto(target)
        expect(patient.get_by_role("heading", name="今天怎么样？")).to_be_focused()
        expect(submit).to_be_enabled()
        expect(instructions).to_be_visible()
        patient.get_by_label("选择今天的变化").select_option("same")
        submit.click()
        expect(patient.get_by_role("heading", name="今天已记录")).to_be_visible()
        patient.goto(target)
        expect(patient.get_by_role("heading", name="今天已记录")).to_be_focused()
        expect(submit).to_have_count(0)


def test_ended_plan_keeps_owned_work_and_patient_contact_in_all_three_roles(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "ended-work.sqlite")
    _, doctor_key = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成负责护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    fields = {"kind": "check-appointment", "instruction": "合成复诊安排。", "provenance": "合成签署",
              "contact": "010-55550123，工作日 9–17 点", "appointment": (local_day() + timedelta(days=2)).isoformat()}

    def plan(label, *, invite=True):
        visit = store.publish(doctor, {**fields, "label": label}, uuid4().hex, nurse=nurse_id)["id"]
        code = store.release_invitation(nurse, visit, 1, uuid4().hex) if invite else None
        return visit, code

    first, first_invite = plan("合成撤下有待办")
    first_patient = store.login(first_invite, role="patient")
    referred_note = "原计划里已转医生的合成近况。"
    checkin = store.record_checkin(first_patient, first, 1, "same", referred_note, uuid4().hex)
    store.refer_checkin(nurse, first, checkin)
    store.record_checkin(first_patient, first, 1, "same", "撤下前尚未核对的合成近况。", uuid4().hex)
    question = "撤下前发给负责护士的合成留言。"
    store.advance(first_patient, first, 1, 0, uuid4().hex, "ask", question)

    second, second_invite = plan("合成在用有护士待办")
    store.record_checkin(store.login(second_invite, role="patient"), second, 1, "worse", "合成护士待核对。", uuid4().hex)
    quiet, _ = plan("合成撤下无待办", invite=False)
    store.withdraw(doctor, quiet, 1)
    plan("合成在用待邀请", invite=False)

    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 390, "height": 844}) as phone_context,
        browser.new_context(viewport={"width": 390, "height": 844}) as nurse_context,
        browser.new_context(viewport={"width": 1280, "height": 900}) as doctor_context,
    ):
        phone = phone_context.new_page()
        phone.goto(address + "/preparation#invite=" + first_invite)
        draft = phone.get_by_label("想告诉护士的变化")
        draft.fill("还没提交的合成草稿在当前页。")
        store.withdraw(doctor, first, 1)
        expect(phone.locator("#checkin-reception-status")).to_contain_text("本次随访已结束", timeout=8500)
        telephone = phone.locator("#followup-contact a[href='tel:01055550123']")
        expect(telephone).to_be_visible()
        expect(phone.get_by_text("原留言仍在等回复。", exact=True)).to_be_visible()
        expect(phone.get_by_role("button", name="提交近况")).to_be_disabled()
        expect(phone.get_by_role("heading", name="问随访助手")).to_have_count(0)
        expect(draft).to_have_value("还没提交的合成草稿在当前页。")
        expect(phone.get_by_text("合成复诊安排。", exact=True)).to_be_hidden()
        capture(phone, "ended-plan-patient-keeps-contact", full_page=False)

        def desk(context, credential):
            page = context.new_page()
            page.goto(address)
            page.get_by_label("访问码", exact=True).fill(credential)
            page.get_by_role("button", name="进入工作区").click()
            return page, page.get_by_role("region", name="患者队列")

        nurse_page, nurse_queue = desk(nurse_context, nurse_key)
        expect(nurse_queue.get_by_role("button").first).to_contain_text("合成在用有护士待办")
        nurse_row = nurse_queue.get_by_role("button", name="合成撤下有待办", exact=False)
        expect(nurse_row).to_contain_text("已撤下")
        expect(nurse_row).to_contain_text("待护士回复")
        expect(nurse_row).to_contain_text("1 条待核对")
        expect(nurse_page.locator(".team-metric").filter(has_text="待生成邀请").get_by_text("1", exact=True)).to_be_visible()
        expect(nurse_page.locator(".team-metric").filter(has_text="待护士回复").get_by_text("1", exact=True)).to_be_visible()
        capture(nurse_page, "ended-plan-nurse-queue", full_page=False)
        nurse_row.click()
        expect(nurse_page.locator("#question-history")).to_be_focused()
        expect(nurse_page.get_by_text(question, exact=True)).to_be_in_viewport()
        nurse_page.get_by_label("发给患者的回复").fill("负责护士已核对这条合成留言。")
        nurse_page.get_by_role("button", name="发送给患者").click()
        expect(nurse_page.get_by_text("负责护士已核对这条合成留言。", exact=True)).to_be_visible()

        doctor_page, doctor_queue = desk(doctor_context, doctor_key)
        doctor_row = doctor_queue.get_by_role("button", name="合成撤下有待办", exact=False)
        expect(doctor_queue.get_by_role("button").first).to_contain_text("合成撤下有待办")
        expect(doctor_row).to_contain_text("1 条近况待医生回复")
        expect(doctor_queue.get_by_role("button", name="合成在用有护士待办", exact=False)).not_to_contain_text("自报加重")
        doctor_row.click()
        record = doctor_page.locator("#checkin-" + checkin)
        expect(record).to_be_focused()
        expect(record.get_by_text(referred_note, exact=True)).to_be_in_viewport()
        record.get_by_label("写下给患者的近况回复").fill("负责医生已核对原计划中的合成近况。")
        record.get_by_role("button", name="回复这条近况").click()
        expect(record.get_by_text("医生已回复", exact=True)).to_be_visible()
        phone.bring_to_front()
        phone.get_by_role("button", name="查看近况回复").click(timeout=8500)
        expect(phone.locator("#report-reply-" + checkin)).to_contain_text("负责医生已核对原计划中的合成近况。")
        expect(telephone).to_be_visible()
        phone.get_by_role("button", name="更新计划", exact=True).click()
        expect(phone.get_by_role("link", name="查看近况记录")).to_be_visible()
        expect(draft).to_have_count(0)
        store.replace(doctor, first, 1, True, {**fields, "contact": "010-55550999，工作日 9–17 点", "instruction": "合成重新签署的安排。"})
        reissued = phone.locator("#cadence-reception-refresh")
        expect(reissued).to_have_text("打开最新随访安排", timeout=8500)
        expect(telephone).to_be_hidden()
        reissued.click()
        expect(phone.locator("#followup-contact a[href='tel:01055550999']")).to_be_visible()
        expect(phone.get_by_text("合成重新签署的安排。", exact=True)).to_be_visible()


@pytest.mark.parametrize("doctor_width", [390, 1280], ids=["phone", "web"])
def test_direct_report_conflict_preserves_doctor_draft_and_opens_exact_signed_reply(tmp_path, browser, doctor_width):
    from uuid import uuid4

    from test_voice import SyntheticVoice

    store = PilotStore(tmp_path / "direct-report.sqlite")
    _, doctor_key = store.issue_staff("合成负责医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成负责护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成近况患者", "instruction": "合成复诊计划。",
        "provenance": "合成签署", "contact": "010-55550123，工作日 9–17 点",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invitation, role="patient")
    note = "患者最初填写的是合成近况。"
    checkin = store.record_checkin(patient, visit, 1, "worse", note, uuid4().hex)
    voice = SyntheticVoice()
    surface = "phone" if doctor_width == 390 else "web"

    with (
        voice_browser_server(store.path, voice) as address,
        browser.new_context(viewport={"width": 390, "height": 844}) as nurse_context,
        browser.new_context(viewport={"width": doctor_width, "height": 844 if doctor_width == 390 else 900}) as doctor_context,
        browser.new_context(viewport={"width": 390, "height": 844}) as phone_context,
    ):
        doctor_context.add_init_script("(" + SYNTHETIC_MIC + ")()")

        def open_queue(context, code):
            page = context.new_page()
            page.goto(address)
            page.get_by_label("访问码", exact=True).fill(code)
            page.get_by_role("button", name="进入工作区").click()
            page.get_by_role("button", name="合成近况患者", exact=False).click()
            return page

        phone = phone_context.new_page()
        phone.goto(address + "/preparation#invite=" + invitation)
        expect(phone.get_by_text(note, exact=True)).to_be_visible()
        nurse_page = open_queue(nurse_context, nurse_key)
        nurse_record = nurse_page.locator("#checkin-" + checkin)
        expect(nurse_record).to_be_focused()
        first_text = "请按第一版合成更正核对。"
        first = store.amend_checkin(patient, visit, checkin, "", "same", first_text, uuid4().hex)
        with nurse_page.expect_response("**/checkins/refer") as stale:
            nurse_record.get_by_role("button", name="转交这条近况").click()
        assert stale.value.status == 409
        expect(nurse_record).to_be_focused()
        expect(nurse_record.get_by_text(first_text, exact=True)).to_be_in_viewport()
        expect(nurse_record.get_by_role("status")).to_contain_text("患者已更正")
        capture(nurse_page, "nurse-opens-latest-correction", full_page=False)
        nurse_record.get_by_role("button", name="转交这次更正").click()
        expect(nurse_record.get_by_text("更正待医生核对", exact=True)).to_be_visible()

        doctor_page = open_queue(doctor_context, doctor_key)
        doctor_page.bring_to_front()
        doctor_record = doctor_page.locator("#checkin-" + checkin)
        expect(doctor_record).to_be_focused()
        editor = doctor_record.get_by_label("写下给患者的更正回复")
        draft = "已核对合成情况，请使用随访电话。"
        editor.fill(draft)
        # The server still rejects stale replies if the background read cannot see the correction.
        doctor_page.evaluate("""() => {
          const fetchCurrent = window.fetch;
          window.fetch = (url, options) => {
            if (url.endsWith("/checkins") && !options.method) {
              return Promise.resolve(new Response("{}", {status: 503}));
            }
            if (url.endsWith("/checkins/amend/action")) window.fetch = fetchCurrent;
            return fetchCurrent(url, options);
          };
        }""")
        second_text = "请护士和医生看第二版合成更正。"
        second = store.amend_checkin(patient, visit, checkin, first, "unsure", second_text, uuid4().hex)
        send_reply = doctor_record.get_by_role("button", name="回复这次更正")
        with doctor_page.expect_response("**/checkins/amend/action") as blocked:
            send_reply.click()
        assert blocked.value.status == 409
        expect(doctor_record).to_be_focused()
        expect(doctor_record.get_by_text(second_text, exact=True)).to_be_in_viewport()
        expect(editor).to_have_value(draft)
        expect(send_reply).to_be_disabled()
        capture(doctor_page, "doctor-keeps-draft-across-correction-" + surface, full_page=False)
        reread = doctor_record.get_by_role("button", name="已核对更正，继续编辑回复")
        reread.click()
        expect(editor).to_be_focused()

        def record_reply(amendment):
            doctor_record.get_by_role("button", name="语音输入", exact=True).press("Enter")
            stop = doctor_record.get_by_role("button", name="停止并转写", exact=True)
            expect(stop).to_be_visible()
            with doctor_page.expect_response(lambda response: response.url.endswith("/voice/1/report-reply")
                                             and response.request.method == "POST") as spoken:
                stop.press("Enter")
            assert spoken.value.status == 200
            assert spoken.value.request.headers["x-voice-checkin"] == checkin
            assert spoken.value.request.headers["x-voice-amendment"] == amendment

        doctor_page.evaluate("""() => {
          const load = window.fetch;
          window.fetch = async (url, options) => {
            const response = await load(url, options);
            if (!url.endsWith("/voice/1/report-reply") || options?.method !== "POST") return response;
            window.fetch = load;
            return new Promise(resolve => {
              window.syntheticReleaseReportVoice = () => resolve(response);
              document.documentElement.dataset.reportVoiceHeld = "true";
            });
          };
        }""")
        transcript = doctor_record.get_by_label("核对转写文字")
        record_reply(second)
        expect(doctor_page.locator("html")).to_have_attribute("data-report-voice-held", "true")
        third_note = "合成转写成功回包晚到前的当前更正。"
        third = store.amend_checkin(patient, visit, checkin, second, "same", third_note, uuid4().hex)
        doctor_page.evaluate("window.syntheticReleaseReportVoice()")
        expect(doctor_record.get_by_text(third_note, exact=True)).to_be_visible()
        expect(transcript).to_have_count(0)
        expect(editor).to_have_value(draft)
        expect(send_reply).to_be_disabled()

        reread.click()
        record_reply(third)
        expect(transcript).to_have_value(voice.text)
        expect(editor).to_have_value(draft)
        transcript.fill("不会进入回复的合成转写。")
        fourth_note = "合成在核对转写文字时提交的更正。"
        fourth = store.amend_checkin(patient, visit, checkin, third, "same", fourth_note, uuid4().hex)
        insert = doctor_record.get_by_role("button", name="插入草稿", exact=True)
        insert.press("Enter")
        expect(doctor_record.get_by_text(fourth_note, exact=True)).to_be_visible()
        expect(transcript).to_have_count(0)
        expect(editor).to_have_value(draft)
        expect(send_reply).to_be_disabled()

        reread.click()
        editor.evaluate("node => node.setSelectionRange(node.value.length, node.value.length)")
        record_reply(fourth)
        expect(transcript).to_have_value(voice.text)
        expect(editor).to_have_value(draft)
        expect(send_reply).to_be_disabled()
        inserted = "请补充目前变化开始的时间。"
        transcript.fill(inserted)
        capture(doctor_page, "doctor-reviews-direct-reply-dictation-" + surface, full_page=False)
        doctor_page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            if (url.endsWith("/voice/1/report-reply") && options?.method !== "POST") {
              window.fetch = fetchNow;
              return new Response(JSON.stringify({error: "合成一次本地核对故障。"}), {status: 503});
            }
            return fetchNow(url, options);
          };
        }""")
        insert.press("Enter")
        expect(transcript).to_be_visible()
        expect(transcript).to_have_value(inserted)
        expect(editor).to_have_value(draft)
        expect(send_reply).to_be_disabled()
        retry_insert = doctor_record.get_by_role("button", name="重新核对并插入", exact=True)
        expect(retry_insert).to_be_focused()
        expect(doctor_record.get_by_text("转写已保留，可以重试。", exact=False)).to_be_visible()
        submitted = []
        doctor_page.on("request", lambda request: submitted.append(request.url) if request.method == "POST" else None)
        doctor_page.evaluate("""() => {
          const liveFetch = window.fetch;
          const timer = window.setTimeout;
          window.setTimeout = (fn, delay, ...args) => timer(fn, delay === 8000 ? 500 : delay, ...args);
          window.fetch = (url, options) => {
            if (!url.endsWith("/voice/1/report-reply") || options?.method === "POST") return liveFetch(url, options);
            window.fetch = liveFetch;
            return new Promise((resolve, reject) => {
              document.documentElement.dataset.voiceValidationHeld = "true";
              options.signal.addEventListener("abort", () => reject(options.signal.reason), {once: true});
            });
          };
        }""")
        retry_insert.press("Enter")
        expect(doctor_page.locator("html")).to_have_attribute("data-voice-validation-held", "true")
        expect(retry_insert).to_be_focused(timeout=2_500)
        expect(transcript).to_have_value(inserted)
        expect(editor).to_have_value(draft)
        assert not submitted
        retry_insert.press("Enter")
        expect(editor).to_have_value(draft + inserted)
        expect(editor).to_be_focused()
        assert not submitted
        doctor_page.evaluate("""() => {
          const load = window.fetch;
          window.fetch = async (url, options) => {
            const response = await load(url, options);
            if (!url.endsWith("/checkins/reply-draft")) return response;
            window.fetch = load;
            return new Promise(resolve => {
              window.syntheticReleaseReportDraft = () => resolve(response);
              document.documentElement.dataset.reportDraftHeld = "true";
            });
          };
        }""")
        start_draft = doctor_record.get_by_role("button", name="起草回复", exact=True)
        expect(doctor_record.locator("form > .followup-reply-draft")).to_have_count(1)
        with doctor_page.expect_response("**/checkins/reply-draft") as older_draft:
            start_draft.click()
        assert older_draft.value.ok
        expect(doctor_page.locator("html")).to_have_attribute("data-report-draft-held", "true")
        draft_update = "合成在拟稿返回前提交的更正。"
        fifth = store.amend_checkin(patient, visit, checkin, fourth, "same", draft_update, uuid4().hex)
        doctor_page.evaluate("window.syntheticReleaseReportDraft()")
        expect(doctor_record.get_by_text(draft_update, exact=True)).to_be_visible()
        suggestion = doctor_record.get_by_role("region", name="回复建议")
        expect(suggestion).to_have_count(0)
        expect(editor).to_have_value(draft + inserted)
        expect(send_reply).to_be_disabled()
        reread.click()
        start_draft.click()
        expect(suggestion.get_by_text("患者最新更正", exact=False)).to_be_visible()
        proposed = suggestion.locator("blockquote").inner_text()
        expect(editor).to_have_value(draft + inserted)
        capture(doctor_page, "doctor-direct-draft-verified-" + surface, full_page=False)
        suggestion.get_by_role("button", name="加入回复草稿").click()
        combined = draft + inserted + "\n\n" + proposed
        expect(editor).to_have_value(combined)
        expect(editor).to_be_focused()
        combined += "请按实际情况填写。"
        editor.fill(combined)
        assert not any(entry.get("reply") for entry in store.checkins(patient, visit)["entries"])
        with doctor_page.expect_response("**/checkins/amend/action") as signed:
            send_reply.click()
        assert signed.value.ok and signed.value.request.post_data_json["draft_basis"]
        expect(doctor_record.get_by_text("医生已回复更正", exact=True)).to_be_visible()

        latest = "医生发送后保存的合成近况。"
        final_correction = store.amend_checkin(patient, visit, checkin, fifth, "better", latest, uuid4().hex)
        phone.bring_to_front()
        notice = phone.get_by_role("button", name="查看近况回复")
        expect(notice).to_be_visible(timeout=8500)
        first_open = {"checkin": checkin, "amendment": fifth}
        if doctor_width == 390:
            phone.evaluate("""() => {
              const fetchNow = window.fetch;
              window.fetch = (url, options) => {
                if (!url.endsWith("/checkins/reply-open")) return fetchNow(url, options);
                const first = !window.syntheticAttemptedReportOpen;
                window.syntheticAttemptedReportOpen = JSON.parse(options.body);
                if (first) return Promise.resolve(new Response("{}", { status: 401 }));
                return Promise.reject(new TypeError("synthetic disconnected opening"));
              };
            }""")
            notice.press("Enter")
        else:
            with phone.expect_response("**/checkins/reply-open") as opened:
                notice.press("Enter")
            assert opened.value.json() == {"opened": True} and opened.value.request.post_data_json == first_open
        answer = phone.locator("#report-reply-" + checkin + "-" + fifth)
        expect(answer).to_be_focused()
        expect(answer).to_contain_text(combined)
        expect(answer).to_contain_text("合成负责医生")
        expect(phone.locator("#checkin-" + checkin).get_by_text(latest, exact=True)).to_be_visible()
        capture(phone, "patient-opens-exact-corrected-reply-after-" + surface, full_page=False)
        if doctor_width == 390:
            assert phone.evaluate("window.syntheticAttemptedReportOpen") == first_open
            marker = phone.evaluate("JSON.parse(sessionStorage.getItem('continu-patient-report-opens'))")
            assert marker == [{"actor": store.session_account(patient), "visit": visit, **first_open}]
            assert combined not in str(marker)
            with phone.expect_response("**/checkins/reply-open") as recovered:
                phone.reload()
            assert recovered.value.json() == {"opened": True} and recovered.value.request.post_data_json == first_open
        else:
            phone.reload()
        phone.wait_for_function("sessionStorage.getItem('continu-patient-report-opens') === null")
        expect(phone.locator("#checkin-" + checkin).get_by_text(latest, exact=True)).to_be_visible()
        expect(notice).to_have_count(0)
        expect(answer).to_contain_text(combined)
        store.act_on_amendment(nurse, visit, checkin, final_correction, "refer", "")
        store.act_on_amendment(doctor, visit, checkin, final_correction, "reply", combined)
        expect(notice).to_be_visible(timeout=8500)
        with phone.expect_response("**/checkins/reply-open") as latest_open:
            notice.press("Enter")
        assert latest_open.value.json() == {"opened": True}
        assert latest_open.value.request.post_data_json == {"checkin": checkin, "amendment": final_correction}
        next_answer = phone.locator("#report-reply-" + checkin + "-" + final_correction)
        expect(next_answer).to_be_focused()
        expect(next_answer).to_contain_text(combined)


def test_opening_report_in_another_tab_does_not_retarget_a_focused_button(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "report-open-focus.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成两条回复", "instruction": "合成复诊。",
        "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invitation, role="patient")
    first, latest = [store.record_checkin(patient, visit, 1, "same", f"合成近况 {number}。", uuid4().hex)
                     for number in range(2)]
    for checkin in (first, latest):
        store.refer_checkin(nurse, visit, checkin)
        store.reply_checkin(doctor, visit, checkin, "合成同文回复。")

    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}) as context,
    ):
        original = context.new_page()
        original.goto(address + "/preparation#invite=" + invitation)
        notice = original.get_by_role("button", name="查看近况回复", exact=True)
        expect(notice).to_be_visible()
        other = context.new_page()
        other.goto(address + "/preparation?visit=" + visit)
        other_notice = other.get_by_role("button", name="查看近况回复", exact=True)
        expect(other_notice).to_be_visible()
        original.bring_to_front()
        notice.focus()
        expect(notice).to_be_focused()
        with other.expect_response("**/checkins/reply-open") as opened:
            other_notice.press("Enter")
        assert opened.value.ok and opened.value.request.post_data_json["checkin"] == latest
        original.bring_to_front()
        expect(original.locator("#patient-report-reply-notice")).to_have_attribute(
            "data-reply", "report-reply-" + first, timeout=11000,
        )
        expect(original.locator("#checkin-title")).to_be_focused()
        original.keyboard.press("Enter")
        expect(notice).to_be_visible()
        with original.expect_response("**/checkins/reply-open") as opened_first:
            notice.press("Enter")
        assert opened_first.value.ok and opened_first.value.request.post_data_json["checkin"] == first
        expect(original.locator("#report-reply-" + first)).to_be_focused()


@pytest.mark.parametrize("interrupt", [False, True], ids=["automatic-read", "read-retry"])
def test_open_clinical_case_sees_the_first_checkin_and_referral(browser, cadence, interrupt):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成接诊医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成接诊护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成即时近况患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": (first + timedelta(days=4)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}) as phone_context,
        browser.new_context(viewport={"width": 390, "height": 844}) as nurse_context,
        browser.new_context(viewport={"width": 1280, "height": 844}) as doctor_context,
    ):
        def open_case(context, key):
            page = context.new_page()
            page.goto(address + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(key)
            page.get_by_role("button", name="进入工作区").click()
            expect(page.locator("#checkin-entries")).to_contain_text("这里会显示患者主动提交的近况。")
            return page

        nurse_page = open_case(nurse_context, nurse_key)
        doctor_page = open_case(doctor_context, doctor_key)
        phone = phone_context.new_page()
        phone.goto(address + "/preparation#invite=" + invite)
        expect(phone.get_by_role("heading", name="合成即时近况患者", exact=True)).to_be_visible()
        move(0, 10)
        if interrupt:
            nurse_page.evaluate("""() => {
              const real = window.fetch;
              window.fetch = (url, options) => {
                if (url.endsWith("/checkins") && !options?.method) {
                  window.fetch = real;
                  return Promise.reject(new TypeError("synthetic late checkin read"));
                }
                return real(url, options);
              };
            }""")
        phone.bring_to_front()
        phone.get_by_role("link", name="填写今天的近况", exact=True).click(timeout=10000)
        note = "截止前上报的合成近况。"
        phone.get_by_label("和上次比怎么样？", exact=True).select_option("unsure")
        phone.get_by_label("想告诉护士的变化").fill(note)
        with phone.expect_response("**/cadence/report") as saved:
            phone.get_by_role("button", name="提交近况", exact=True).click()
        assert saved.value.status == 201
        checkin = saved.value.json()["id"]
        assert not scheduler.status(nurse, visit)["tasks"]
        nurse_page.bring_to_front()
        if interrupt:
            expect(nurse_page.get_by_text("最新近况暂时无法读取", exact=False)).to_be_visible(timeout=9500)
            nurse_page.get_by_role("button", name="重新读取近况", exact=True).click()
        nurse_item = nurse_page.locator("#checkin-" + checkin)
        expect(nurse_item.get_by_text(note, exact=True)).to_be_visible(timeout=9500)
        with nurse_page.expect_response("**/checkins/refer") as transferred:
            nurse_item.get_by_role("button", name="转交这条近况", exact=True).click()
        assert transferred.value.ok and transferred.value.request.post_data_json["checkin"] == checkin
        capture(nurse_page, "nurse-receives-first-checkin-" + ("retry" if interrupt else "auto"), full_page=False)
        doctor_page.bring_to_front()
        doctor_item = doctor_page.locator("#checkin-" + checkin)
        reply = doctor_item.get_by_label("写下给患者的近况回复", exact=True)
        expect(reply).to_be_visible(timeout=9500)
        draft = "合成医生回复草稿。"
        reply.fill(draft)
        reply.evaluate("node => node.setSelectionRange(2, 6)")
        changed = "同一条近况的合成更正。"
        store.amend_checkin(patient, visit, checkin, "", "better", changed, uuid4().hex)
        reread = doctor_item.get_by_role("button", name="查看最新近况", exact=True)
        expect(reread).to_be_visible(timeout=9500)
        expect(reply).to_be_focused()
        expect(reply).to_have_value(draft)
        assert reply.evaluate("node => node.selectionStart === 2 && node.selectionEnd === 6")
        reread.click()
        expect(doctor_item.get_by_text(changed, exact=True)).to_be_visible()
        updated_reply = doctor_item.get_by_label("写下给患者的更正回复", exact=True)
        expect(updated_reply).to_have_value(draft)
        expect(doctor_item.get_by_role("button", name="回复这次更正", exact=True)).to_be_disabled()
        capture(doctor_page, "doctor-reviews-new-correction", full_page=False)
        history = doctor_item.locator("details[id^='amendment-history-']")
        history.get_by_text("查看原始提交和更正历史", exact=True).click()
        doctor_page.locator("#checkin-title").focus()
        updated_again = "阅读原始提交时送达的另一条合成更正。"
        current = store.checkins(patient, visit)["entries"][0]["amendment_id"]
        store.amend_checkin(patient, visit, checkin, current, "same", updated_again, uuid4().hex)
        expect(doctor_item.get_by_text(updated_again, exact=True)).to_be_visible(timeout=9500)
        expect(history).to_have_attribute("open", "")
        expect(history.get_by_text(note, exact=True)).to_be_visible()


@pytest.mark.parametrize("outcome", [
    "saved", "same-text-from-other-tab", "not-delivered", "access-blocked", "reload-saved", "reload-pending",
])
def test_direct_report_reply_checks_the_original_submission_after_disconnect(tmp_path, browser, outcome):
    from uuid import uuid4

    store = PilotStore(tmp_path / "report-receipt.sqlite")
    _, doctor_key = store.issue_staff("合成回执医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成回执护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成回执患者", "instruction": "合成复诊安排。",
        "provenance": "合成签署", "contact": "010-55550123，工作日 9–17 点",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invitation, role="patient")
    checkin = store.record_checkin(patient, visit, 1, "same", "合成上报供测试。", uuid4().hex)
    store.refer_checkin(nurse, visit, checkin)
    text = "已收到近况，请补充发生时间。"
    received = outcome in {"saved", "reload-saved"}

    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 390, "height": 844}) as clinic,
        browser.new_context(viewport={"width": 390, "height": 844}) as patient_context,
    ):
        page = clinic.new_page()
        page.goto(address)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区").click()
        page.get_by_role("button", name="合成回执患者", exact=False).click()
        report = page.locator("#checkin-" + checkin)
        editor = report.get_by_label("写下给患者的近况回复")
        editor.fill(text)
        page.evaluate("""outcome => {
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            if (!url.endsWith("/checkins/reply") || options?.method !== "POST") return fetchNow(url, options);
            window.fetch = fetchNow;
            window.syntheticReplyPayload = JSON.parse(options.body);
            if (outcome === "saved" || outcome === "reload-saved") {
              const response = await fetchNow(url, options);
              document.documentElement.dataset.syntheticReplyDispatched = String(response.ok);
            } else {
              document.documentElement.dataset.syntheticReplyDispatched = "false";
            }
            if (outcome === "access-blocked") {
              return new Response(JSON.stringify({ error: "此操作必须在工作区内发起。" }), { status: 403 });
            }
            throw new TypeError("synthetic missing reply receipt");
          };
        }""", outcome)
        report.get_by_role("button", name="回复这条近况").click()
        expect(page.locator("html")).to_have_attribute("data-synthetic-reply-dispatched", str(received).lower())
        assert store.checkins(patient, visit)["entries"][0]["reply"] == (text if received else None)
        receipt = page.get_by_role("region", name="医生近况回复回执")
        expect(receipt).to_contain_text("回复发送结果待核对")
        expect(receipt).to_be_focused()
        expect(editor).to_have_count(0)
        capture(page, "direct-reply-" + outcome, full_page=False)
        if outcome.startswith("reload-"):
            previous = page.evaluate("window.syntheticReplyPayload")
            marker = page.evaluate("JSON.parse(sessionStorage.getItem('continu-doctor-reply-receipts'))")
            assert {key for key in marker[0]} == {"actor", "visit", "requestId", "checkin", "amendment"}
            assert marker[0]["requestId"] == previous["request_id"] and marker[0]["checkin"] == checkin
            assert text not in str(marker)
            page.wait_for_url(address + "/preparation?visit=" + visit)
            writes = []
            page.on("request", lambda req: writes.append(req.url) if req.url.endswith("/checkins/reply") else None)
            if received and os.environ.get("CONTINUCARE_V2_BROWSER_ENGINE") != "webkit":
                page.evaluate("navigator.serviceWorker.ready.then(() => true)")
                expect(page.locator("html")).to_be_visible()
                page.wait_for_function("() => navigator.serviceWorker.controller !== null")
                clinic.set_offline(True)
                page.reload()
                reconnect = page.get_by_role("link", name="重新打开随访页")
                expect(reconnect).to_have_attribute("href", "/preparation?visit=" + visit)
                clinic.set_offline(False)
                with page.expect_response("**/checkins/reply-receipt") as checked:
                    reconnect.click()
            else:
                with page.expect_response("**/checkins/reply-receipt") as checked:
                    page.reload()
            assert checked.value.ok and checked.value.request.post_data_json == {"request_id": previous["request_id"]}
            assert not writes
            if received:
                expect(page.locator("#report-reply-" + checkin)).to_be_focused()
                assert page.evaluate("sessionStorage.getItem('continu-doctor-reply-receipts')") is None
            else:
                expect(receipt).to_contain_text("暂未查到本次提交")
                expect(receipt).to_contain_text("页面刷新前的回复原文已清除。")
                expect(receipt.get_by_text("查看本次回复原文")).to_have_count(0)
                expect(receipt.get_by_role("button", name="重试原回复")).to_have_count(0)
                with page.expect_response("**/checkins/reply-receipt") as closed:
                    receipt.get_by_role("button", name="结束旧提交并重新写").click()
                assert closed.value.json() == {"saved": False, "closed": True}
                expect(editor).to_be_focused()
                expect(editor).to_have_value("")
                assert page.evaluate("sessionStorage.getItem('continu-doctor-reply-receipts')") is None
                late = page.request.post(address + f"/api/visits/{visit}/checkins/reply",
                                         data=previous, headers={"Origin": address})
                assert late.status == 409 and "提交已结束" in late.text()
                assert store.checkins(patient, visit)["entries"][0]["reply"] is None
            return
        if outcome == "access-blocked":
            expect(receipt.get_by_text("查看本次回复原文", exact=True)).to_have_count(0)
            expect(receipt.get_by_role("button", name="重试原回复")).to_have_count(0)
            expect(receipt.get_by_role("button", name="核对本次回复")).to_be_enabled()

        if received:
            store.amend_checkin(patient, visit, checkin, "", "better", "合成后续更正。", uuid4().hex)
            phone = patient_context.new_page()
            phone.goto(address + "/preparation#invite=" + invitation)
            phone.get_by_role("button", name="查看近况回复").click()
            expect(phone.locator("#report-reply-" + checkin)).to_contain_text(text)
            page.bring_to_front()
        elif outcome == "same-text-from-other-tab":
            other = clinic.new_page()
            other.goto(address)
            other.get_by_role("button", name="合成回执患者", exact=False).click()
            other.get_by_label("写下给患者的近况回复").fill(text)
            with other.expect_response("**/checkins/reply") as sent:
                other.get_by_role("button", name="回复这条近况").click()
            assert sent.value.ok
            page.bring_to_front()

        if received:
            page.evaluate("""() => {
              const fetchNow = window.fetch;
              window.fetch = async (url, options) => {
                if (!url.endsWith("/checkins") || options?.method) return fetchNow(url, options);
                window.fetch = fetchNow;
                throw new TypeError("synthetic reply read disconnect");
              };
            }""")
        receipt.get_by_role("button", name="核对本次回复").click()
        if received:
            expect(receipt).to_contain_text("这次回复已保存")
            expect(receipt.get_by_role("button", name="重试原回复")).to_have_count(0)
            expect(report.locator("[data-checkin-stage]")).to_be_hidden()
            expect(receipt.get_by_role("button", name="重新读取近况")).to_be_enabled()
            capture(page, "direct-reply-saved-but-read-disconnected", full_page=False)
            receipt.get_by_role("button", name="重新读取近况").click()
            expect(page.locator("#report-reply-" + checkin)).to_be_focused()
            expect(page.get_by_text("合成后续更正。", exact=True)).to_be_visible()
        else:
            expect(receipt).to_contain_text("暂未查到本次提交")
            expect(receipt.get_by_text("这次回复已保存")).to_have_count(0)
            retry = receipt.get_by_role("button", name="重试原回复")
            if outcome in {"not-delivered", "access-blocked"}:
                original = page.evaluate("window.syntheticReplyPayload")
                with page.expect_response("**/checkins/reply") as repeated:
                    retry.click()
                assert repeated.value.request.post_data_json == original
                assert repeated.value.ok
                signed = page.locator("#report-reply-" + checkin)
                expect(signed).to_be_focused()
                expect(signed).to_contain_text(text)
            else:
                expect(retry).to_have_count(0)


def test_case_reopen_closes_old_detail_if_handoff_wins_after_the_roster_read(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "reopen-handoff.sqlite")
    _, doctor_key = store.issue_staff("合成当前医生", "doctor")
    replacement, _ = store.issue_staff("合成接班医生", "doctor")
    nurse, nurse_key = store.issue_staff("合成护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    doctor = store.login(doctor_key)
    terminal = store.login(terminal_key)
    plan = {
        "kind": "check-appointment", "label": "合成交接患者", "instruction": "合成签署安排。",
        "provenance": "合成签发", "contact": "010-55550123，工作日",
        "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }
    visit = store.publish(doctor, plan, uuid4().hex, nurse=nurse)["id"]
    sibling = store.publish(doctor, {**plan, "label": "仍由本医生负责的合成患者"}, uuid4().hex, nurse=nurse)["id"]
    nurse_token = store.login(nurse_key)
    invitation = store.release_invitation(nurse_token, sibling, 1, uuid4().hex)
    patient = store.login(invitation, role="patient")
    checkin = store.record_checkin(patient, sibling, 1, "same", "另一病例的合成近况。", uuid4().hex)
    store.refer_checkin(nurse_token, sibling, checkin)
    with live_url(store.path, "--pilot") as address, browser.new_context(viewport={"width": 390, "height": 844}) as phone:
        page = phone.new_page()
        page.goto(address)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区").click()
        other = page.get_by_role("button", name="仍由本医生负责的合成患者", exact=False)
        other.click()
        editor = page.get_by_label("写下给患者的近况回复")
        editor.fill("另一病例的合成回复。")
        page.evaluate("""() => {
          const original = window.fetch;
          window.fetch = async (url, options) => {
            if (!url.endsWith("/checkins/reply")) return original(url, options);
            window.fetch = original;
            throw new TypeError("synthetic write disconnect");
          };
        }""")
        page.get_by_role("button", name="回复这条近况").click()
        receipt = page.get_by_role("region", name="医生近况回复回执")
        expect(receipt).to_contain_text("回复发送结果待核对")
        page.get_by_role("button", name="返回计划列表").click()
        page.get_by_role("button", name="合成交接患者", exact=False).click()
        page.wait_for_url(address + "/preparation?visit=" + visit)
        expect(page.get_by_role("heading", name="合成交接患者")).to_be_visible()
        page.evaluate("""() => {
          const before = window.fetch;
          window.fetch = async (url, options) => {
            const response = await before(url, options);
            if (url !== "/api/visits" || options?.method) return response;
            window.fetch = before;
            return new Promise(resolve => {
              window.completeSyntheticRoster = () => resolve(response);
              document.documentElement.dataset.syntheticRoster = "held";
            });
          };
          window.dispatchEvent(new PopStateEvent("popstate"));
        }""")
        expect(page.locator("html")).to_have_attribute("data-synthetic-roster", "held")
        assignment = next(entry["doctor_basis"] for entry in store.terminal_status(terminal)["visits"] if entry["id"] == visit)
        store.terminal_reassign(terminal, visit, "doctor", replacement, assignment, uuid4().hex)
        with page.expect_response(lambda response: response.url.endswith("/api/visits/" + visit)) as loaded:
            page.evaluate("window.completeSyntheticRoster()")
        assert loaded.value.status == 404
        expect(page.get_by_role("alert")).to_contain_text("找不到可访问的准备计划")
        expect(page.get_by_text("合成交接患者", exact=True)).to_have_count(0)
        expect(page).to_have_url(address + "/preparation")
        other.click()
        expect(page).to_have_url(address + "/preparation?visit=" + sibling)
        expect(receipt).to_contain_text("回复发送结果待核对")
        receipt.get_by_role("button", name="核对本次回复").click()
        expect(receipt).to_contain_text("暂未查到本次提交")


def test_doctor_opens_the_selected_pending_work_without_falling_through(browser, cadence):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成主诊医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成首班护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = move(0, 8).date()
    label = "合成三项待办患者"
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": label, "instruction": "合成已签安排。",
        "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (day + timedelta(days=4)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    scheduler.sign(doctor, visit, fields)
    move(0, 10)
    report = store.record_checkin(patient, visit, 1, "worse", "合成第一天，由护士另行转交。", uuid4().hex)
    store.refer_checkin(nurse, visit, report)
    move(1, 10)
    another = store.record_checkin(patient, visit, 1, "worse", "合成第二天，签到变化。", uuid4().hex)
    question = "合成单独留言，请核对是否要带资料。"
    store.advance(patient, visit, 1, 0, uuid4().hex, "ask", question)
    store.escalate(nurse, visit, 1, 1)
    trend = next(task["id"] for task in scheduler.status(doctor, visit)["tasks"] if task["kind"] == "trend")
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
    ):
        page = context.new_page()
        page.goto(address + "/preparation")
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        group = page.get_by_role("group", name=label + "待办")
        expect(group).to_be_visible()
        capture(page, "doctor-chooses-one-of-three-pending-activities", full_page=False)

        def return_to_queue():
            page.get_by_role("button", name="返回计划列表", exact=True).click()
            expect(group).to_be_visible()

        group.get_by_role("button", name="转交留言", exact=True).click()
        history = page.locator("#question-history")
        expect(history).to_be_focused()
        expect(history).to_contain_text(question)
        return_to_queue()
        group.get_by_role("button", name="连续复核", exact=True).click()
        expect(page.locator("#cadence-work-" + trend)).to_be_focused()
        return_to_queue()
        group.get_by_role("button", name="近况回复", exact=True).click()
        expect(page.locator("#checkin-" + report)).to_be_focused()
        return_to_queue()

        def hold_report_open():
            page.evaluate("""visit => {
              const fetchNext = window.fetch;
              delete document.documentElement.dataset.doctorQueueHeld;
              window.fetch = (url, options) => {
                if (options?.method || url !== "/api/visits/" + visit) return fetchNext(url, options);
                window.fetch = fetchNext;
                return new Promise(resolve => {
                  window.releaseDoctorQueue = () => resolve(fetchNext(url, options));
                  document.documentElement.dataset.doctorQueueHeld = "true";
                });
              };
            }""", visit)
            group.get_by_role("button", name="近况回复", exact=True).click()
            expect(page.locator("html")).to_have_attribute("data-doctor-queue-held", "true")

        hold_report_open()
        store.reply_checkin(doctor, visit, report, "另一工作站已经签发原先的近况。")
        store.refer_checkin(nurse, visit, another)
        page.evaluate("window.releaseDoctorQueue()")
        expect(page.get_by_text("刚选的待办已更新。", exact=False)).to_be_focused()
        expect(page.locator("#checkin-" + another)).not_to_be_focused()
        expect(history).not_to_be_focused()
        assert store.overview(doctor)["visits"][0]["doctor_work"]["report"]["id"] == another
        assert "doctor_work" not in store.overview(nurse)["visits"][0]
        assert "doctor_work" not in store.overview(patient)["visits"][0]
        return_to_queue()
        hold_report_open()
        corrected = "合成更正第二天近况，与原说明不同。"
        store.amend_checkin(patient, visit, another, "", "same", corrected, uuid4().hex)
        page.evaluate("window.releaseDoctorQueue()")
        original_record = page.locator("#checkin-" + another)
        expect(original_record).to_be_focused()
        expect(original_record).to_contain_text(corrected)
        expect(original_record).to_contain_text("患者已更正这条近况。")
        expect(original_record.locator("textarea")).to_have_value("")
        assert store.checkins(doctor, visit)["entries"][0]["amendment_id"]
        capture(page, "doctor-sees-correction-in-selected-original-activity", full_page=False)


def test_doctor_reads_each_topic_from_its_own_sources_and_can_follow_up_from_phone(tmp_path, browser):
    from urllib.parse import urlsplit
    from uuid import uuid4

    from test_clinical_rag import bundle, doc, followup
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import read_visit
    from continucare_v2.handoff import HospitalReader

    store = PilotStore(tmp_path / "multi-topic-workbench.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=4)).isoformat()
    offline = False
    bp_text = "合成病历原话：家庭血压晨测记录。"
    bp_version = "5"
    a1c_text = "合成问卷原话：糖化血红蛋白已在复诊资料中。"
    query = "核对病历里关于家庭血压的结果和随访里关于糖化血红蛋白的记录，另外看医学知识。"
    chart_calls = []

    def clinic(method, path, payload, headers):
        url = urlsplit(path).path
        if url.endswith("/Appointment"):
            return 200, hospital_bundle(day)
        chart_calls.append(url)
        if url.endswith("/DocumentReference"):
            return (503, {}) if offline else (200, bundle(doc(bp_text, subject="TEST-A", encounter="episode-one", version=bp_version)))
        return 200, bundle(followup(a1c_text, subject="TEST-A", encounter="episode-two"))

    with stub_api(clinic) as his:
        reader = HospitalReader(his)
        authority = read_visit(reader, "TEST-A")
        for member in (doctor_id, nurse_id):
            store.set_hospital_scope(member, authority["namespace"], "TEST-A", "合成多项病例")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成多项病例", "instruction": "合成出院小结。",
            "provenance": "合成院内确认", "contact": "科室见合成材料", "appointment": day,
        }, uuid4().hex, authority, nurse=nurse_id)["id"]
        access = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(access, role="patient")
        record = store.record_checkin(patient, visit, 1, "same", "合成自述供核对，患者已准备报告。", uuid4().hex)
        store.refer_checkin(nurse, visit, record)
        with (
            voice_browser_server(store.path, None, hospital=reader, enable_his_evidence=True) as address,
            browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
        ):
            page = context.new_page()
            page.goto(address + "/preparation?visit=" + visit)
            page.get_by_label("访问码").fill(doctor_key)
            page.get_by_role("button", name="进入工作区").click()
            card = page.locator("#checkin-" + record)
            reply = card.get_by_label("写下给患者的近况回复")
            draft = "合成回复草稿，还未发送。"
            reply.fill(draft)
            panel = card.locator(".case-evidence")
            panel.get_by_text("核对依据", exact=True).press("Enter")
            expect(panel.get_by_text("这次患者近况 · 1 条", exact=True)).to_be_visible()
            assert chart_calls == []
            prompt = panel.get_by_label("追问当前待办")

            def ask(text):
                prompt.fill(text)
                prompt.press("Enter")

            ask(query)
            pressure = panel.get_by_role("region", name="家庭自测血压", exact=True)
            a1c = panel.get_by_role("region", name="糖化血红蛋白（HbA1c）", exact=True)
            expect(pressure).to_be_visible()
            expect(a1c).to_be_visible()
            pressure.get_by_text("院内出院病历 · 1 条", exact=True).press("Enter")
            a1c.get_by_text("院内随访问卷 · 1 条", exact=True).press("Enter")
            expect(pressure.get_by_text(bp_text, exact=True)).to_be_visible()
            expect(a1c.get_by_text(a1c_text, exact=True)).to_be_visible()
            expect(a1c.get_by_text("医学出处 · 1 条", exact=True)).to_be_visible()
            expect(a1c.get_by_text(bp_text, exact=True)).to_have_count(0)
            expect(pressure.get_by_text(a1c_text, exact=True)).to_have_count(0)
            capture(page, "doctor-two-topics-have-distinct-sources", full_page=False)
            asks = len(chart_calls)
            ask("这个指标的原文呢？")
            expect(panel.get_by_text("请写明要先核对的指标和来源。", exact=True)).to_be_visible()
            expect(panel.get_by_role("button", name="家庭自测血压", exact=True)).to_be_visible()
            assert len(chart_calls) == asks

            page.evaluate("""() => {
              const realFetch = window.fetch;
              window.fetch = async (url, options) => {
                if (!url.endsWith("/evidence") || !options?.body || JSON.parse(options.body).question !== "前者出处？")
                  return realFetch(url, options);
                window.fetch = realFetch;
                const response = await realFetch(url, options);
                return new Promise(resolve => {
                  window.releaseSyntheticTopics = () => resolve(response);
                  document.documentElement.dataset.syntheticTopicsHeld = "true";
                });
              };
            }""")
            ask("前者出处？")
            expect(page.locator("html")).to_have_attribute("data-synthetic-topics-held", "true")
            reply.evaluate("node => { node.focus(); node.setSelectionRange(2, 6); window.originalDoctorReply = node; }")
            page.evaluate("window.releaseSyntheticTopics()")
            expect(pressure).to_be_visible()
            expect(a1c).to_have_count(0)
            assert chart_calls[-1].endswith("/DocumentReference") and len(chart_calls) == asks + 1
            expect(reply).to_be_focused()
            assert reply.evaluate("node => node === window.originalDoctorReply && node.selectionStart === 2 && node.selectionEnd === 6")

            offline = True
            ask(query)
            expect(pressure.get_by_text("院内出院病历 · 接口暂不可达", exact=True)).to_be_visible()
            expect(pressure.get_by_text(bp_text, exact=True)).to_have_count(0)
            a1c.get_by_text("院内随访问卷 · 1 条", exact=True).press("Enter")
            expect(a1c.get_by_text(a1c_text, exact=True)).to_be_visible()
            expect(reply).to_have_value(draft)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not store.checkins(patient, visit)["entries"][0]["reply"]
            capture(page, "doctor-other-topic-remains-readable-when-one-source-is-offline", full_page=False)

            offline = False
            original_chart = bp_text
            bp_text = "合成病历新版本原话：家庭血压午后记录。"
            bp_version = "6"
            page.clock.install()
            page.evaluate("""() => {
              const fetchLive = window.fetch;
              window.fetch = async (url, options) => {
                const incoming = await fetchLive(url, options);
                if (!url.endsWith("/evidence") || !options?.body || !JSON.parse(options.body).verify) return incoming;
                window.fetch = fetchLive;
                return new Promise((_resolve, reject) => {
                  options.signal?.addEventListener("abort", () => reject(options.signal.reason), { once: true });
                  document.documentElement.dataset.evidenceVerify = "waiting";
                });
              };
            }""")
            before = len(chart_calls)
            ask("前者出处？")
            expect(page.locator("html")).to_have_attribute("data-evidence-verify", "waiting")
            expect(panel.get_by_text(bp_text, exact=True)).to_have_count(0)
            reply.evaluate("node => { node.focus(); node.setSelectionRange(2, 6); window.originalDoctorReply = node; }")
            page.clock.fast_forward(13_000)
            expect(panel.get_by_role("status")).to_have_text("暂时无法查证。可以重试或继续编辑回复。")
            expect(reply).to_be_focused()
            assert reply.evaluate("node => node === window.originalDoctorReply && node.selectionStart === 2 && node.selectionEnd === 6")
            assert len(chart_calls) == before + 1 and chart_calls[-1].endswith("/DocumentReference")
            ask("前者出处？")
            pressure.get_by_text("院内出院病历 · 1 条", exact=True).press("Enter")
            expect(pressure.get_by_text(bp_text, exact=True)).to_be_visible()
            expect(pressure.get_by_text("v1:DocumentReference/chart-a.description@6", exact=True)).to_be_visible()
            expect(pressure.get_by_text("院内就诊 Encounter/episode-one", exact=True)).to_be_visible()
            expect(panel.get_by_text(original_chart, exact=True)).to_have_count(0)
            expect(a1c).to_have_count(0)
            expect(reply).to_have_value(draft)
            assert len(chart_calls) == before + 2 and chart_calls[-1].endswith("/DocumentReference")



@pytest.mark.parametrize("surface", ["report", "trend"])
def test_doctor_checks_hospital_evidence_inside_current_work_and_keeps_reply(browser, cadence, surface):
    from contextlib import ExitStack
    from urllib.parse import urlsplit
    from uuid import uuid4

    from test_clinical_rag import FOLLOWUP_QUOTE, HOSPITAL_QUOTE, bundle, doc, followup
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle
    from test_pilot_evidence import LOCAL_QUOTE

    from continucare_v2.discharge import read_visit
    from continucare_v2.handoff import HospitalReader

    fields, move, scheduler = cadence
    store = scheduler.store
    doctor_id, doctor_key = store.issue_staff("合成查证医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成查证护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    day = (first + timedelta(days=4)).isoformat()
    unavailable = {"record": False}
    combined_question = "这两份再查一次，出处是什么？"
    approved = "已阅读这次近况。请保留原报告，方便复诊和我们一起核对。"
    later = "第三天补充的糖化血红蛋白合成近况。"

    def clinic(method, path, payload, _headers):
        url = urlsplit(path).path
        if url.endswith("/Appointment"):
            return 200, hospital_bundle(day)
        if url.endswith("/DocumentReference"):
            return (503, {}) if unavailable["record"] else (200, bundle(doc(subject="TEST-A", encounter="discharge")))
        return 200, bundle(followup(subject="TEST-A", encounter="separate-visit"))

    with stub_api(clinic) as his, ExitStack() as stack:
        reader = HospitalReader(his)
        authority = read_visit(reader, "TEST-A")
        for member in (doctor_id, nurse_id):
            store.set_hospital_scope(member, authority["namespace"], "TEST-A", "合成查证患者")
        visit = store.publish(doctor, {"kind": "check-appointment", "label": "合成查证患者",
            "instruction": "请带上合成检查记录。", "provenance": "合成院内计划",
            "contact": "010-55550123，工作日 9–17 点", "appointment": day},
            uuid4().hex, authority, nurse=nurse_id)["id"]
        if surface == "trend":
            scheduler.sign(doctor, visit, fields)
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient_token = store.login(invite, role="patient")
        if surface == "trend":
            for day_index in (0, 1):
                move(day_index, 10)
                store.record_checkin(patient_token, visit, 1, "worse", LOCAL_QUOTE, uuid4().hex)
            item = scheduler.status(doctor, visit)["tasks"][0]["id"]
        address = stack.enter_context(voice_browser_server(
            store.path, None, hospital=reader, enable_his_evidence=True,
        ))
        site = address + "/preparation?visit=" + visit

        def opened(width, credential=None):
            context = stack.enter_context(browser.new_context(viewport={"width": width, "height": 844}, has_touch=width == 390))
            page = context.new_page()
            if credential:
                page.goto(site)
                page.get_by_label("访问码", exact=True).fill(credential)
                page.get_by_role("button", name="进入工作区").click()
            else:
                page.goto(address + "/preparation#invite=" + invite)
            return page

        patient = opened(390)
        if surface == "report":
            patient.get_by_label("想告诉护士的变化").fill(LOCAL_QUOTE)
            with patient.expect_response("**/checkins") as reported:
                patient.get_by_role("button", name="提交近况", exact=True).click()
            assert reported.value.status == 201
            item = reported.value.json()["id"]
            nurse_page = opened(1280, nurse_key)
            record = nurse_page.locator("#checkin-" + item)
            expect(record.get_by_text(LOCAL_QUOTE, exact=True)).to_be_visible()
            record.get_by_role("button", name="转交这条近况", exact=True).click()
            expect(record.get_by_text("已转给负责医生", exact=True)).to_be_visible()

        page = opened(390 if surface == "report" else 1280, doctor_key)
        card = page.locator(("#checkin-" if surface == "report" else "#cadence-work-") + item)
        editor = card.get_by_label("写下给患者的近况回复" if surface == "report" else "如需回复患者，可写在这里")
        editor.fill("这里是一段医生未发送的合成手写文字。")
        panel = card.locator(".case-evidence")
        questions = panel.get_by_label("追问当前待办")
        chart = panel.get_by_text("院内出院病历 · 1 条", exact=True)

        def hold_evidence(question):
            page.evaluate("""question => {
              const load = window.fetch;
              delete window.syntheticEvidenceRelease;
              delete document.documentElement.dataset.caseEvidenceHeld;
              window.fetch = async (url, options) => {
                const response = await load(url, options);
                if (!url.endsWith("/evidence") || options?.method !== "POST") return response;
                const fields = JSON.parse(options.body);
                if (fields.verify || fields.question !== question) return response;
                window.fetch = load;
                return new Promise(resolve => {
                  window.syntheticEvidenceRelease = () => resolve(response);
                  document.documentElement.dataset.caseEvidenceHeld = "yes";
                });
              };
            }""", question)

        def preserve_editor():
            editor.focus()
            editor.evaluate("node => { window.originalReplyBox = node; node.setSelectionRange(2, 6); }")

        def check_editor():
            expect(editor).to_be_focused()
            assert editor.evaluate(
                "node => node === window.originalReplyBox && node.selectionStart === 2 && node.selectionEnd === 6",
            )

        hold_evidence("")
        panel.get_by_text("核对依据", exact=True).press("Enter")
        expect(page.locator("html")).to_have_attribute("data-case-evidence-held", "yes")
        preserve_editor()
        page.evaluate("window.syntheticEvidenceRelease()")
        expect(chart).to_be_visible()
        check_editor()
        chart.click()
        expect(panel.get_by_text(HOSPITAL_QUOTE, exact=True)).to_be_visible()
        expect(panel.get_by_text("DocumentReference/chart-a.description@5", exact=False)).to_be_visible()
        capture(page, "pilot-case-evidence-" + surface, full_page=False)

        with page.expect_response(lambda response: response.url.endswith("/evidence")
                                  and response.request.post_data_json.get("question") == "这个指标代表什么？") as queried:
            questions.fill("这个指标代表什么？")
            questions.press("Enter")
        assert queried.value.ok
        expect(panel.get_by_text("医学出处 · 1 条", exact=True)).to_be_visible()
        expect(chart).to_have_count(0)
        expect(questions).to_be_focused()
        assert all(not entry.get("reply") for entry in store.checkins(patient_token, visit)["entries"])

        if surface == "trend":
            hold_evidence(combined_question)
            questions.fill(combined_question)
            questions.press("Enter")
            expect(page.locator("html")).to_have_attribute("data-case-evidence-held", "yes")
            preserve_editor()
            move(2, 10)
            store.record_checkin(patient_token, visit, 1, "worse", later, uuid4().hex)
            expect(panel.get_by_text("依据已更新，可以重新查证。", exact=True)).to_be_visible(timeout=8500)
            expect(card.get_by_role("button", name="确认复核", exact=True)).to_be_disabled()
            expect(panel.get_by_role("button", name="查证", exact=True)).to_be_enabled()
            page.evaluate("window.syntheticEvidenceRelease()")
            expect(chart).to_have_count(0)
            check_editor()
            expect(card.get_by_text(later, exact=True)).to_be_visible()
            questions.fill("核对出院病历和随访里糖化血红蛋白的记录")
            questions.press("Enter")
            expect(chart).to_be_visible()
            preserve_editor()
            store.withdraw(doctor, visit, 1)
            expect(panel.get_by_role("button", name="更新待办", exact=True)).to_be_visible(timeout=8500)
            expect(chart).to_have_count(0)
            check_editor()
        else:
            unavailable["record"] = True
            questions.fill(combined_question)
            questions.press("Enter")
            expect(panel.get_by_text("院内出院病历 · 接口暂不可达", exact=True)).to_be_visible()
            expect(panel.get_by_text("院内随访问卷 · 1 条", exact=True)).to_be_visible()
            expect(panel.get_by_text("医学出处 · 1 条", exact=True)).to_be_visible()
            expect(panel.get_by_text(HOSPITAL_QUOTE, exact=True)).to_have_count(0)
            capture(page, "pilot-case-evidence-one-source-offline", full_page=False)
            opening = panel.get_by_text("核对依据", exact=True)
            opening.click()
            unavailable["record"] = False
            opening.click()
            expect(chart).to_be_visible()

            amendment = store.amend_checkin(patient_token, visit, item, "", "same", later, uuid4().hex)
            store.act_on_amendment(nurse, visit, item, amendment, "refer", "")
            refresh = panel.get_by_role("button", name="更新待办")
            expect(refresh).to_be_visible(timeout=8500)
            page.evaluate("""() => {
              const load = window.fetch;
              window.fetch = async (url, options) => {
                const response = await load(url, options);
                if (!url.endsWith("/checkins") || options?.method) return response;
                window.fetch = load;
                return new Promise(resolve => {
                  window.syntheticCheckinsRelease = () => resolve(response);
                  document.documentElement.dataset.checkinsHeld = "yes";
                });
              };
            }""")
            refresh.click()
            expect(page.locator("html")).to_have_attribute("data-checkins-held", "yes")
            preserve_editor()
            page.evaluate("window.syntheticCheckinsRelease()")
            corrected = card.get_by_label("写下给患者的更正回复")
            expect(corrected).to_be_focused()
            assert corrected.evaluate("node => node.selectionStart === 2 && node.selectionEnd === 6")
            expect(corrected).to_have_value("这里是一段医生未发送的合成手写文字。")
            card.get_by_role("button", name="已核对更正，继续编辑回复", exact=True).click()
            corrected.fill(approved)
            card.get_by_role("button", name="回复这次更正", exact=True).click()
            patient.bring_to_front()
            patient.get_by_role("button", name="查看近况回复", exact=True).click(timeout=8500)
            expect(patient.locator("#report-reply-" + item + "-" + amendment)).to_contain_text(approved)
            expect(patient.get_by_text(HOSPITAL_QUOTE, exact=True)).to_have_count(0)
            expect(patient.get_by_text(FOLLOWUP_QUOTE, exact=True)).to_have_count(0)


@pytest.mark.parametrize("ended", [False, True], ids=["phone-active", "web-stopped"])
def test_patient_opening_on_another_page_can_find_their_already_received_question_reply(tmp_path, browser, ended):
    from uuid import uuid4

    store = PilotStore(tmp_path / "find-returned-answer.sqlite")
    _, doctor_key = store.issue_staff("合成复诊医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成答复护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成留言患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": (local_day() + timedelta(days=4)).isoformat(),
        "contact": "010-55550123，工作日 9–17 点",
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    original = "已收到合成问题，会按已签安排帮你核对。"
    with (
        live_url(store.path, "--pilot") as address,
        browser.new_context(viewport={"width": 1280 if ended else 390, "height": 844}) as phone,
    ):
        first = phone.new_page()
        first.goto(address + "/preparation#invite=" + invite)
        expect(first.get_by_role("heading", name="合成留言患者", exact=True)).to_be_visible()
        store.advance(patient, visit, 1, 0, uuid4().hex, "ask", "这是需要随访护士确认的合成留言。")
        first.close()
        if ended:
            store.withdraw(doctor, visit, 1)
        store.advance(nurse, visit, 1, 1, uuid4().hex, "answer", original)

        page = phone.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        entry = page.get_by_role("button", name="查看留言回复", exact=True)
        expect(entry).to_be_in_viewport()
        if ended:
            observer = phone.new_page()
            observer.goto(page.url)
            observer_entry = observer.get_by_role("button", name="查看留言回复", exact=True)
            expect(observer_entry).to_be_visible()
            observer.locator("#cadence-reply-contents").evaluate("node => window.previousCadenceReplies = node")
            page.bring_to_front()
        draft = page.get_by_label("想告诉护士的变化")
        if not ended:
            draft.fill("这是仍在本页填写的合成近况。")
            page.evaluate("""() => {
              const live = window.fetch;
              window.fetch = (url, options) => {
                if (url.endsWith("/question-answer-open")) {
                  window.syntheticOpeningFirstAttempt = JSON.parse(options.body);
                  window.fetch = live;
                  return Promise.reject(new TypeError("synthetic missed opening write"));
                }
                return live(url, options);
              };
            }""")
        with page.expect_response("**/question-answer-open", timeout=10000) as opened:
            entry.press("Enter")
            answer = page.locator("#question-latest-reply")
            expect(answer).to_contain_text(original)
            expect(answer).to_be_focused()
            expect(entry).to_have_count(0)
            if not ended:
                expect(draft).to_have_value("这是仍在本页填写的合成近况。")
        assert opened.value.ok
        opening = dict(opened.value.request.post_data_json)
        proof = opening.pop("proof", "")
        assert opening == {"revision": "1", "version": "2"}
        assert len(proof) == (0 if ended else 64)
        if not ended:
            assert page.evaluate("window.syntheticOpeningFirstAttempt") == opened.value.request.post_data_json
        else:
            observer.bring_to_front()
            expect(observer_entry).to_have_count(0, timeout=8500)
            assert observer.locator("#cadence-reply-contents").evaluate("node => node === window.previousCadenceReplies")
            page.bring_to_front()
        capture(page, "patient-opens-saved-question-reply-" + ("stopped" if ended else "active"), full_page=False)
        page.reload()
        expect(answer).to_contain_text(original)
        expect(entry).to_have_count(0)
        if not ended:
            store.advance(patient, visit, 1, 2, uuid4().hex, "ask", "第二条需要核对的合成留言。")
            store.advance(nurse, visit, 1, 3, uuid4().hex, "answer", original)
            expect(entry).to_be_visible(timeout=8500)
            with page.expect_response("**/question-answer-open") as newly_opened:
                entry.press("Enter")
            assert newly_opened.value.ok and newly_opened.value.request.post_data_json["version"] == "4"
            expect(answer).to_have_attribute("data-question-reply", visit + ":1:4")
            expect(answer).to_be_focused()


@pytest.mark.parametrize("next_day_missing", [False, True], ids=["same-day", "equal-missing-count"])
def test_patient_late_checkin_keeps_nurses_agreed_followup_visible_across_shift(browser, cadence, next_day_missing):
    from contextlib import ExitStack
    from uuid import uuid4

    schedule, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成续谈医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成原班护士", "nurse")
    _, next_key = store.issue_staff("合成接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成运维", "terminal")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    visit = store.publish(doctor, {"kind": "check-appointment", "label": "合成续谈患者",
        "instruction": "合成复诊说明。", "provenance": "合成签署",
        "appointment": (first + timedelta(days=4)).isoformat(),
        "contact": "010-55550123，工作日 9–17 点"}, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, schedule)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient_token = store.login(invite, role="patient")
    earlier = "合成之前的独立近况。"
    store.record_checkin(patient_token, visit, 1, "same", earlier, uuid4().hex, separate=True)
    with voice_browser_server(store.path, None) as address, ExitStack() as stack:
        def screen(width, credential=None, home=False):
            context = stack.enter_context(browser.new_context(viewport={"width": width, "height": 844}))
            page = context.new_page()
            if credential:
                page.goto(address + ("/preparation" if home else "/preparation?visit=" + visit))
                page.get_by_label("访问码", exact=True).fill(credential)
                page.get_by_role("button", name="进入工作区").click()
            else:
                page.goto(address + "/preparation#invite=" + invite)
            return page

        patient = screen(390)
        expect(patient.get_by_role("heading", name="合成续谈患者", exact=True)).to_be_visible()
        move(0, 17)
        original = screen(1280, nurse_key)
        task = original.get_by_role("region", name="请电话核对近况")
        with original.expect_response("**/cadence/action") as reached:
            task.get_by_role("button", name="已接通，需继续", exact=True).press("Enter")
        assert reached.value.ok and reached.value.request.post_data_json["outcome"] == "reached"
        expect(task.get_by_text("未安排下次回拨", exact=True)).to_be_visible()
        patient.bring_to_front()
        progress = patient.get_by_role("region", name="护士回访进展")
        expect(progress.get_by_role("status")).to_contain_text("护士已与你通话", timeout=8500)
        capture(patient, "patient-reached-awaiting-followup-time", full_page=False)

        original.bring_to_front()
        task.get_by_text("安排下次回拨", exact=True).click()
        callback_day = first + timedelta(days=int(next_day_missing))
        task.get_by_label("回拨时间（上海时间）").fill(callback_day.isoformat() + "T19:00")
        task.get_by_role("button", name="保存回拨时间", exact=True).click()
        expect(task.get_by_text("下次回拨 ·", exact=False)).to_contain_text("19:00")
        operations = screen(1280, terminal_key, home=True)
        operations.get_by_text("交接给另一位护士", exact=True).click()
        operations.get_by_label("接手护士").select_option(label="合成接班护士")
        operations.get_by_role("button", name="确认交接", exact=True).click()
        expect(operations.get_by_text("合成续谈医生 · 合成接班护士", exact=True)).to_be_visible()

        incoming = screen(1280, next_key)
        current = incoming.get_by_role("region", name="请电话核对近况")
        expect(current.get_by_text("下次回拨 ·", exact=False)).to_contain_text("19:00")
        expect(current.get_by_text("最近一次处理", exact=False)).to_contain_text("合成原班护士")
        expect(incoming.get_by_text(earlier, exact=True)).to_be_visible()
        callback_receipt = incoming.get_by_role("region", name="回访提交回执")
        if next_day_missing:
            incoming.evaluate("""() => {
              const real = window.fetch;
              window.fetch = async (url, options) => {
                if (!url.endsWith("/cadence/action") || options?.method !== "POST") return real(url, options);
                window.fetch = real;
                throw new TypeError("synthetic lost callback request");
              };
            }""")
            current.get_by_role("button", name="提前拨打未接", exact=True).click()
            expect(callback_receipt).to_contain_text("暂无法确认本次提交是否保存。")
            incoming.evaluate("""() => {
              Object.defineProperty(document, "hidden", { value: true, writable: true, configurable: true });
              document.dispatchEvent(new Event("visibilitychange"));
            }""")
        incoming.evaluate("""deferFailure => {
          const real = window.fetch;
          window.fetch = async (url, options) => {
            if (!url.endsWith("/checkins") || options?.method) return real(url, options);
            window.fetch = real;
            if (deferFailure) await new Promise((resolve, reject) => {
              window.failSyntheticCheckins = () => reject(new TypeError("synthetic delayed checkin read failure"));
            });
            throw new TypeError("synthetic one-time checkin read failure");
          };
        }""", next_day_missing)
        patient.bring_to_front()
        today = patient.get_by_role("region", name="出院计划签到")
        expect(progress.get_by_role("status")).to_contain_text("19:00", timeout=8500)
        today.get_by_role("link", name="填写今天的近况", exact=True).click()
        consented = "补填的合成近况，供接班护士了解。"
        patient.get_by_label("和上次比怎么样？", exact=True).select_option("unsure")
        patient.get_by_label("想告诉护士的变化").fill(consented)
        patient.get_by_role("button", name="提交近况", exact=True).click()
        expect(today.get_by_text("今天已记录", exact=True)).to_be_visible()
        expect(progress.get_by_role("status")).to_contain_text("19:00")
        capture(patient, "patient-signed-checkin-with-agreed-followup", full_page=False)

        incoming.bring_to_front()
        if next_day_missing:
            move(1, 17)
            latest = scheduler.status(store.login(next_key), visit)["tasks"][0]
            assert latest["missing"] == 1 and latest["last_day"] == callback_day.isoformat()
            incoming.evaluate("""() => {
              document.hidden = false;
              document.dispatchEvent(new Event("visibilitychange"));
            }""")
            incoming.wait_for_function("() => typeof window.failSyntheticCheckins === 'function'")
            callback_receipt.get_by_role("button", name="核对本次提交", exact=True).click()
            expect(callback_receipt).to_contain_text("暂未查到本次提交的记录。")
            incoming.evaluate("() => window.failSyntheticCheckins()")
        else:
            expect(current.get_by_text("患者已补填近况。仍需完成后续联系。", exact=True)).to_be_visible(timeout=8500)
        expect(incoming.get_by_text("最新近况暂时无法读取。以下仍是上次读到的记录。", exact=True)).to_be_visible()
        expect(incoming.get_by_text(earlier, exact=True)).to_be_visible()
        incoming.get_by_role("button", name="重新读取近况", exact=True).click()
        expect(incoming.get_by_text(consented, exact=True)).to_be_visible()
        capture(incoming, "handoff-nurse-sees-checkin-and-kept-followup" + ("-cross-day" if next_day_missing else ""), full_page=False)
        if next_day_missing:
            with incoming.expect_response("**/cadence/contact-receipt") as finished:
                callback_receipt.get_by_role("button", name="结束旧提交，继续处理回访", exact=True).press("Enter")
            assert finished.value.request.post_data_json["action"] == "finish"
            expect(callback_receipt).to_have_count(0)
        current.get_by_role("button", name="已联系并完成回访", exact=True).press("Enter")
        expect(incoming.get_by_role("region", name="回访已结束")).to_be_visible()
        patient.bring_to_front()
        expect(progress).to_be_hidden(timeout=8500)
        if next_day_missing:
            expect(today.get_by_text("今天的签到时间已过。仍可补填。", exact=False)).to_be_visible()
        else:
            expect(today.get_by_text("今天已记录", exact=True)).to_be_visible()


def test_nurse_voice_preview_is_reviewed_before_recording_a_callback(browser, cadence):
    from uuid import uuid4

    from test_voice import SyntheticVoice

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成口述记录患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "contact": "科室电话见出院小结",
        "appointment": (day + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    store.release_invitation(nurse, visit, 1, uuid4().hex)
    move(0, 17)
    voice = SyntheticVoice()
    voice.text = "患者晚上六点以后方便接听。"
    revised = "患者晚上六点半以后方便接听。"
    with (
        voice_browser_server(store.path, voice) as service,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
    ):
        page = context.new_page()
        page.add_init_script("(" + SYNTHETIC_MIC + ")()")
        page.goto(service + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        card = page.get_by_role("region", name="请电话核对近况", exact=True)
        card.get_by_text("添加交班记录", exact=True).click()
        input_note = card.get_by_label("交班记录", exact=True)
        initial = "合成回访。"
        input_note.fill(initial)
        input_note.evaluate("(node) => node.setSelectionRange(node.value.length, node.value.length)")
        page.evaluate("""() => {
          const realFetch = window.fetch;
          const unavailable = () => new Response("{}", {status:503, headers:{"Content-Type":"application/json"}});
          let initialBlob;
          window.fetch = async (url, options) => {
            if (!String(url).endsWith("/callback-note")) return realFetch(url, options);
            if (options?.method === "POST") {
              if (!initialBlob) {
                initialBlob = options.body;
                return unavailable();
              }
              document.documentElement.dataset.syntheticVoiceSameAudio = String(initialBlob === options.body);
              return realFetch(url, options);
            }
            window.fetch = realFetch;
            return unavailable();
          };
        }""")
        card.get_by_role("button", name="语音输入", exact=True).click()
        card.get_by_role("button", name="停止并转写", exact=True).click()
        retry = card.get_by_role("button", name="重试转写", exact=True)
        expect(retry).to_be_visible()
        assert voice.count == 0
        assert page.evaluate("window.syntheticStoppedTracks > 0")
        expect(input_note).to_have_value(initial)
        retry.click()
        expect(page.locator("html")).to_have_attribute("data-synthetic-voice-same-audio", "true")
        check = card.get_by_role("button", name="重新核对转写", exact=True)
        expect(check).to_be_visible()
        assert voice.count == 1
        preview = card.get_by_label("核对转写文字", exact=True)
        expect(preview).to_be_hidden()
        expect(input_note).to_have_value(initial)
        check.click()
        expect(preview).to_have_value(voice.text)
        assert voice.count == 1
        expect(input_note).to_have_value(initial)
        preview.fill(revised)
        result = card.get_by_role("button", name="已接通，需继续", exact=True)
        result.click()
        expect(card.get_by_text("请先插入转写文字或取消语音，再提交。", exact=True)).to_be_visible()
        assert scheduler.status(nurse, visit)["tasks"][0]["attempt_count"] == 0
        page.evaluate("""() => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (options?.method || !String(url).endsWith("/callback-note")) return realFetch(url, options);
            window.fetch = realFetch;
            return new Response("{}", {status:503, headers:{"Content-Type":"application/json"}});
          };
        }""")
        insert = card.get_by_role("button", name="插入草稿", exact=True)
        insert.click()
        expect(card.get_by_text("暂时无法核对原记录。转写已保留，可以重试。", exact=True)).to_be_visible()
        expect(preview).to_have_value(revised)
        expect(input_note).to_have_value(initial)
        capture(page, "nurse-voice-review-kept-after-failed-check", full_page=False)
        card.get_by_role("button", name="重新核对并插入", exact=True).click()
        expect(input_note).to_have_value(initial + revised)
        expect(input_note).to_be_focused()
        assert scheduler.status(nurse, visit)["tasks"][0]["attempt_count"] == 0 and voice.count == 1
        result.click()
        expect(card.get_by_role("region", name="最近交班记录")).to_contain_text(initial + revised)
        assert scheduler.status(nurse, visit)["tasks"][0]["attempt_count"] == 1
        assert initial + revised not in page.evaluate("JSON.stringify(sessionStorage)")
        capture(page, "nurse-saves-voice-note-after-confirming-result", full_page=False)


def test_nurse_records_a_callback_handoff_note_without_sending_it_to_the_patient(browser, cadence):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, admin_key = store.issue_staff("合成医院终端", "terminal")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成值班护士", "nurse")
    next_id, next_key = store.issue_staff("合成接班护士", "nurse")
    admin, doctor, nurse = map(store.login, (admin_key, doctor_key, nurse_key))
    day = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成交班患者", "instruction": "合成复诊提示。",
        "provenance": "合成医生签署", "contact": "科室电话见出院小结",
        "appointment": (day + timedelta(days=4)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invitation, role="patient")
    store.detail(patient, visit)
    move(0, 17)
    task = scheduler.status(nurse, visit)["tasks"][0]
    note = "合成交班。患者白天不方便接听，晚上可以再打。"
    with (
        voice_browser_server(store.path, None) as base,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as nursing,
        browser.new_context(viewport={"width": 1280, "height": 830}) as successor,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as returning,
    ):
        def open_case(context, key):
            page = context.new_page()
            page.goto(base + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(key)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            return page

        phone = open_case(nursing, nurse_key)
        card = phone.get_by_role("region", name="请电话核对近况", exact=True)
        card.get_by_text("添加交班记录", exact=True).click()
        draft = card.get_by_label("交班记录", exact=True)
        draft.fill(note)
        draft.evaluate("""node => {
          window.originalHandoffField = node;
          node.setSelectionRange(4, 9);
        }""")
        move(1, 17)
        previous_call = "合成前次拨打记录。同事当时没有接通。"
        fresh = scheduler.status(nurse, visit)["tasks"][0]
        assert fresh["id"] == task["id"]
        scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", fresh["basis"], staff_note=previous_call)
        expect(card.get_by_text("2 天待核对", exact=False)).to_be_visible(timeout=9000)
        history = card.locator(".cadence-history")
        expect(history.get_by_text("查看回访记录（已尝试 1 次）", exact=True)).to_be_visible()
        history.evaluate("(node) => { node.open = true; }")
        expect(history.get_by_text(previous_call, exact=True)).to_be_visible()
        expect(card.get_by_text("回访有更新。你写的交班记录还在", exact=False)).to_be_visible()
        expect(draft).to_be_focused()
        assert draft.evaluate("(node) => node === window.originalHandoffField && node.selectionStart === 4 && node.selectionEnd === 9")
        callback = card.get_by_role("button", name="已接通，需继续", exact=True)
        expect(callback).to_be_disabled()
        card.get_by_role("button", name="已核对，继续登记交班记录", exact=True).click()
        expect(callback).to_be_enabled()
        interrupt_report(phone, "/cadence/action", lose_receipt=True)
        with phone.expect_response("**/cadence/action") as saved:
            callback.click()
        assert saved.value.ok and saved.value.request.post_data_json["staff_note"] == note
        receipt = card.get_by_role("region", name="回访提交回执")
        expect(receipt).to_contain_text("暂无法确认本次提交是否保存")
        expect(receipt).to_contain_text(note)
        assert note not in phone.evaluate("JSON.stringify(sessionStorage)")
        receipt.get_by_role("button", name="核对本次提交", exact=True).click()
        expect(receipt).to_contain_text("本次联系结果已记录")
        receipt.get_by_role("button", name="重新读取回访", exact=True).click()
        handoff = card.get_by_role("region", name="最近交班记录")
        expect(handoff).to_contain_text(note)
        capture(phone, "nurse-records-one-internal-handoff-note", full_page=False)
        assert scheduler.status(nurse, visit)["tasks"][0]["attempt_count"] == 2

        view = next(row for row in store.terminal_status(admin)["visits"] if row["id"] == visit)
        store.terminal_reassign(admin, visit, "nurse", next_id, view["nurse_basis"], uuid4().hex)
        other = open_case(successor, next_key)
        incoming = other.get_by_role("region", name="请电话核对近况", exact=True)
        expect(incoming.get_by_role("region", name="最近交班记录")).to_contain_text(note)
        with other.expect_response("**/cadence/action") as no_answer:
            incoming.get_by_role("button", name="未联系上", exact=True).click()
        assert no_answer.value.ok and "staff_note" not in no_answer.value.request.post_data_json
        expect(incoming.get_by_role("region", name="最近交班记录")).to_contain_text(note)
        expect(incoming.get_by_text("最近一次处理")).to_contain_text("合成接班护士")
        capture(other, "receiving-nurse-keeps-earlier-note-after-no-answer", full_page=False)
        phone.bring_to_front()
        expect(phone.get_by_text(note, exact=True)).to_have_count(0, timeout=9000)
        patient_page = returning.new_page()
        patient_page.goto(base + "/preparation#invite=" + invitation)
        expect(patient_page.get_by_role("heading", name="合成交班患者", exact=True)).to_be_visible()
        expect(patient_page.get_by_text(note, exact=True)).to_have_count(0)


def test_reached_callback_appears_outside_due_filter_and_survives_nurse_handoff(browser, cadence):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    _, doctor_key = store.issue_staff("合成交班医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成原班护士", "nurse")
    _, successor_key = store.issue_staff("合成接班护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成回拨患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": (first + timedelta(days=4)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    store.login(invitation, role="patient")
    move(0, 17)
    task = scheduler.status(nurse, visit)["tasks"][0]

    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 1280, "height": 844}) as terminal_context,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as nurse_context,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as successor_context,
    ):
        def desk(context, key):
            page = context.new_page()
            page.goto(address)
            page.get_by_label("访问码", exact=True).fill(key)
            page.get_by_role("button", name="进入工作区", exact=True).click()
            page.get_by_role("button", name="到时回拨 · 0", exact=True).click()
            return page

        terminal = desk(terminal_context, terminal_key)
        receiving = desk(successor_context, successor_key)
        current = desk(nurse_context, nurse_key)
        scheduler.act(nurse, visit, task["id"], "reached", uuid4().hex, "", task["basis"])
        outside = "查看筛选外待办"
        booking_needed = "已接通 · 待安排回拨"
        for page in (current, terminal):
            page.bring_to_front()
            expect(page.get_by_role("button", name=outside, exact=True)).to_be_visible(timeout=11000)
            page.get_by_role("button", name=outside, exact=True).click()
            expect(page.get_by_text(booking_needed, exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="到时回拨 · 0", exact=True)).to_be_visible()
        capture(terminal, "terminal-sees-reached-without-a-time", full_page=False)
        terminal.get_by_text("交接给另一位护士", exact=True).click()
        terminal.get_by_label("接手护士").select_option(label="合成接班护士")
        terminal.get_by_role("button", name="确认交接", exact=True).click()
        expect(terminal.get_by_text("合成交班医生 · 合成接班护士", exact=True)).to_be_visible()
        expect(terminal.get_by_text(booking_needed, exact=True)).to_be_visible()

        receiving.bring_to_front()
        expect(receiving.get_by_role("button", name=outside, exact=True)).to_be_visible(timeout=11000)
        receiving.get_by_role("button", name=outside, exact=True).click()
        expect(receiving.get_by_text(booking_needed, exact=True)).to_be_visible()
        capture(receiving, "receiving-nurse-sees-next-call-action", full_page=False)
        receiving.get_by_role("button", name="合成回拨患者", exact=False).click()
        callback = receiving.get_by_role("region", name="请电话核对近况", exact=True)
        callback.get_by_text("安排下次回拨", exact=True).click()
        callback.get_by_label("回拨时间（上海时间）").fill(first.isoformat() + "T19:00")
        callback.get_by_role("button", name="保存回拨时间", exact=True).click()
        expect(callback.get_by_text("下次回拨 ·", exact=False)).to_contain_text("19:00")
        terminal.bring_to_front()
        expect(terminal.get_by_text(booking_needed, exact=True)).to_have_count(0, timeout=11000)
        expect(terminal.get_by_role("button", name="到时回拨 · 0", exact=True)).to_be_visible()
        move(0, 19)
        expect(terminal.get_by_role("button", name="到时回拨 · 1", exact=True)).to_be_visible(timeout=11000)


@pytest.mark.parametrize("entry", ["quick-choice", "detailed-draft", "hospital-confirm"])
def test_same_mobile_page_recovers_next_day_after_offline_without_replaying_yesterday(browser, cadence, entry):
    from contextlib import ExitStack
    from uuid import uuid4

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader

    fields, move, scheduler = cadence
    store = scheduler.store
    doctor_id, doctor_key = store.issue_staff("合成提醒医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成回访护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    appointment = (first + timedelta(days=4)).isoformat()
    draft_plan = {
        "kind": "check-appointment", "label": "合成跨日患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": appointment,
        "contact": "010-55550123，工作日 9–17 点",
    }
    with ExitStack() as stack:
        hospital = authority = None
        if entry == "hospital-confirm":
            upstream = stack.enter_context(stub_api(lambda *_: (200, hospital_bundle(appointment))))
            hospital = HospitalReader(upstream)
            for staff in (doctor_id, nurse_id):
                store.set_hospital_scope(staff, hospital_namespace(upstream), "TEST-A", "合成跨日患者")
            authority = read_visit(hospital, "TEST-A")
        visit = store.publish(doctor, draft_plan, uuid4().hex, authority, nurse=nurse_id)["id"]
        scheduler.sign(doctor, visit, fields)
        invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invitation, role="patient")
        address = stack.enter_context(voice_browser_server(store.path, None, hospital=hospital))
        context = stack.enter_context(browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True))
        page = context.new_page()
        page.goto(address + "/preparation#invite=" + invitation)
        expect(page.get_by_role("heading", name="合成跨日患者", exact=True)).to_be_visible()
        move(0, 16, 59)
        today = page.get_by_role("region", name="出院计划签到")
        choice = today.get_by_label("选择今天的变化", exact=True)
        expect(choice).to_be_visible(timeout=8500)
        draft = page.get_by_label("想告诉护士的变化")
        message = "前一天填写的合成近况，恢复后仍需核对。"
        if entry != "detailed-draft":
            choice.select_option("worse")
            old_control = today.get_by_role("button", name="确认签到", exact=True) if hospital else choice
            old_control.focus()
            expect(old_control).to_be_focused()
        else:
            today.get_by_role("link", name="填写今天的近况", exact=True).click()
            draft.fill(message)
            draft.evaluate("node => { window.beforeOfflineDraft = node; node.setSelectionRange(2, 6); }")
        before = page.url
        page.evaluate("""() => {
          Object.defineProperty(document, "hidden", { value: true, writable: true, configurable: true });
          document.dispatchEvent(new Event("visibilitychange"));
        }""")
        context.set_offline(True)
        move(0, 17)
        task = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.act(nurse, visit, task["id"], "no_answer", uuid4().hex, "", task["basis"])
        after_attempt = scheduler.status(nurse, visit)["tasks"][0]
        scheduler.plan_callback(nurse, visit, task["id"], (first + timedelta(days=1)).isoformat() + "T10:30",
                                uuid4().hex, after_attempt["basis"])
        day = move(1, 9, 1).date()
        context.set_offline(False)
        read_path = "/checkins" if hospital else "/cadence"
        with page.expect_response(lambda response: response.url.endswith(read_path) and response.ok, timeout=9000) as current:
            page.evaluate("""age => {
              const now = Date.now;
              Date.now = () => now() + age;
              document.hidden = false;
              document.dispatchEvent(new Event("visibilitychange"));
              Date.now = now;
            }""", 31_000 if hospital else 0)
        cadence_data = current.value.json()
        if hospital:
            cadence_data = cadence_data["cadence"]
        assert cadence_data["date"] == day.isoformat()
        assert page.url == before
        current_entry = today.get_by_role("link", name="填写今天的近况", exact=True)
        expect(current_entry).to_have_attribute("data-checkin-day", day.isoformat())
        expect(today.get_by_text(f"{day.month}/{day.day} 09:00 签到", exact=True)).to_be_visible()
        expect(choice).to_have_value("")
        if entry != "detailed-draft":
            expect(today.locator("#reminder-checkin-title")).to_be_focused()
        else:
            expect(draft).to_have_value(message)
            expect(draft).to_be_focused()
            assert draft.evaluate("node => node === window.beforeOfflineDraft && node.selectionStart === 2 && node.selectionEnd === 6")
            expect(page.get_by_role("button", name="作为独立近况继续")).to_be_visible()
            expect(page.get_by_role("button", name="提交近况", exact=True)).to_be_disabled()
        progress = page.get_by_role("region", name="护士回访进展")
        expect(progress.get_by_role("status")).to_contain_text("10:30")
        capture(page, "same-mobile-page-after-overnight-offline-" + entry, full_page=False)
        choice.select_option("same")
        with page.expect_response("**/cadence/report") as saved:
            today.get_by_role("button", name="确认签到", exact=True).click()
        assert saved.value.status == 201 and saved.value.request.post_data_json["day"] == day.isoformat()
        expect(today.get_by_text("今天已记录", exact=True)).to_be_visible()
        records = store.checkins(patient, visit)["entries"]
        assert len(records) == 1 and not records[0]["body"]
        expect(progress.get_by_role("status")).to_contain_text("10:30")
        if entry == "detailed-draft":
            expect(draft).to_have_value(message)


@pytest.mark.parametrize(("outcome", "detailed"), [
    ("answered", False), ("skipped", False), ("paused", False), ("answered", True),
], ids=["answered", "skipped", "paused", "answered-with-draft"])
def test_patient_phone_refreshes_same_day_checkin_during_input(browser, cadence, outcome, detailed):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成签到医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成签到护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成同日签到", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": (first + timedelta(days=4)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
    ):
        page = context.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        expect(page.get_by_role("heading", name="合成同日签到", exact=True)).to_be_visible()
        move(0, 10)
        choice = page.get_by_label("选择今天的变化", exact=True)
        expect(choice).to_be_visible(timeout=9000)
        draft = page.get_by_label("想告诉护士的变化")
        submit = page.get_by_role("button", name="提交近况", exact=True)
        text = "我在原手机上填写的合成近况。"
        if detailed:
            page.get_by_role("link", name="填写今天的近况", exact=True).click()
            draft.fill(text)
            submit.focus()
            expect(submit).to_be_focused()
        else:
            choice.select_option("worse")
            choice.focus()
            expect(choice).to_be_focused()
        parallel = store.login(invite, role="patient")
        state = scheduler.status(parallel, visit)
        schedule, day = state["schedule"]["id"], state["today"]["day"]
        exact, note = None, "另一台设备提交的合成近况。"
        with page.expect_response(lambda response: response.url.endswith("/cadence") and response.ok
                                  and response.json()["today"]["stage"] == outcome, timeout=11000) as next_read:
            if outcome == "answered":
                exact = store.record_checkin(parallel, visit, 1, "same", note, uuid4().hex, occurrence=(schedule, day))
            elif outcome == "skipped":
                scheduler.skip(parallel, visit, schedule, day)
            else:
                scheduler.patient_pause(parallel, visit, schedule, day, uuid4().hex)
        assert next_read.value.json()["schedule"]["id"] == schedule
        title = {
            "answered": "今天已记录", "skipped": "已跳过今天", "paused": "计划签到已暂停",
        }[outcome]
        heading = page.get_by_role("heading", name=title, exact=True)
        if detailed:
            expect(heading).to_be_visible(timeout=2500)
            explanation = page.get_by_text("今天的签到已记录。原先填写的内容还在。", exact=True)
            expect(explanation).to_be_focused()
            expect(submit).to_be_disabled()
            expect(draft).to_have_value(text)
            page.get_by_role("button", name="作为独立近况继续", exact=True).click()
            expect(draft).to_be_focused()
            expect(draft).to_have_value(text)
            expect(submit).to_be_enabled()
        else:
            expect(heading).to_be_focused(timeout=2500)
        expect(page.get_by_role("button", name="确认签到", exact=True)).to_have_count(0)
        capture(page, "same-day-checkin-from-another-device-" + outcome, full_page=False)
        if exact:
            page.get_by_role("link", name="查看这次签到的近况", exact=True).click()
            entry = page.locator("#checkin-" + exact)
            expect(entry).to_be_focused()
            expect(entry.get_by_text(note, exact=True)).to_be_visible()


@pytest.mark.parametrize("scenario", ["before-cutoff", "at-cutoff", "weekend", "appointment-today", "cross-cutoff"])
def test_doctor_starts_signing_at_the_first_eligible_day(browser, cadence, scenario):
    from uuid import uuid4

    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成晚班医生", "doctor")
    nurse_id, _ = store.issue_staff("合成接收护士", "nurse")
    doctor = store.login(doctor_key)
    weekday = 5 if scenario == "weekend" else 0
    offset = (weekday - local_day().weekday()) % 7
    hour, minute = {
        "before-cutoff": (16, 59), "at-cutoff": (17, 0), "weekend": (16, 0),
        "appointment-today": (17, 1), "cross-cutoff": (16, 59),
    }[scenario]
    today = move(offset, hour, minute).date()
    appoint = today + timedelta(days=0 if scenario == "appointment-today" else 2)
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成签到安排患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": appoint.isoformat(), "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390 if scenario == "weekend" else 1280, "height": 844}) as context,
    ):
        page = context.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_text("设定出院签到", exact=True).click()
        start, end = page.get_by_label("开始日期"), page.get_by_label("最后一天")
        if scenario == "weekend":
            page.get_by_label("在哪些天签到").select_option("weekdays")
        expected = today + timedelta(days={"at-cutoff": 1, "weekend": 2}.get(scenario, 0))
        expect(start).to_have_value(expected.isoformat())
        expect(end).to_have_value(expected.isoformat())
        if scenario == "appointment-today":
            expect(page.get_by_text("今天的默认签到时段已结束", exact=False)).to_be_visible()
            page.get_by_label("仍未填时交护士").fill("18:00")
        if scenario == "cross-cutoff":
            expected = today + timedelta(days=1)
            end.fill(expected.isoformat())
            move(offset, 17)
            with page.expect_response(lambda response: response.url.endswith("/cadence")
                                      and response.request.method == "POST") as rejected:
                page.get_by_role("button", name="签署签到安排", exact=True).click()
            assert rejected.value.status == 400
            expect(page.get_by_role("alert")).to_contain_text("今天的转交时间已经过去")
            expect(start).to_have_value(today.isoformat())
            expect(end).to_have_value(expected.isoformat())
            start.fill(expected.isoformat())
        capture(page, "doctor-checks-first-signing-day-" + scenario, full_page=False)
        with page.expect_response(lambda response: response.url.endswith("/cadence")
                                  and response.request.method == "POST") as signed:
            page.get_by_role("button", name="签署签到安排", exact=True).click()
        assert signed.value.ok and signed.value.request.post_data_json["starts"] == expected.isoformat()
        state = scheduler.status(doctor, visit)
        assert state["schedule"]["starts"] == expected.isoformat()
        assert state["schedule"]["ends"] == expected.isoformat()
        if expected > today:
            assert state["today"] is None and state["next"]["day"] == expected.isoformat()
        else:
            assert state["today"]["day"] == today.isoformat()


@pytest.mark.parametrize("scenario", ["alternate", "earlier-appointment"])
def test_adjusting_a_schedule_preserves_eligible_dates(browser, cadence, scenario):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成计划医生", "doctor")
    nurse_id, _ = store.issue_staff("合成接班护士", "nurse")
    doctor = store.login(doctor_key)
    offset = (-local_day().weekday()) % 7
    monday = move(offset, 8).date()
    last = monday + timedelta(days=6)
    plan = {
        "kind": "check-appointment", "label": "合成已有日程患者", "instruction": "合成复诊说明。",
        "provenance": "合成签署", "appointment": (monday + timedelta(days=10)).isoformat(), "contact": "010-55550123",
    }
    visit = store.publish(doctor, plan, uuid4().hex, nurse=nurse_id)["id"]
    enrolled = {**fields, "starts": monday.isoformat(), "ends": last.isoformat(),
                "repeat": "alternate" if scenario == "alternate" else "daily"}
    scheduler.sign(doctor, visit, enrolled)
    thursday = move(offset + 3, 10).date()
    friday = thursday + timedelta(days=1)
    if scenario == "earlier-appointment":
        store.replace(doctor, visit, 1, False, {**plan, "appointment": friday.isoformat()})
    start, end = (friday, last) if scenario == "alternate" else (thursday, friday)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 1280, "height": 844}) as context,
    ):
        page = context.new_page()
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(doctor_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        entry = "调整签到安排" if scenario == "alternate" else "设定出院签到"
        page.get_by_text(entry, exact=True).click()
        expect(page.get_by_label("开始日期")).to_have_value(start.isoformat())
        expect(page.get_by_label("最后一天")).to_have_value(end.isoformat())
        capture(page, "doctor-preserves-existing-cadence-" + scenario, full_page=False)
        with page.expect_response(lambda response: response.url.endswith("/cadence")
                                  and response.request.method == "POST") as signed:
            page.get_by_role("button", name="签署签到安排", exact=True).click()
        assert signed.value.ok
        current = scheduler.status(doctor, visit)
        assert current["schedule"]["starts"] == start.isoformat() and current["schedule"]["ends"] == end.isoformat()
        if scenario == "alternate":
            assert current["today"] is None and current["next"]["day"] == friday.isoformat()
        else:
            assert current["today"]["day"] == thursday.isoformat() and current["next"]["day"] == friday.isoformat()


def test_patient_symptom_supplement_keeps_both_quotes_through_hospital_failure_and_nurse_handoff(tmp_path, browser):
    from uuid import uuid4

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader

    store = PilotStore(tmp_path / "symptom-supplement.sqlite")
    _, terminal_key = store.issue_staff("合成终端", "terminal")
    doctor_id, doctor_key = store.issue_staff("合成手术医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成原随访护士", "nurse")
    successor_id, successor_key = store.issue_staff("合成接班随访护士", "nurse")
    doctor, nurse, ops = [store.login(key) for key in (doctor_key, nurse_key, terminal_key)]
    day = (local_day() + timedelta(days=4)).isoformat()
    reachable = True

    def hospital(*_args):
        return (200, hospital_bundle(day)) if reachable else (503, {})

    with stub_api(hospital) as upstream:
        namespace = hospital_namespace(upstream)
        for account in (doctor_id, nurse_id, successor_id):
            store.set_hospital_scope(account, namespace, "TEST-A", "合成伤口随访患者")
        reader = HospitalReader(upstream)
        source = read_visit(reader, "TEST-A")
        plan = {
            "kind": "check-appointment", "label": "合成伤口随访患者", "instruction": "合成出院说明。",
            "provenance": "院内预约 · " + source["reference"], "appointment": day,
            "contact": "随访科室，工作日 9–17 点",
        }
        visit = store.publish(doctor, plan, uuid4().hex, source, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        reachable = False
        with (
            voice_browser_server(store.path, None, hospital=reader) as address,
            browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
            browser.new_context(viewport={"width": 1280, "height": 844}) as receiving,
        ):
            phone = context.new_page()
            phone.goto(address + "/preparation#invite=" + invite)
            first = "合成患者说伤口比昨天更红了。"
            second = "昨晚开始，今天更明显。"
            answer = phone.locator("#personal-answer")
            phone.get_by_label("我想问").fill(first + "这次复诊要准备什么？")
            phone.get_by_role("button", name="提问", exact=True).click()
            expect(answer.get_by_role("heading", name="这次复诊要准备什么？", exact=True)).to_be_visible()
            expect(answer.get_by_text("这份安排暂时无法核实", exact=False)).to_be_visible()
            expect(answer.get_by_text("合成出院说明。", exact=True)).to_have_count(0)
            answer.get_by_role("button", name="补充情况", exact=True).click()
            supplement = answer.get_by_label("再补充一点")
            expect(supplement).to_be_focused()
            supplement.fill(second)
            prepare = answer.get_by_role("button", name="整理给护士", exact=True)
            prepare.click()
            expect(answer.get_by_text("请先把已填写的补充加入说明。", exact=True)).to_be_focused()
            expect(supplement).to_have_value(second)
            expect(phone.get_by_label("想请护士确认什么？")).to_have_count(0)
            with phone.expect_response("**/ask-plan") as added:
                answer.get_by_role("button", name="加入说明", exact=True).click()
            assert added.value.ok and added.value.request.post_data_json["question"] == second
            assert added.value.request.post_data_json["symptom_context"] == first
            assert store.detail(patient, visit)["task"]["events"] == []
            expect(answer.get_by_role("heading", name="这次复诊要准备什么？", exact=True)).to_be_visible()
            answer.get_by_text("查看已整理的原话", exact=True).click()
            expect(answer.locator(".record-text").filter(has_text=first)).to_contain_text(second)
            prepare.focus()
            store.terminal_revoke(ops, nurse_id)
            contact = answer.get_by_role("link", name="查看随访联系方式", exact=True)
            expect(contact).to_be_focused(timeout=10000)
            expect(prepare).to_have_count(0)
            phone.keyboard.press("Enter")
            department = phone.locator("#followup-contact")
            expect(department).to_be_focused()
            expect(department).to_contain_text("联系随访科室")
            expect(department).to_contain_text("医院官方总机")
            expect(department).not_to_contain_text("合成原随访护士")
            expect(department.get_by_role("link", name="现在拨打")).to_have_count(0)
            capture(phone, "no-number-symptom-contact-while-waiting-for-handoff", full_page=False)

            current = next(item for item in store.terminal_status(ops)["visits"] if item["id"] == visit)
            store.terminal_reassign(ops, visit, "nurse", successor_id, current["nurse_basis"], uuid4().hex)
            expect(prepare).to_be_visible(timeout=10000)
            prepare.click()
            draft = phone.get_by_label("想请护士确认什么？")
            expect(draft).to_be_focused()
            expect(draft).to_have_value(first + "\n\n" + second)
            assert store.detail(patient, visit)["task"]["events"] == []
            capture(phone, "patient-reviews-both-symptom-quotes-before-sending", full_page=False)
            phone.get_by_role("button", name="确认发送", exact=True).click()
            expect(phone.get_by_text("回复会回到这里。", exact=False)).to_be_visible()
            actual = store.detail(patient, visit)["task"]["events"]
            assert [event["detail"] for event in actual if event["action"] == "ask"] == [first + "\n\n" + second]

            nurse_page = receiving.new_page()
            nurse_page.goto(address + "/preparation?visit=" + visit)
            nurse_page.get_by_label("访问码", exact=True).fill(successor_key)
            nurse_page.get_by_role("button", name="进入工作区", exact=True).click()
            expect(nurse_page.get_by_text(first, exact=False)).to_contain_text(second)
            expect(prepare).to_have_count(0)
            nurse_page.get_by_label("发给患者的回复").fill("已收到两段合成说明。")
            nurse_page.get_by_role("button", name="发送给患者", exact=True).click()
            phone.bring_to_front()
            expect(prepare).to_be_visible(timeout=10000)

            later = "合成：伤口的变化还要再说明。"
            pending = "这一句在签新版前还没加入。"
            phone.evaluate("""path => {
              const fetchNow = window.fetch;
              window.fetch = async (url, options) => {
                if (url !== path) return fetchNow(url, options);
                window.fetch = fetchNow;
                const result = await fetchNow(url, options);
                return new Promise(resolve => {
                  window.releaseBackgroundVisit = () => {
                    window.fetch = (url, options) => {
                      if (url === path + "/checkins") document.documentElement.dataset.obsoleteVisitRead = "1";
                      return fetchNow(url, options);
                    };
                    resolve(result);
                    setTimeout(() => document.documentElement.dataset.backgroundVisitReleased = "1", 0);
                  };
                  document.documentElement.dataset.backgroundVisitHeld = "1";
                });
              };
              const now = Date.now;
              Date.now = () => now() + 31_000;
              try { document.dispatchEvent(new Event("visibilitychange")); }
              finally { Date.now = now; }
            }""", "/api/visits/" + visit)
            expect(phone.locator("html")).to_have_attribute("data-background-visit-held", "1")
            phone.get_by_label("我想问").fill(later)
            phone.get_by_role("button", name="提问", exact=True).click()
            answer.get_by_role("button", name="补充情况", exact=True).click()
            supplement.evaluate("node => node.dataset.originalSymptomEditor = '1'")
            phone.locator("#guide-title").focus()
            phone.evaluate("window.releaseBackgroundVisit()")
            expect(phone.locator("html")).to_have_attribute("data-background-visit-released", "1")
            assert phone.locator("html").get_attribute("data-obsolete-visit-read") is None
            expect(supplement).to_have_attribute("data-original-symptom-editor", "1")
            supplement.fill(pending)
            store.replace(doctor, visit, 1, False, {**plan, "instruction": "合成新版出院说明。"}, source)
            archived = phone.get_by_text("查看之前填写的症状", exact=True)
            expect(archived).to_be_focused(timeout=10000)
            archived.press("Enter")
            expect(phone.locator("#previous-symptom-notes")).to_contain_text(later)
            expect(phone.locator("#previous-symptom-notes")).to_contain_text(pending)
            update = phone.get_by_role("button", name="更新计划", exact=True)
            with phone.expect_response(lambda response: response.url == address + "/api/visits/" + visit) as renewed:
                update.click()
            assert renewed.value.ok and renewed.value.json()["revision"] == 2
            expect(update).to_be_enabled(timeout=9000)
            expect(archived).to_be_visible()
            notes = phone.locator("#previous-symptom-notes")
            if not notes.locator("details").evaluate("node => node.open"):
                archived.click()
            report = phone.get_by_label("想告诉护士的变化")
            own_words = "今天另外写了这条合成近况。"
            report.fill(own_words)
            attach = notes.get_by_role("button", name="加到近况草稿", exact=True)
            expect(attach).to_be_visible()
            attach.click()
            composed = own_words + "\n\n之前填写的症状\n" + later + "\n\n" + pending
            expect(report).to_have_value(composed)
            expect(report).to_be_focused()
            expect(attach).to_have_count(0)
            successor = store.login(successor_key)
            assert not store.checkins(successor, visit)["entries"]
            phone.get_by_label("和上次比怎么样？").select_option("same")
            with phone.expect_response(lambda response: response.url.endswith("/checkins")
                                       and response.request.method == "POST") as submitted:
                phone.get_by_role("button", name="提交近况", exact=True).click()
            assert submitted.value.ok and submitted.value.request.post_data_json["separate"] == "1"
            assert [item["body"] for item in store.checkins(successor, visit)["entries"]] == [composed]


@pytest.mark.parametrize("outcome", ["current", "revised"])
def test_patient_can_work_while_the_first_appointment_check_waits(tmp_path, browser, outcome):
    from threading import Event
    from uuid import uuid4

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import read_visit
    from continucare_v2.handoff import HospitalReader

    wait = Event()
    awaiting_hospital = Event()
    requests = []
    slow = False
    day = (local_day() + timedelta(days=4)).isoformat()

    def hospital(*_args):
        requests.append("appointment")
        if slow:
            awaiting_hospital.set()
            assert wait.wait(6)
        return 200, hospital_bundle(day)

    store = PilotStore(tmp_path / "initial-appointment.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    with stub_api(hospital) as upstream:
        reader = HospitalReader(upstream)
        authority = read_visit(reader, "TEST-A")
        for actor in (doctor_id, nurse_id):
            store.set_hospital_scope(actor, authority["namespace"], "TEST-A", "合成首开随访")
        fields = {"kind": "check-appointment", "label": "合成首开随访", "instruction": "合成院内准备原文。",
                  "provenance": "合成院内签署", "contact": "010-55550123", "appointment": day}
        visit = store.publish(doctor, fields, uuid4().hex, authority, nurse=nurse_id)["id"]
        access = store.release_invitation(nurse, visit, 1, uuid4().hex)
        slow = True
        try:
            with (
                voice_browser_server(store.path, None, hospital=reader) as address,
                browser.new_context(viewport={"width": 320, "height": 720}, has_touch=True) as context,
            ):
                page = context.new_page()
                page.goto(address + "/preparation#invite=" + access)
                progress = page.locator("#appointment-verification-notice")
                expect(progress).to_contain_text("正在核对院内预约")
                assert awaiting_hospital.wait(2)
                expect(page.get_by_text("合成院内准备原文。", exact=True)).to_have_count(0)
                expect(page.locator('[data-appointment="time"]')).to_have_count(0)
                page.get_by_role("button", name="复诊在哪儿", exact=True).click()
                expect(progress).to_be_focused()
                assert requests == ["appointment", "appointment"]
                question = page.get_by_label("我想问", exact=True)
                question.fill("慢阻肺随访记录怎么写？")
                page.get_by_role("button", name="提问", exact=True).click()
                expect(page.get_by_role("link", name="慢阻肺随访记录 · 国家卫生健康委")).to_be_visible()
                draft = page.get_by_label("想告诉护士的变化", exact=True)
                text = "合成正在填写的近况，等待期间可以继续。"
                draft.fill(text)
                draft.evaluate("""node => {
                  node.setSelectionRange(2, 8);
                  window.firstOpenDraft = node;
                  window.scrollBy(0, node.getBoundingClientRect().top - 44);
                  window.firstOpenDraftTop = node.getBoundingClientRect().top;
                }""")
                capture(page, "patient-can-write-before-hospital-responds-" + outcome, full_page=False)
                if outcome == "revised":
                    store.replace(doctor, visit, 1, False, {**fields, "instruction": "合成第二版。"}, authority)
                with page.expect_response("**/appointment?revision=1") as completed:
                    wait.set()
                if outcome == "current":
                    assert completed.value.ok
                    expect(page.locator('[data-appointment="time"]')).to_have_text("09:40")
                    assert draft.evaluate("node => Math.abs(node.getBoundingClientRect().top - window.firstOpenDraftTop) < 2")
                else:
                    assert completed.value.status == 409
                    expect(progress).to_contain_text("医院安排有变化")
                    expect(page.locator('[data-appointment="time"]')).to_have_count(0)
                expect(draft).to_be_focused()
                expect(draft).to_have_value(text)
                assert draft.evaluate("node => node === window.firstOpenDraft && node.selectionStart === 2 && node.selectionEnd === 8")
                assert requests == ["appointment", "appointment"]
        finally:
            wait.set()


def test_patient_reads_mainland_followup_sources_when_hospital_is_offline(tmp_path, browser):
    from uuid import uuid4

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import read_visit
    from continucare_v2.handoff import HospitalReader

    day = (local_day() + timedelta(days=4)).isoformat()
    online = True
    reads = []

    def hospital(*_args):
        reads.append("appointment")
        return (200, hospital_bundle(day)) if online else (503, {})

    store = PilotStore(tmp_path / "mainland-reference.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    with stub_api(hospital) as upstream:
        reader = HospitalReader(upstream)
        authority = read_visit(reader, "TEST-A")
        for member in (doctor_id, nurse_id):
            store.set_hospital_scope(member, authority["namespace"], "TEST-A", "合成慢病随访")
        fields = {"kind": "check-appointment", "label": "合成慢病随访", "instruction": "请带上合成资料。",
                  "provenance": "合成院内确认", "contact": "010-55550123，工作日 9–17 点", "appointment": day}
        visit = store.publish(doctor, fields, uuid4().hex, authority, nurse=nurse_id)["id"]
        access = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(access, role="patient")
        online = False
        with (
            voice_browser_server(store.path, None, hospital=reader) as address,
            browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
        ):
            page = context.new_page()
            page.goto(address + "/preparation#invite=" + access)
            field = page.get_by_label("我想问", exact=True)
            heading = page.get_by_role("heading", name="资料与出处", exact=True)
            expect(field).to_be_visible()
            expect(page.locator("#appointment-verification-notice")).to_contain_text("现在无法核对医院预约")
            initial_reads = len(reads)

            def hold_guide():
                page.evaluate("""() => {
                  const load = window.fetch;
                  delete document.documentElement.dataset.syntheticGuideHeld;
                  window.fetch = async (url, options) => {
                    if (!url.endsWith("/guide") || options?.method !== "POST") return load(url, options);
                    window.fetch = load;
                    const response = await load(url, options);
                    return new Promise(resolve => {
                      window.releaseGuideAnswer = () => resolve(response);
                      document.documentElement.dataset.syntheticGuideHeld = "true";
                    });
                  };
                }""")

            def ask(text, *, hold=False):
                field.fill(text)
                page.get_by_role("button", name="提问", exact=True).click()
                if hold:
                    expect(page.locator("html")).to_have_attribute("data-synthetic-guide-held", "true")
                else:
                    expect(heading).to_be_focused()

            first = "慢阻肺随访记录怎么写？"
            ask(first)
            copd = page.get_by_role("link", name="慢阻肺随访记录 · 国家卫生健康委", exact=True)
            expect(copd).to_be_visible()
            expect(copd).to_have_attribute("href", "https://www.nhc.gov.cn/jws/c100073/202409/ad3c2a8221184272872a31ae400ecd37/files/1733998627313_83300.pdf")
            expect(page.get_by_text("35 岁及以上确诊慢阻肺", exact=False)).to_be_visible()
            second = "慢性肾脏病随访记录怎么填？"
            hold_guide()
            ask(second, hold=True)
            checkin = page.get_by_label("想告诉护士的变化", exact=True)
            raw = "原来就在填写的合成近况。"
            checkin.fill(raw)
            checkin.evaluate("node => { window.originalGuideCheckin = node; node.setSelectionRange(3, 7); }")
            page.evaluate("window.releaseGuideAnswer()")
            ckd = page.get_by_role("link", name="慢性肾脏病居家记录 · 国家卫生健康委办公厅", exact=True)
            expect(ckd).to_be_visible()
            expect(checkin).to_be_focused()
            expect(checkin).to_have_value(raw)
            assert checkin.evaluate("node => node === window.originalGuideCheckin && node.selectionStart === 3 && node.selectionEnd === 7")
            expect(page.get_by_text("确诊慢性肾脏病的成年人", exact=False)).to_be_visible()
            expect(copd).not_to_be_visible()
            page.get_by_text(first, exact=True).click()
            expect(copd).to_be_visible()
            pediatric = "我家孩子确诊慢性肾病，随访记录写哪些？"
            ask(pediatric)
            newest = page.locator(".pilot-results .pilot-run").first
            expect(newest.get_by_role("link", name="慢性肾脏病居家记录 · 国家卫生健康委办公厅")).to_have_count(0)
            assert not store.checkins(patient, visit)["entries"]
            assert not store.detail(patient, visit)["task"]["events"]
            assert len(reads) == initial_reads
            capture(page, "mainland-public-references-with-hospital-offline", full_page=False)
            hold_guide()
            ask("我已经核对了到诊地点。", hold=True)
            checked = store.detail(patient, visit)["task"]["checklist"][0]
            assert checked["label"] == "核对到诊地点"
            store.advance(patient, visit, 1, 0, uuid4().hex, "check", checked["id"])
            page.evaluate("window.releaseGuideAnswer()")
            expect(page.locator("#patient-guide-history")).to_contain_text("核对到诊地点，已标记。")
            expect(page.get_by_role("button", name="确认标记已准备")).to_have_count(0)
            assert len(reads) == initial_reads
            saved_question = "我想再了解慢性肾脏病随访记录。"
            page.evaluate("""() => {
              const load = window.fetch;
              window.fetch = async (url, options) => {
                if (!url.endsWith("/guide?revision=1")) return load(url, options);
                window.fetch = load;
                return new Response("{}", {status: 503});
              };
            }""")
            field.fill(saved_question)
            page.get_by_role("button", name="提问", exact=True).click()
            expect(page.get_by_text("连接暂时中断，请重试。", exact=True)).to_be_visible()
            expect(field).to_have_value(saved_question)
            ask(saved_question)
            expect(heading).to_be_visible()
            assert sum(item["question"] == saved_question for item in store.detail(patient, visit)["guide"]) == 1
            assert len(reads) == initial_reads
            delayed = "再想核对一下慢阻肺随访记录怎么写？"
            hold_guide()
            ask(delayed, hold=True)
            store.replace(doctor, visit, 1, False, {**fields, "instruction": "新合成计划准备说明。"}, authority)
            page.evaluate("window.releaseGuideAnswer()")
            expect(page.get_by_role("region", name="近况记录").get_by_role(
                "button", name="打开最新随访安排", exact=True,
            )).to_be_visible()
            expect(page.locator("#patient-guide-history .pilot-results")).to_have_count(0)
            expect(page.get_by_role("button", name="确认标记已准备")).to_have_count(0)
            expect(field).to_have_value(delayed)
            expect(checkin).to_have_value(raw)
            assert len(reads) == initial_reads
            capture(page, "late-guide-cannot-reopen-old-plan-evidence", full_page=False)


def test_patient_reports_new_symptoms_while_a_previous_question_is_still_waiting(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "parallel-communication.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成随访患者", "instruction": "合成准备说明。",
        "provenance": "合成签署", "contact": "010-55550123，工作日 9–17 点",
        "appointment": (local_day() + timedelta(days=4)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite, role="patient")
    original = "合成留言：需要带哪份复诊材料？"
    symptom = "合成近况：今天伤口比昨天更红。"
    change = "昨晚开始，今天变得更明显。"
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as mobile,
        browser.new_context(viewport={"width": 1280, "height": 900}) as desktop,
    ):
        phone = mobile.new_page()
        phone.goto(address + "/preparation#invite=" + invite)
        phone.get_by_role("button", name="给随访护士留言").click()
        phone.get_by_label("想请护士确认什么？").fill(original)
        phone.get_by_role("button", name="确认发送", exact=True).click()
        expect(phone.get_by_role("region", name="协助记录")).to_contain_text(original)
        phone.get_by_label("我想问").fill(symptom)
        phone.get_by_role("button", name="提问", exact=True).click()
        answer = phone.locator("#personal-answer")
        expect(answer).to_contain_text("原留言仍在等回复。可单独报告这次变化。")
        expect(answer.get_by_role("button", name="整理给护士", exact=True)).to_have_count(0)
        expect(answer.get_by_role("link", name="查看随访联系方式", exact=True)).to_be_visible()
        answer.get_by_role("button", name="补充情况", exact=True).click()
        supplement = answer.get_by_label("再补充一点", exact=True)
        supplement.fill(change)
        report = answer.get_by_role("button", name="另报这次近况", exact=True)
        report.click()
        expect(answer.get_by_text("请先把已填写的补充加入说明。")).to_be_focused()
        answer.get_by_role("button", name="加入说明", exact=True).click()
        current_report = phone.get_by_label("想告诉护士的变化")
        capture(phone, "patient-sees-how-to-report-while-a-message-is-waiting", full_page=False)
        report.click()
        expect(current_report).to_be_focused()
        expect(current_report).to_have_value(symptom + "\n\n" + change)
        assert store.checkins(patient, visit)["entries"] == []
        assert [item["detail"] for item in store.detail(patient, visit)["task"]["events"]] == [original]
        phone.get_by_label("和上次比怎么样？").select_option("worse")
        phone.get_by_role("button", name="提交近况", exact=True).click()
        expect(phone.get_by_role("region", name="近况记录")).to_contain_text(symptom)
        nurse_page = desktop.new_page()
        nurse_page.goto(address + "/preparation?visit=" + visit)
        nurse_page.get_by_label("访问码", exact=True).fill(nurse_key)
        nurse_page.get_by_role("button", name="进入工作区", exact=True).click()
        expect(nurse_page.get_by_text(original, exact=True)).to_be_visible()
        expect(nurse_page.get_by_role("region", name="近况记录")).to_contain_text(change)
        assert store.checkins(nurse, visit)["entries"][0]["body"] == symptom + "\n\n" + change
        assert store.detail(nurse, visit)["task"]["status"] == "waiting"
        nurse_page.get_by_label("发给患者的回复").fill("合成回复：请携带材料清单。")
        nurse_page.get_by_role("button", name="发送给患者", exact=True).click()
        phone.bring_to_front()
        expect(answer.get_by_role("button", name="整理给护士", exact=True)).to_be_visible(timeout=8500)
        expect(answer.get_by_text("原留言仍在等回复。可单独报告这次变化。", exact=True)).to_be_hidden()


def test_patient_asks_what_was_saved_without_submitting_current_draft(tmp_path, browser, monkeypatch):
    from datetime import UTC, datetime
    from uuid import uuid4

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader

    store = PilotStore(tmp_path / "patient-asks-history.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成签发医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    appointment = (local_day() + timedelta(days=12)).isoformat()
    source_online = True

    def source(*_args):
        return (200, hospital_bundle(appointment)) if source_online else (503, {})

    with stub_api(source) as upstream:
        reader = HospitalReader(upstream)
        for account in (doctor_id, nurse_id):
            store.set_hospital_scope(account, hospital_namespace(upstream), "TEST-A", "合成随访患者")
        sample = read_visit(reader, "TEST-A")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成随访患者", "instruction": "请带上出院小结。",
            "provenance": "合成院内预约", "contact": "科室联系电话见出院小结", "appointment": appointment,
        }, uuid4().hex, sample, nurse=nurse_id)["id"]
        give = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(give, role="patient")
        old_text = "合成旧记录：昨晚走路后膝盖有点疼。"
        old_at = (datetime.now(UTC) - timedelta(days=8)).isoformat(timespec="milliseconds")
        with monkeypatch.context() as earlier:
            earlier.setattr("continucare_v2.pilot_store.utc_now", lambda: old_at)
            original = store.record_checkin(patient, visit, 1, "same", old_text, uuid4().hex)
        assert store.checkins(patient, visit)["entries"] == []

        with (voice_browser_server(store.path, None, hospital=reader) as address,
              browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context):
            page = context.new_page()
            page.goto(address + "/preparation#invite=" + give)
            question = page.get_by_label("我想问", exact=True)
            expect(question).to_be_visible()
            page.evaluate("""() => {
              const fetchNow = window.fetch;
              let holdHistory = true;
              window.fetch = async (url, options) => {
                if (options?.method === "POST" && String(url).endsWith("/checkins")) {
                  throw new TypeError("synthetic never submitted");
                }
                const response = await fetchNow(url, options);
                if (!holdHistory || !String(url).endsWith("/ask-plan")) return response;
                holdHistory = false;
                return new Promise(resolve => {
                  window.releaseHistory = () => resolve(response);
                  document.documentElement.dataset.historyHeld = "true";
                });
              };
            }""")
            draft_text = "另一段未送到服务的合成近况，只能在这一页显示。"
            draft = page.get_by_label("想告诉护士的变化")
            draft.fill("稍后再补充。")
            source_online = False
            ask_latest = page.get_by_role("button", name="我上次报了什么？", exact=True)
            answer = page.get_by_role("region", name="已提交近况", exact=True)
            ask_latest.click()
            expect(page.locator("html")).to_have_attribute("data-history-held", "true")
            draft.fill(draft_text)
            draft.evaluate("""node => {
              window.originalDraftField = node;
              node.setSelectionRange(2, 6);
            }""")
            page.evaluate("() => window.releaseHistory()")
            expect(answer.get_by_text(old_text, exact=True)).to_be_visible()
            expect(draft).to_be_focused()
            assert draft.evaluate("(node) => node === window.originalDraftField && node.selectionStart === 2 && node.selectionEnd === 6")

            page.get_by_label("和上次比怎么样？").select_option("better")
            page.get_by_role("button", name="提交近况", exact=True).click()
            expect(page.get_by_role("heading", name="提交结果待确认")).to_be_visible()
            ask_latest.click()
            expect(answer).to_contain_text("本次提交还在核对")
            expect(answer).to_contain_text("已保存在随访服务")
            expect(answer.get_by_text(old_text, exact=True)).to_be_visible()
            expect(answer).not_to_contain_text(draft_text)
            expect(draft).to_have_value(draft_text)
            expect(page.get_by_label("和上次比怎么样？")).to_have_value("better")
            expect(ask_latest).to_be_enabled()
            answer.scroll_into_view_if_needed()
            capture(page, "patient-memory-with-unsent-content-and-his-offline", full_page=False)

            with page.expect_response("**/checkins?include=" + original) as historical:
                answer.get_by_role("button", name="查看这条近况", exact=True).click()
            assert historical.value.ok
            row = page.locator("#checkin-" + original)
            expect(row).to_be_focused()
            expect(row).to_contain_text(old_text)

            store.refer_checkin(nurse, visit, original)
            text = "合成署名回复，请告诉我们变化是否持续。"
            store.reply_checkin(doctor, visit, original, text)
            question.fill("那医生回了吗？")
            with page.expect_response("**/ask-plan") as reread:
                page.get_by_role("button", name="提问", exact=True).click()
            assert reread.value.request.post_data_json["report_context"] == original
            expect(answer).to_contain_text("医生已回复这条近况")
            expect(answer).not_to_contain_text(text)
            with page.expect_response("**/checkins/reply-open") as opened:
                answer.get_by_role("button", name="打开这条医生回复", exact=True).click()
            assert opened.value.ok and opened.value.request.post_data_json["checkin"] == original
            expect(row.get_by_text(text, exact=True)).to_be_visible()
            expect(draft).to_have_value(draft_text)
            capture(page, "patient-memory-opens-exact-signed-reply", full_page=False)
            exact_reply = row.locator(".checkin-reply")
            exact_reply.get_by_role("link", name="查看随访科室联系方式", exact=True).click()
            expect(page.locator("#followup-contact")).to_be_focused()
            expect(page.locator("#followup-contact")).to_contain_text("通过医院官方总机联系随访科室")
            exact_reply.get_by_role("link", name="查看提交状态", exact=True).click()
            expect(page.locator("#report-submission")).to_be_focused()
            expect(draft).to_have_value(draft_text)
            with store.tx() as db:
                assert db.execute("SELECT count(*) FROM followup_checkins").fetchone()[0] == 1
                assert db.execute("SELECT count(*) FROM followup_checkin_reply_opens").fetchone()[0] == 1


@pytest.mark.parametrize("lose_receipt", [True, False])
def test_patient_can_answer_a_specific_signed_report_reply_while_another_arrives(browser, cadence, lose_receipt):
    from uuid import uuid4

    from test_voice import SyntheticVoice

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成署名医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成交班护士", "nurse")
    _, terminal_key = store.issue_staff("合成医院终端", "terminal")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    first = move(0, 7).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成回复补充病例", "instruction": "合成准备材料。",
        "provenance": "合成署名", "contact": "010-55550123", "appointment": (first + timedelta(days=6)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite)
    a, b = "合成回复 A。停下来后，过了多久才缓过来？", "合成回复 B。请告诉我们什么时候开始的。"
    supplement_text = "大约三分钟。"
    anchor_a = store.record_checkin(patient, visit, 1, "same", "周末步行中途停了一下。", uuid4().hex, separate=True)
    anchor_b = store.record_checkin(patient, visit, 1, "better", "第二段合成记录。", uuid4().hex, separate=True)
    store.refer_checkin(nurse, visit, anchor_a)
    store.refer_checkin(nurse, visit, anchor_b)
    store.reply_checkin(doctor, visit, anchor_a, a)
    scheduler.sign(doctor, visit, fields)
    store.detail(patient, visit)
    move(1, 10)
    before = store.checkins(patient, visit)
    voice = SyntheticVoice()
    errors = []
    with (
        voice_browser_server(store.path, voice) as address,
        browser.new_context(viewport={"width": 320 if lose_receipt else 390, "height": 844}, has_touch=True) as phone,
    ):
        phone.add_init_script("(" + SYNTHETIC_MIC + ")()")
        page = phone.new_page()
        page.on("pageerror", lambda problem: errors.append(str(problem)))
        page.goto(address + "/preparation#invite=" + invite)

        page.get_by_role("button", name="给随访护士留言").click()
        page.get_by_label("想请护士确认什么？").fill("这个周末怎么联系科室？")
        if not lose_receipt:
            page.evaluate("""() => {
              const load = window.fetch;
              window.fetch = async (url, options) => {
                const response = await load(url, options);
                if (options?.method || !url.endsWith("/checkins")) return response;
                window.fetch = load;
                return new Promise(resolve => {
                  window.syntheticFinishQuestionRead = () => resolve(response);
                  document.documentElement.dataset.questionReadHeld = "yes";
                });
              };
            }""")
        with page.expect_response("**/action") as question:
            page.get_by_role("button", name="确认发送", exact=True).click()
        assert question.value.ok
        notice = page.locator("#patient-report-reply-notice")
        view_reply = notice.get_by_role("button", name="查看近况回复")
        if not lose_receipt:
            expect(page.locator("html")).to_have_attribute("data-question-read-held", "yes")
            expect(view_reply).to_be_disabled()
            page.evaluate("window.syntheticFinishQuestionRead()")
        expect(view_reply).to_be_enabled()
        draft_text = "另有一条还没提交的合成近况。"
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill(draft_text)
        page.get_by_label("和上次比怎么样？").select_option("better")

        view_reply.click()
        original = page.locator("#report-reply-" + anchor_a)
        expect(original).to_be_focused()
        original.get_by_role("button", name="就这条回复补充", exact=True).click()
        editor = original.get_by_label("想补充什么？", exact=True)
        expect(editor).to_be_focused()
        if lose_receipt:
            editor.fill(supplement_text)
        else:
            original.get_by_role("button", name="语音输入", exact=True).click()
            with page.expect_response("**/voice/1/checkin") as spoken:
                original.get_by_role("button", name="停止并转写").click()
            assert spoken.value.ok and spoken.value.json()["text"] == voice.text
            expect(editor).to_have_value("")
            original.get_by_label("核对转写文字").fill(supplement_text)
            original.get_by_role("button", name="插入草稿").click()
            expect(editor).to_have_value(supplement_text)
        editor.evaluate("node => { node.setSelectionRange(1, 3); window.originalSupplement = node; }")
        store.reply_checkin(doctor, visit, anchor_b, b)
        expect(notice.get_by_text("医生回复了你的近况", exact=True)).to_be_visible(timeout=8500)
        expect(notice).to_have_attribute("data-reply", "report-reply-" + anchor_b)
        expect(editor).to_be_focused()
        assert editor.evaluate("node => node === window.originalSupplement && node.selectionStart === 1 && node.selectionEnd === 3")
        capture(page, "patient-edits-supplement-under-exact-signed-reply", full_page=False)
        interrupt_report(page, "/checkins", lose_receipt=lose_receipt)

        def report_post(response):
            return response.request.method == "POST" and response.url.endswith("/checkins")

        send_supplement = original.get_by_role("button", name="发送补充", exact=True)
        expect(send_supplement).to_be_enabled()
        with page.expect_response(report_post) as sent:
            send_supplement.click()
        payload = sent.value.request.post_data_json
        assert payload["reply_checkin"] == anchor_a and payload["reply_amendment"] == ""
        assert payload["separate"] == "1" and "prepared_day" not in payload
        recovered = page.get_by_role("region", name="本次补充提交")
        expect(recovered).to_be_focused()
        capture(page, "patient-checks-supplement-receipt", full_page=False)
        if lose_receipt:
            with page.expect_response(report_post) as replay:
                recovered.get_by_role("button", name="重试这次提交").click()
            assert replay.value.request.post_data_json == payload
        else:
            with page.expect_response(lambda reply: reply.url.endswith("/checkins") and reply.request.method == "GET"):
                recovered.get_by_role("button", name="重新读取近况").click()
        after = store.checkins(patient, visit)
        assert after["counts"] == before["counts"]
        assert after["cadence"]["today"]["stage"] == before["cadence"]["today"]["stage"] == "due"
        children = [entry for entry in after["entries"] if entry.get("reply_context")]
        assert len(children) == 1 and children[0]["body"] == supplement_text and children[0]["reply_context"]["checkin"] == anchor_a
        checkin = children[0]["id"]
        expect(page.locator("#checkin-" + checkin)).to_be_focused()
        expect(draft).to_have_value(draft_text)
        expect(page.get_by_label("和上次比怎么样？")).to_have_value("better")
        expect(page.get_by_text("这个周末怎么联系科室？", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        def read_staff(key, width, role):
            with browser.new_context(viewport={"width": width, "height": 844}) as desktop:
                staff = desktop.new_page()
                staff.on("pageerror", lambda problem: errors.append(str(problem)))
                staff.goto(address + ("/preparation" if role == "terminal" else "/preparation?visit=" + visit))
                staff.get_by_label("访问码", exact=True).fill(key)
                staff.get_by_role("button", name="进入工作区").click()
                if role == "terminal":
                    expect(staff.get_by_role("heading", name="医院随访终端", exact=True)).to_be_visible()
                    assert a not in staff.locator("body").inner_text()
                    assert supplement_text not in staff.locator("body").inner_text()
                    return
                row = staff.locator("#checkin-" + checkin)
                expect(row.get_by_text(supplement_text, exact=True)).to_be_visible()
                row.get_by_text("查看对应医生原回复", exact=True).click()
                expect(row.get_by_text("周末步行中途停了一下。", exact=True)).to_be_visible(timeout=2500)
                expect(row.get_by_text("第二段合成记录。", exact=True)).to_have_count(0)
                expect(row.get_by_text(a, exact=True)).to_be_visible()
                expect(row.get_by_text(b, exact=True)).to_have_count(0)
                expect(row.get_by_text("合成署名医生 · 医生回复", exact=True)).to_be_visible()
                if role == "nurse":
                    with staff.expect_response("**/checkins/refer") as handed:
                        row.get_by_role("button", name="转交这条补充").click()
                    assert handed.value.ok
                    expect(row.get_by_text("已转给负责医生", exact=True)).to_be_visible()
                    expect(row.get_by_text(a, exact=True)).to_be_visible()
                capture(staff, role + "-sees-patient-answer-and-original-question", full_page=False)

        read_staff(nurse_key, 390, "nurse")
        read_staff(doctor_key, 1360, "doctor")
        read_staff(terminal_key, 1440, "terminal")
    assert not errors


def test_patient_uses_the_requested_shanghai_date_and_keeps_the_unsigned_draft(browser, cadence, monkeypatch):
    from uuid import uuid4

    _, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成署名医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    first = move(0, 20, 30).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成按日查询", "instruction": "合成准备说明。",
        "provenance": "合成签署", "contact": "科室电话见出院材料。",
        "appointment": (first + timedelta(days=5)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    patient = store.login(invite)
    store.record_checkin(patient, visit, 1, "same", "合成前天较早的近况。", uuid4().hex)
    move(0, 23, 55)
    oldest = "合成前天 23:55 提交的近况。"
    last_before_midnight = store.record_checkin(patient, visit, 1, "same", oldest, uuid4().hex)
    move(1, 0, 5)
    yesterday = "合成昨天凌晨提交的近况。"
    saved_yesterday = store.record_checkin(patient, visit, 1, "same", yesterday, uuid4().hex)
    store.refer_checkin(nurse, visit, saved_yesterday)
    reply = "合成医生署名的原回复，请告诉我们变化有没有持续。"
    store.reply_checkin(doctor, visit, saved_yesterday, reply)
    move(2, 0, 10)
    today = "合成今天最新的近况。"
    saved_today = store.record_checkin(patient, visit, 1, "same", today, uuid4().hex)
    draft_text = "正在写的合成草稿，尚未提交。"

    def no_external_queries(*_args, **_kwargs):
        raise AssertionError("Dated patient records are read from this follow-up only")

    monkeypatch.setattr("continucare_v2.pilot.HospitalReader.read", no_external_queries)
    monkeypatch.setattr("continucare_v2.pilot.CareHarness.inquire", no_external_queries)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 844}, has_touch=True, locale="zh-CN") as phone,
    ):
        page = phone.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        draft = page.get_by_label("想告诉护士的变化", exact=True)
        draft.fill(draft_text)
        query = page.get_by_label("我想问", exact=True)

        def ask(text):
            query.fill(text)
            with page.expect_response("**/ask-plan") as outcome:
                page.get_by_role("button", name="提问", exact=True).click()
            assert outcome.value.ok
            expect(page.get_by_role("button", name="提问", exact=True)).to_be_enabled()
            return outcome.value

        answer = page.get_by_role("region", name="已提交近况", exact=True)
        assert ask("我上次报了什么？").json()["checkin_memory"]["id"] == saved_today
        expect(answer.get_by_text(today, exact=True)).to_be_visible()
        dated = ask("我昨天提交的近况是什么？")
        assert dated.request.post_data_json["report_context"] == saved_today
        assert dated.json()["checkin_day"] == (first + timedelta(days=1)).isoformat()
        assert dated.json()["checkin_memory"]["id"] == saved_yesterday
        then = first + timedelta(days=1)
        exact_day = ask(f"{then.month}月{then.day}号我报了啥？")
        assert exact_day.json()["checkin_day"] == then.isoformat()
        assert exact_day.json()["checkin_memory"]["id"] == saved_yesterday
        days_ago = ask("一天前我报了啥？")
        assert days_ago.json()["checkin_day"] == then.isoformat()
        assert days_ago.json()["checkin_memory"]["id"] == saved_yesterday
        week = "上周" if then.weekday() == 6 else "这周"
        asked_week_day = ask(f"{week}{'一二三四五六日'[then.weekday()]}我报了啥？")
        assert asked_week_day.json()["checkin_day"] == then.isoformat()
        assert asked_week_day.json()["checkin_memory"]["id"] == saved_yesterday
        expect(answer.get_by_text(yesterday, exact=True)).to_be_visible()
        expect(answer).not_to_contain_text(today)
        expect(answer).not_to_contain_text(draft_text)
        expect(draft).to_have_value(draft_text)
        previous = ask("那医生回了吗？")
        assert previous.request.post_data_json["report_context"] == saved_yesterday
        assert previous.json()["checkin_memory"]["status"] == "replied"
        with page.expect_response("**/checkins/reply-open") as opened:
            answer.get_by_role("button", name="打开这条医生回复", exact=True).click()
        assert opened.value.request.post_data_json["checkin"] == saved_yesterday
        signed = page.locator("#checkin-" + saved_yesterday + " .checkin-reply")
        expect(signed).to_contain_text(reply)
        expect(signed).to_contain_text("合成署名医生")
        expect(draft).to_have_value(draft_text)

        assert ask("需要带什么？").json()["answer"] == "合成准备说明。"
        focus = page.get_by_role("group", name="正在查看的近况", exact=True)
        expect(focus).to_contain_text("00:05", timeout=2_500)
        assert ask("医生回了吗？").json()["checkin_choice"]
        specific = ask("这条近况医生回复了吗？")
        assert specific.request.post_data_json["report_focus"] == saved_yesterday
        assert specific.json()["checkin_memory"]["id"] == saved_yesterday
        pivot = ask("我刚才填了什么但没提交？医生回了吗？").json()["replies"]
        assert pivot[0]["checkin_draft"] and pivot[1]["checkin_choice"]
        expect(focus).to_have_count(0)

        assert ask("我昨天提交了什么近况？").json()["checkin_memory"]["id"] == saved_yesterday
        empty_day = first - timedelta(days=1)
        assert ask(f"{empty_day.isoformat()}我提交了什么近况？").json()["checkin_memory"] is None
        expect(focus).to_have_count(0)
        assert ask("这条近况医生回复了吗？").json()["checkin_choice"]

        relative = ask("前天报了什么？").json()
        options = ask(f"{first.year}年{first.month}月{first.day}日我提交了什么近况？").json()
        assert options["checkin_day"] == first.isoformat()
        assert options["checkin_options"] == relative["checkin_options"]
        assert options["checkin_options"][0]["id"] == last_before_midnight
        choices = page.get_by_role("region", name="该日提交的近况")
        times = choices.get_by_role("button")
        expect(times).to_have_count(2)
        expect(times.first).to_contain_text("23:55")
        assert times.first.bounding_box()["height"] >= 44
        capture(page, "patient-chooses-submission-by-shanghai-day", full_page=False)
        with page.expect_response("**/ask-plan") as selected:
            times.first.click()
        assert selected.value.request.post_data_json["report_context"] == last_before_midnight
        expect(answer.get_by_text(oldest, exact=True)).to_be_visible()
        assert ask("那医生回了吗？").json()["checkin_memory"]["id"] == last_before_midnight
        focus.get_by_role("button", name="结束追问", exact=True).click()
        expect(query).to_be_focused()
        assert ask("这条近况医生回复了吗？").json()["checkin_choice"]
        assert ask("我最近提交的近况是什么？").json()["checkin_memory"]["id"] == saved_today
        expect(focus).to_contain_text("00:10")
        store.replace(doctor, visit, 1, False, {
            "kind": "check-appointment", "label": "合成按日查询", "instruction": "合成新版准备说明。",
            "provenance": "合成重签署", "contact": "科室电话见出院材料。",
            "appointment": (first + timedelta(days=5)).isoformat(),
        })
        expect(focus).to_have_count(0, timeout=8_500)
        expect(draft).to_have_value(draft_text)
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins").fetchone()[0] == 4
            assert db.execute("SELECT count(*) FROM followup_checkin_reply_opens").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM guide_runs").fetchone()[0] == 0


def test_patient_compares_the_paper_slot_and_keeps_it_when_his_is_down(tmp_path, browser):
    from uuid import uuid4

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader

    store = PilotStore(tmp_path / "paper-appointment.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=4)).isoformat()
    reachable = True

    def upstream(*_args):
        return (200, hospital_bundle(day)) if reachable else (503, {})

    with stub_api(upstream) as address:
        reader = HospitalReader(address)
        for identity in (doctor_id, nurse_id):
            store.set_hospital_scope(identity, hospital_namespace(address), "TEST-A", "合成病人")
        source = read_visit(reader, "TEST-A")
        visit = store.publish(doctor, {
            "kind": "check-appointment", "label": "合成病人", "instruction": "请带上出院小结。",
            "provenance": "院内预约", "contact": "在出院小结查看科室电话", "appointment": day,
        }, uuid4().hex, source, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        with (voice_browser_server(store.path, None, hospital=reader) as service,
              browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context):
            phone = context.new_page()
            phone.add_init_script("""(() => {
              const load = window.fetch;
              window.fetch = async (url, options) => {
                const response = await load(url, options);
                if (!url.includes('/appointment?revision=1')) return response;
                window.fetch = load;
                return new Promise(resolve => {
                  window.syntheticConfirmOpening = () => resolve(response);
                  document.documentElement.dataset.openingAppointmentHeld = "yes";
                });
              };
            })()""")
            phone.goto(service + "/preparation#invite=" + invite)
            query = phone.get_by_label("我想问", exact=True)
            expect(phone.locator("html")).to_have_attribute("data-opening-appointment-held", "yes")
            phone.get_by_role("button", name="复诊在哪儿", exact=True).click()
            expect(phone.locator("#appointment-verification-notice")).to_be_focused()
            with phone.expect_response("**/ask-plan") as asked:
                phone.evaluate("window.syntheticConfirmOpening()")
            assert asked.value.ok
            expect(phone.locator("#personal-answer")).to_contain_text("09:40")
            query.fill("原来还想问出院小结的事。")
            panel = phone.locator("#paper-appointment-check")
            panel.get_by_text("核对纸面安排", exact=True).click()
            paper_day = panel.get_by_label("纸面复诊日期")
            paper_time = panel.get_by_label("纸面报到时间")
            paper_day.fill(day)
            paper_time.fill("10:05")
            compare = panel.get_by_role("button", name="核对填写的项目", exact=True)
            with phone.expect_response("**/compare-paper") as checked:
                compare.click()
            assert checked.value.ok
            assert checked.value.request.post_data_json == {"day": day, "time": "10:05", "place": "", "revision": "1"}
            result = panel.get_by_role("status")
            expect(result).to_contain_text("报到时间有差别")
            expect(result).to_contain_text("照纸填写")
            expect(result).to_contain_text("10:05")
            expect(result).to_contain_text("院内已核对")
            expect(result).to_contain_text("09:40")
            expect(result.get_by_role("link", name="联系随访科室")).to_be_visible()
            expect(query).to_have_value("原来还想问出院小结的事。")
            expect(compare).to_be_enabled()
            result.scroll_into_view_if_needed()
            capture(phone, "paper-and-hospital-time-differ", full_page=False)

            reachable = False
            compare.click()
            expect(result).to_contain_text("当前复诊安排暂时无法核对")
            expect(result).not_to_contain_text("09:40")
            expect(phone.locator('[data-appointment="time"]')).to_be_hidden()
            expect(phone.locator("#personal-answer-slot")).not_to_contain_text("09:40")
            expect(query).to_have_value("原来还想问出院小结的事。")
            expect(paper_time).to_have_value("10:05")
            expect(paper_day).to_have_value(day)
            expect(compare).to_be_enabled()
            result.scroll_into_view_if_needed()
            capture(phone, "paper-kept-during-hospital-outage", full_page=False)
            result.get_by_role("link", name="联系随访科室").click()
            expect(phone.locator("#followup-contact")).to_be_focused()

            opened_during_outage = context.new_page()
            opened_during_outage.goto(service + "/preparation")
            cold_panel = opened_during_outage.locator("#paper-appointment-check")
            cold_panel.get_by_text("核对纸面安排", exact=True).click()
            cold_panel.get_by_label("纸面报到时间").fill("09:40")
            expect(opened_during_outage.get_by_role("group", name="我的准备进度")).to_have_count(0)
            expect(opened_during_outage.locator(".patient-instruction")).to_have_count(0)
            reachable = True
            cold_panel.get_by_role("button", name="核对填写的项目").click()
            expect(cold_panel.get_by_role("status")).to_contain_text("已填写的项目相符")
            expect(opened_during_outage.get_by_role("group", name="我的准备进度")).to_be_visible()
            expect(opened_during_outage.locator(".patient-instruction")).to_contain_text("请带上出院小结。")
            expect(opened_during_outage.locator('[data-appointment="time"]')).to_have_text("09:40")
            opened_during_outage.close()
            phone.bring_to_front()
            paper_time.fill("09:40")
            expect(result).to_be_hidden()
            compare.click()
            expect(result).to_contain_text("已填写的项目相符")
            expect(phone.locator('[data-appointment="time"]')).to_have_text("09:40")
            expect(phone.locator('[data-appointment="time"]')).to_be_visible()
            expect(phone.locator("#followup-appointment-source")).to_have_text("已核对院内预约")
            expect(phone.get_by_role("group", name="我的准备进度")).to_be_visible()
            expect(phone.locator(".patient-instruction")).to_contain_text("请带上出院小结。")

            expect(compare).to_be_enabled()
            phone.evaluate("""() => {
              const fetchNow = window.fetch;
              window.fetch = (url, options) => {
                if (!String(url).endsWith("/compare-paper")) return fetchNow(url, options);
                window.fetch = fetchNow;
                return new Promise(resolve => {
                  window.sendPaperAfterRevision = () => resolve(fetchNow(url, options));
                  document.documentElement.dataset.paperHeld = "1";
                });
              };
            }""")
            compare.click()
            expect(phone.locator("html")).to_have_attribute("data-paper-held", "1")
            store.replace(doctor, visit, 1, False, {
                "kind": "check-appointment", "instruction": "合成新版准备说明。",
                "provenance": "已重新核对院内预约", "contact": "科室联系方式见出院小结", "appointment": day,
            }, source)
            with phone.expect_response("**/compare-paper") as invalidated:
                phone.evaluate("() => window.sendPaperAfterRevision()")
            assert invalidated.value.status == 409 and invalidated.value.request.post_data_json["revision"] == "1"
            expect(panel.get_by_text("核对纸面安排", exact=True)).to_be_focused()
            expect(panel.get_by_role("status")).to_contain_text("安排刚更新")
            expect(paper_time).to_have_value("09:40")
            expect(query).to_have_value("原来还想问出院小结的事。")
            expect(result).not_to_contain_text("已填写的项目相符")
            assert store.detail(patient, visit)["task"]["events"] == []
            assert store.checkins(patient, visit)["entries"] == []


def test_terminal_authorizes_a_pair_once_and_can_recover_a_lost_receipt_without_regranting(tmp_path, browser):
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle
    from test_terminal_scope_pair import active_grants

    from continucare_v2.discharge import hospital_namespace
    from continucare_v2.handoff import HospitalReader

    store = PilotStore(tmp_path / "terminal-pair-browser.sqlite")
    _, terminal_key = store.issue_staff("合成名册终端", "terminal")
    doctor_id, doctor_key = store.issue_staff("合成随访医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成接手护士", "nurse")
    day = (local_day() + timedelta(days=3)).isoformat()
    reads = []

    def appointment(*args):
        reads.append(args)
        return 200, hospital_bundle(day)

    with stub_api(appointment) as source:
        namespace = hospital_namespace(source)
        with (
            voice_browser_server(store.path, None, hospital=HospitalReader(source)) as address,
            browser.new_context(viewport={"width": 320, "height": 780}) as terminal_context,
            browser.new_context(viewport={"width": 390, "height": 844}) as doctor_context,
            browser.new_context(viewport={"width": 390, "height": 844}) as nurse_context,
        ):
            terminal = terminal_context.new_page()
            terminal.goto(address + "/preparation")
            terminal.get_by_label("访问码", exact=True).fill(terminal_key)
            terminal.get_by_role("button", name="进入工作区").click()
            terminal.get_by_text("为同一位患者授权医生和护士", exact=True).click()
            pair = terminal.locator("#terminal-scope-pair")
            subject = pair.get_by_label("本次授权的院内患者标识")
            label = pair.get_by_label("本次授权的患者显示名")
            check = pair.get_by_role("checkbox", name="我已在院内核对患者与这两名医护")
            save = pair.get_by_role("button", name="保存两人授权")
            status = pair.get_by_role("status")

            def fill():
                subject.fill("TEST-A")
                label.fill("合成同组患者")
                pair.get_by_label("授权给哪位随访医生").select_option(label="合成随访医生")
                pair.get_by_label("授权给哪位随访护士").select_option(label="合成接手护士")

            fill()
            expect(check).not_to_be_checked()
            check.check()
            assert terminal.evaluate("document.documentElement.scrollWidth <= innerWidth")
            terminal.evaluate("document.documentElement.style.fontSize='200%'")
            assert terminal.evaluate("document.documentElement.scrollWidth <= innerWidth")
            terminal.evaluate("document.documentElement.style.fontSize=''")
            store.set_hospital_scope(nurse_id, namespace, "TEST-A", "合成同组患者")
            store.set_hospital_scope(nurse_id, namespace, "TEST-A", "")
            with terminal.expect_response("**/api/terminal/scope-team") as stale:
                save.click()
            assert stale.value.status == 409
            expect(status).to_contain_text("名册已有变化")
            expect(check).not_to_be_checked()
            expect(subject).to_have_value("TEST-A")
            expect(label).to_have_value("合成同组患者")
            assert not active_grants(store, namespace, "TEST-A")

            check.check()
            store.set_hospital_scope(nurse_id, namespace, "TEST-A", "")
            with terminal.expect_response("**/api/terminal") as newer_roster:
                terminal.get_by_role("button", name="立即更新", exact=True).click()
            assert newer_roster.value.ok
            expect(check).not_to_be_checked()
            expect(subject).to_have_value("TEST-A")
            expect(pair.get_by_label("授权给哪位随访护士")).to_have_value(nurse_id)
            assert not active_grants(store, namespace, "TEST-A")
            check.check()
            terminal.evaluate("""() => {
              const original = window.fetch;
              window.fetch = async (url, options) => {
                const response = await original(url, options);
                if (!String(url).endsWith("/api/terminal/scope-team") || !response.ok) return response;
                window.fetch = original;
                throw new TypeError("synthetic dropped one acknowledgment after commit");
              };
            }""")
            with terminal.expect_response("**/api/terminal/scope-team") as first:
                save.click()
            assert first.value.ok
            expect(status).to_contain_text("授权结果待确认")
            assert set(active_grants(store, namespace, "TEST-A")) == {doctor_id, nurse_id}
            store.set_hospital_scope(nurse_id, namespace, "TEST-A", "")
            with terminal.expect_response("**/api/terminal/scope-team") as replay:
                pair.get_by_role("button", name="核对本次授权").click()
            assert replay.value.request.post_data_json == first.value.request.post_data_json
            assert replay.value.json()["current"] is False
            expect(status).to_contain_text("原提交已保存。之后有授权变更")
            assert set(active_grants(store, namespace, "TEST-A")) == {doctor_id}

            fill()
            check.check()
            save.click()
            expect(status).to_contain_text("所选医生和护士的名册授权已保存")
            assert reads == []
            capture(terminal, "terminal-saved-explicit-pair-with-one-patient-entry", full_page=False)
            doctor = doctor_context.new_page()
            doctor.goto(address + "/preparation")
            doctor.get_by_label("访问码", exact=True).fill(doctor_key)
            doctor.get_by_role("button", name="进入工作区").click()
            doctor.get_by_label("随访名册").select_option(label="合成同组患者")
            doctor.get_by_role("button", name="读取院内预约").click()
            doctor.locator("#hospital-nurse").select_option(label="合成接手护士")
            doctor.get_by_label("给患者的准备说明", exact=True).fill("携带出院小结。")
            doctor.get_by_label("随访电话与接听时段", exact=True).fill("010-55550123")
            with doctor.expect_response("**/api/hospital/publish") as signed:
                doctor.get_by_role("button", name="签署并交给护士", exact=True).click()
            assert signed.value.status == 201
            nurse = nurse_context.new_page()
            nurse.goto(address + "/preparation")
            nurse.get_by_label("访问码", exact=True).fill(nurse_key)
            nurse.get_by_role("button", name="进入工作区").click()
            expect(nurse.get_by_role("button", name="合成同组患者", exact=False)).to_be_visible()
            capture(nurse, "nurse-receives-the-signed-case-after-pair-authorization", full_page=False)


def test_doctor_selects_a_hospital_appointment_and_keeps_the_draft_on_a_stale_proof(tmp_path, browser):
    from threading import Event

    from test_handoff_review import stub_api
    from test_hospital_selection import hospital_item

    from continucare_v2.discharge import hospital_namespace
    from continucare_v2.handoff import HospitalReader
    from continucare_v2.handoff_bench import bundle

    store = PilotStore(tmp_path / "named-appointment.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成随访医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成接手护士", "nurse")
    day = (local_day() + timedelta(days=3)).isoformat()
    long_reference = "EARLY-" + "a" * 58
    first = hospital_item(long_reference, day, "09:10", "合成骨科")
    later = hospital_item("B-TO-SIGN", day, "14:35", "合成心内科")
    same_slot = hospital_item("C-OTHER", day, "14:35", "合成肾内科")
    source = bundle(later, same_slot, first)
    arrived, release = Event(), Event()
    hold_read = False

    def upstream(*_args):
        if hold_read:
            arrived.set()
            assert release.wait(5)
        return 200, source

    with stub_api(upstream) as hospital:
        for staff in (doctor_id, nurse_id):
            store.set_hospital_scope(staff, hospital_namespace(hospital), "TEST-A", "合成多预约患者")
        with (
            voice_browser_server(store.path, None, hospital=HospitalReader(hospital)) as address,
            browser.new_context(viewport={"width": 320, "height": 780}) as desk,
            browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as mobile,
            browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as patient_context,
        ):
            doctor = desk.new_page()
            doctor.goto(address + "/preparation")
            doctor.get_by_label("访问码", exact=True).fill(doctor_key)
            doctor.get_by_role("button", name="进入工作区").click()
            doctor.get_by_label("随访名册").select_option(label="合成多预约患者")
            read = doctor.get_by_role("button", name="读取院内预约", exact=True)
            read.click()
            heading = doctor.get_by_role("heading", name="选择本次随访的院内预约")
            expect(heading).to_be_focused()
            radios = doctor.get_by_role("radio")
            expect(radios).to_have_count(3)
            assert radios.evaluate_all("(nodes) => nodes.every(node => !node.checked)")
            assert doctor.evaluate("document.documentElement.scrollWidth <= innerWidth")
            doctor.evaluate("document.documentElement.style.setProperty('font-size','200%','important')")
            assert doctor.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)") >= 32
            assert doctor.evaluate("document.documentElement.scrollWidth <= innerWidth")
            doctor.evaluate("document.documentElement.style.removeProperty('font-size')")
            capture(doctor, "doctor-sees-unticked-and-distinguished-his-appointments", full_page=False)
            radios.first.focus()
            doctor.keyboard.press("ArrowDown")
            expect(doctor.get_by_role("radio", name="合成心内科", exact=False)).to_be_checked()
            doctor.get_by_role("button", name="核对这条预约").click()
            chosen = doctor.get_by_role("heading", name="核对即将发给患者的安排")
            expect(chosen).to_be_focused()
            note = doctor.get_by_label("给患者的准备说明", exact=True)
            phone = doctor.get_by_label("随访电话与接听时段")
            note.fill("请携带出院小结。")
            phone.fill("010-55550123，工作日")
            recipient = doctor.locator("#hospital-nurse")
            recipient.select_option(label="合成接手护士")

            hold_read = True
            with doctor.expect_response("**/api/hospital/preview"):
                read.click()
                try:
                    assert arrived.wait(3)
                    expect(note).to_be_visible()
                    note.fill("请携带出院小结和检查单。")
                    note.focus()
                    note.evaluate("(node) => node.setSelectionRange(2, 5)")
                finally:
                    hold_read = False
                    release.set()
            expect(note).to_be_focused()
            assert note.evaluate("(node) => [node.selectionStart, node.selectionEnd]") == [2, 5]

            later["resource"]["specialty"] = [{"text": "合成心内专病门诊"}]
            publish = doctor.get_by_role("button", name="签署并交给护士")
            with doctor.expect_response("**/api/hospital/publish") as stale:
                publish.click()
            assert stale.value.status == 409 and stale.value.json()["code"] == "appointment_choice_changed"
            expect(publish).to_have_count(0)
            read.click()
            expect(heading).to_be_focused()
            doctor.get_by_role("radio", name="合成心内专病门诊", exact=False).check()
            doctor.get_by_role("button", name="核对这条预约").click()
            expect(note).to_have_value("请携带出院小结和检查单。")
            expect(phone).to_have_value("010-55550123，工作日")
            expect(recipient.locator("option:checked")).to_have_text("合成接手护士")
            capture(doctor, "doctor-signs-a-reread-appointment-with-draft-intact", full_page=False)
            with doctor.expect_response("**/api/hospital/publish") as signed:
                publish.click()
            assert signed.value.status == 201
            assert signed.value.request.post_data_json["reference"] == "Appointment/B-TO-SIGN"
            visit = signed.value.json()["id"]
            nurse = mobile.new_page()
            nurse.goto(address + "/preparation?visit=" + visit)
            nurse.get_by_label("访问码", exact=True).fill(nurse_key)
            nurse.get_by_role("button", name="进入工作区").click()
            nurse.get_by_role("button", name="生成患者邀请").click()
            invitation = nurse.get_by_label("患者邀请链接").input_value()

            patient = patient_context.new_page()
            patient.goto(invitation)
            expect(patient.get_by_text("14:35", exact=True)).to_be_visible()
            expect(patient.get_by_text("请携带出院小结和检查单。", exact=True)).to_be_visible()
            expect(patient.get_by_text("09:10", exact=True)).to_have_count(0)
            expect(patient.get_by_text("Appointment/B-TO-SIGN", exact=True)).to_have_count(0)
            later["resource"]["status"] = "cancelled"
            patient.get_by_role("button", name="更新计划", exact=True).click()
            expect(patient.get_by_text("14:35", exact=True)).to_have_count(0)
            capture(patient, "patient-does-not-inherit-another-appointment-at-the-same-time", full_page=False)


def test_doctor_can_review_another_hospital_appointment_number_for_the_same_followup(tmp_path, browser):
    from uuid import uuid4

    from test_handoff_review import stub_api

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader
    from continucare_v2.handoff_bench import appointment, bundle

    store = PilotStore(tmp_path / "rebooking.sqlite")
    doctor_id, doctor_key = store.issue_staff("合成改约医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成改约护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = (local_day() + timedelta(days=3)).isoformat()
    old = appointment("PAGE-OLD", patient="TEST-A", start=day + "T09:40:00+08:00")
    source = bundle(old)
    reachable = True

    def hospital(*_args):
        return (200, source) if reachable else (503, {})

    with stub_api(hospital) as upstream:
        namespace = hospital_namespace(upstream)
        for account in (doctor_id, nurse_id):
            store.set_hospital_scope(account, namespace, "TEST-A", "合成改约患者")
        reader = HospitalReader(upstream)
        authority = read_visit(reader, "TEST-A")
        data = {"kind": "check-appointment", "label": "合成改约患者", "instruction": "合成原准备说明。",
                "provenance": "院内预约 · " + authority["reference"], "appointment": day,
                "contact": "010-55550123"}
        visit = store.publish(doctor, data, uuid4().hex, authority, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        with (
            voice_browser_server(store.path, None, hospital=reader) as address,
            browser.new_context(viewport={"width": 390, "height": 844}) as mobile,
            browser.new_context(viewport={"width": 1280, "height": 900}) as desktop,
        ):
            phone = mobile.new_page()
            phone.goto(address + "/preparation#invite=" + invite)
            expect(phone.get_by_text("09:40", exact=True)).to_be_visible()
            reachable = False
            phone.get_by_role("button", name="更新计划", exact=True).click()
            expect(phone.get_by_text("09:40", exact=True)).to_have_count(0)
            phone.get_by_role("button", name="给随访护士留言").click()
            phone.get_by_label("想请护士确认什么？").fill("合成改约留言。")
            phone.get_by_role("button", name="确认发送", exact=True).click()
            expect(phone.get_by_role("region", name="协助记录")).to_contain_text("合成改约留言。")
            old["resource"]["status"] = "cancelled"
            replacement = appointment("PAGE-NEW", patient="TEST-A", start=day + "T11:25:00+08:00")
            replacement["resource"]["participant"][1]["actor"]["display"] = "合成新院区门诊"
            source, reachable = bundle(old, replacement), True
            desk = desktop.new_page()
            desk.goto(address + "/preparation?visit=" + visit)
            desk.get_by_label("访问码", exact=True).fill(doctor_key)
            desk.get_by_role("button", name="进入工作区").click()
            desk.get_by_text("管理计划与访问", exact=True).click()
            reread = desk.get_by_role("button", name="读取院内预约", exact=True)
            reread.click()
            review = desk.get_by_role("heading", name="核对即将发给患者的安排")
            expect(review).to_be_focused()
            expect(desk.get_by_text("候选预约 Appointment/PAGE-NEW", exact=True)).to_be_visible()
            desk.get_by_text("查看原已签安排", exact=True).click()
            expect(desk.get_by_text("Appointment/PAGE-OLD", exact=True)).to_be_visible()
            expect(desk.get_by_text("09:40", exact=True)).to_be_visible()
            note = desk.get_by_label("给患者的准备说明", exact=True)
            note.fill("合成新安排准备说明。")
            confirm = desk.get_by_role("checkbox", name="我已在院内核对，这条预约属于本次随访", exact=True)
            submit = desk.get_by_role("button", name="确认并更新患者安排", exact=True)
            expect(confirm).not_to_be_checked()
            submit.click()
            assert desk.locator("input[name=confirmed_reference]").evaluate("(node) => !node.validity.valid")
            assert store.detail(patient, visit)["revision"] == 1
            confirm.check()
            reread.click()
            expect(review).to_be_focused()
            expect(confirm).not_to_be_checked()
            expect(note).to_have_value("合成新安排准备说明。")
            expect(phone.get_by_text("11:25", exact=True)).to_have_count(0)
            confirm.check()
            capture(desk, "doctor-confirms-replacement-is-the-same-followup", full_page=False)
            with desk.expect_response("**/refresh-his") as signed:
                submit.click()
            assert signed.value.ok and signed.value.request.post_data_json["confirmed_reference"] == "Appointment/PAGE-NEW"
            phone.bring_to_front()
            phone.get_by_role("button", name="更新计划", exact=True).click()
            expect(phone.get_by_text("11:25", exact=True)).to_be_visible()
            expect(phone.get_by_text("合成新院区门诊", exact=True)).to_be_visible()
            expect(phone.get_by_role("region", name="协助记录")).to_contain_text("合成改约留言。")
            expect(phone.get_by_text("Appointment/PAGE-NEW", exact=True)).to_have_count(0)
            capture(phone, "patient-new-appointment-keeps-original-message", full_page=False)


def test_patient_follows_the_open_public_source_when_another_tab_asks_something_else(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "source-continuation.sqlite")
    _, key = store.coordinator("合成协调员")
    coordinator = store.login(key)
    appointment = (local_day() + timedelta(days=6)).isoformat()
    invite = store.publish(coordinator, {
        "kind": "check-appointment", "label": "合成追问", "instruction": "合成准备说明。",
        "provenance": "合成签署", "contact": "科室电话见出院材料。", "appointment": appointment,
    }, uuid4().hex)["access_code"]
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 320, "height": 820}, has_touch=True, locale="zh-CN") as phone,
    ):
        primary = phone.new_page()
        primary.goto(address + "/preparation#invite=" + invite)

        def ask(page, question):
            page.get_by_label("我想问", exact=True).fill(question)
            with page.expect_response("**/guide") as sent:
                page.get_by_role("button", name="提问", exact=True).click()
            assert sent.value.status == 200
            expect(page.get_by_role("heading", name="资料与出处", exact=True)).to_be_focused()
            return sent.value

        kidney = "慢性肾脏病随访记录怎么填？"
        lung = "慢阻肺随访记录怎么写？"
        kidney_run = ask(primary, kidney).request.post_data_json["request_id"]
        expect(primary.get_by_role("link", name="慢性肾脏病居家记录 · 国家卫生健康委办公厅")).to_be_visible()
        secondary = phone.new_page()
        secondary.goto(address + "/preparation")
        lung_run = ask(secondary, lung).request.post_data_json["request_id"]
        expect(secondary.get_by_role("link", name="慢阻肺随访记录 · 国家卫生健康委")).to_be_visible()
        primary.bring_to_front()
        follow = ask(primary, "那张该怎么记录？")
        assert follow.request.post_data_json["evidence_run"] == kidney_run
        assert follow.request.post_data_json["evidence_card"] == "ckd-followup"
        assert follow.json()["answers"][0]["citations"][0]["reference"] == "ckd-followup"
        expect(primary.get_by_role("link", name="慢性肾脏病居家记录 · 国家卫生健康委办公厅")).to_be_visible()
        expect(primary.get_by_role("link", name="慢阻肺随访记录 · 国家卫生健康委")).to_have_count(0)
        primary.get_by_text(lung, exact=True).click()
        follow_button = primary.get_by_role("button", name="追问这条资料 · 慢阻肺随访记录", exact=True)
        follow_button.click()
        expect(primary.get_by_label("我想问", exact=True)).to_be_focused()
        expect(primary.get_by_text("接着问 · 慢阻肺随访记录", exact=True)).to_be_visible()
        capture(primary, "patient-selects-exact-public-source", full_page=False)
        selected = ask(primary, "刚才那份资料怎么写？")
        assert selected.request.post_data_json["evidence_run"] == lung_run
        assert selected.json()["answers"][0]["citations"][0]["reference"] == "copd-followup"
        expect(primary.get_by_text("接着问 · 慢阻肺随访记录", exact=True)).to_have_count(0)
        expect(primary.get_by_role("link", name="慢阻肺随访记录 · 国家卫生健康委")).to_be_visible()
        follow_button.click()
        changed = ask(primary, "这次我替六岁的小外孙问。那张该怎么记录？")
        assert changed.request.post_data_json["evidence_card"] == "copd-followup"
        expect(primary.get_by_text("原资料可能不适用于这次提到的人。请按实际情况联系随访人员确认。", exact=True)).to_be_visible()
        expect(primary.get_by_role("link", name="慢阻肺随访记录 · 国家卫生健康委")).to_have_count(0)
        capture(primary, "changed-recipient-holds-the-previous-citation", full_page=False)
        assert primary.evaluate("document.documentElement.scrollWidth === innerWidth")


def test_terminal_looks_ahead_at_weekend_handoff_without_reassigning(browser, cadence):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    offset = (4 - local_day().weekday()) % 7
    friday = move(offset, 8).date()
    saturday = (friday + timedelta(days=1)).isoformat()
    sunday = (friday + timedelta(days=2)).isoformat()
    monday = (friday + timedelta(days=3)).isoformat()
    doctor_id, doctor_key = store.issue_staff("合成排程医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成当前护士", "nurse")
    _, terminal_key = store.issue_staff("合成终端班次", "terminal")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成患者私密名称", "instruction": "合成准备说明。",
        "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (friday + timedelta(days=5)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, {**fields, "starts": friday.isoformat(), "ends": sunday})
    move(offset, 17, 5)
    task = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.act(nurse, visit, task["id"], "reached", uuid4().hex, "", task["basis"])
    latest = scheduler.status(nurse, visit)["tasks"][0]
    scheduler.plan_callback(nurse, visit, task["id"], saturday + "T09:30", uuid4().hex, latest["basis"])
    store.revoke(doctor_id)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 1180, "height": 900}, locale="zh-CN") as desk,
    ):
        page = desk.new_page()
        page.goto(address + "/preparation")
        page.get_by_label("访问码", exact=True).fill(terminal_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_text("按时间看签到与回拨", exact=True).click()
        page.get_by_label("开始时间", exact=True).fill(saturday + "T00:00")
        page.get_by_label("结束时间", exact=True).fill(monday + "T00:00")
        page.get_by_role("button", name="查看交班事项", exact=True).click()
        results = page.get_by_role("region", name="交班时段事项")
        expect(results.get_by_role("heading", name="交班事项")).to_be_focused()
        expect(results.get_by_text("已约回拨", exact=False)).to_have_count(1)
        expect(results.get_by_text("签到截止 · 未填可能需回访", exact=False)).to_have_count(2)
        expect(results.get_by_text("当前负责护士 合成当前护士", exact=True)).to_be_visible()
        expect(results.get_by_text("合成患者私密名称", exact=False)).to_have_count(0)
        capture(page, "terminal-sees-booked-call-and-two-conditional-cutoffs", full_page=False)
        results.get_by_role("button", name="打开原随访交接", exact=True).click()
        expect(page.locator("#staffing-" + visit)).to_be_focused()
        expect(page.get_by_text("随访编号 " + visit[:12].upper(), exact=False)).to_be_visible()
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_staff_transfers").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM followup_cadence_tasks").fetchone()[0] == 1


def test_terminal_keeps_the_original_cutoff_until_the_late_patient_checkin(browser, cadence, monkeypatch):
    from uuid import uuid4

    from continucare_v2.pilot_cadence import stamp

    schedule, move, scheduler = cadence
    store = scheduler.store
    offset = (5 - local_day().weekday()) % 7
    now = move(offset, 8)
    monkeypatch.setattr("continucare_v2.pilot_shift.utc_now", lambda: stamp(now))
    day = now.date().isoformat()
    tomorrow = (now.date() + timedelta(days=1)).isoformat()
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成接班护士", "nurse")
    _, terminal_key = store.issue_staff("合成交班终端", "terminal")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成患者私密名称", "instruction": "合成准备说明。",
        "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (now.date() + timedelta(days=5)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, {**schedule, "starts": day, "ends": day})
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 1180, "height": 900}, locale="zh-CN") as desk,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as phone,
    ):
        patient = phone.new_page()
        patient.goto(address + "/preparation#invite=" + invitation)
        expect(patient.get_by_role("heading", name="合成患者私密名称")).to_be_visible()
        terminal = desk.new_page()
        terminal.goto(address + "/preparation")
        terminal.get_by_label("访问码", exact=True).fill(terminal_key)
        terminal.get_by_role("button", name="进入工作区", exact=True).click()
        terminal.get_by_text("按时间看签到与回拨", exact=True).click()
        terminal.get_by_label("开始时间", exact=True).fill(day + "T00:00")
        terminal.get_by_label("结束时间", exact=True).fill(tomorrow + "T00:00")
        refresh = terminal.get_by_role("button", name="查看交班事项", exact=True)
        results = terminal.get_by_role("region", name="交班时段事项")
        refresh.click()
        expect(results.get_by_text("签到截止 · 未填可能需回访", exact=False)).to_be_visible()
        ref = "随访 " + visit[:12].upper()
        expect(results.get_by_text(ref, exact=True)).to_have_count(1)

        now = move(offset, 17, 11)
        refresh.click()
        expect(results.get_by_text("缺报已转入回访 · 待护士处理", exact=False)).to_have_count(1)
        expect(results.get_by_text("签到截止 · 未填可能需回访", exact=False)).to_have_count(0)
        expect(results.get_by_text("合成患者私密名称")).to_have_count(0)
        expect(results.get_by_text(ref, exact=True)).to_have_count(1)
        expect(results.get_by_text("17:00", exact=False)).to_be_visible()
        capture(terminal, "terminal-keeps-original-cutoff-after-task-materializes", full_page=False)
        task = scheduler.status(nurse, visit)["tasks"][0]
        assert not task["closed_at"]

        patient.bring_to_front()
        patient.goto(address + "/preparation?entry=check-in")
        expect(patient.get_by_role("heading", name="今天的近况还没填写")).to_be_focused()
        patient.get_by_label("选择今天的变化").select_option("same")
        patient.get_by_role("button", name="确认签到", exact=True).click()
        expect(patient.get_by_role("heading", name="今天已记录")).to_be_visible()
        terminal.bring_to_front()
        refresh.click()
        expect(results.get_by_text(ref, exact=True)).to_have_count(0)
        expect(results.get_by_text("这个时段没有需要核对", exact=False)).to_be_visible()
        with store.tx() as db:
            assert [tuple(row) for row in db.execute(
                "SELECT id,outcome FROM followup_cadence_tasks WHERE visit_id=?", (visit,),
            )] == [(task["id"], "reported")]
            assert db.execute("SELECT count(*) FROM followup_staff_transfers").fetchone()[0] == 0


def test_team_recovers_original_followup_from_an_independent_backup(tmp_path, browser):
    from uuid import uuid4

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import read_visit
    from continucare_v2.handoff import HospitalReader

    original = PilotStore(tmp_path / "old-host" / "pilot.sqlite")
    terminal_id, _ = original.issue_staff("合成恢复终端", "terminal")
    doctor_id, doctor_key = original.issue_staff("合成恢复医生", "doctor")
    nurse_id, nurse_key = original.issue_staff("合成恢复护士", "nurse")
    doctor = original.login(doctor_key)
    nurse = original.login(nurse_key)
    day = (local_day() + timedelta(days=4)).isoformat()
    label = "合成恢复随访"
    with stub_api(lambda *_args: (200, hospital_bundle(day))) as origin:
        hospital = HospitalReader(origin)
        authority = read_visit(hospital, "TEST-A")
        for staff in (doctor_id, nurse_id):
            original.set_hospital_scope(staff, authority["namespace"], "TEST-A", label)
        visit = original.publish(doctor, {
            "kind": "check-appointment", "label": label, "instruction": "合成备份前准备事项。",
            "provenance": "合成院内签署", "contact": "010-55550123，工作日 9–17 点", "appointment": day,
        }, uuid4().hex, authority, nurse=nurse_id)["id"]
        old_invite = original.release_invitation(nurse, visit, 1, uuid4().hex)
        copied_file = tmp_path / "backup-host" / "pilot.sqlite"
        copied_file.parent.mkdir()
        original.backup(copied_file)
        recovered = PilotStore(copied_file)
        fresh_keys = {staff: recovered.rotate_coordinator(staff) for staff in (terminal_id, doctor_id, nurse_id)}
        for staff in (doctor_id, nurse_id):
            recovered.set_hospital_scope(staff, authority["namespace"], "TEST-A", label)
        with (
            voice_browser_server(recovered.path, None, hospital=hospital) as address,
            browser.new_context(viewport={"width": 1280, "height": 900}) as terminal_context,
            browser.new_context(viewport={"width": 1280, "height": 900}) as doctor_context,
            browser.new_context(viewport={"width": 430, "height": 844}, has_touch=True) as nurse_context,
            browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as phone_context,
        ):
            def enter(context, account, *, detail=False):
                page = context.new_page()
                page.goto(address + "/preparation" + ("?visit=" + visit if detail else ""))
                page.get_by_label("访问码", exact=True).fill(fresh_keys[account])
                page.get_by_role("button", name="进入工作区", exact=True).click()
                return page

            terminal = enter(terminal_context, terminal_id)
            row = terminal.get_by_role("listitem").filter(has_text="随访编号 " + visit[:12].upper())
            expect(row.get_by_text("恢复待核对", exact=True)).to_be_visible()
            row.get_by_text("核对这份恢复记录", exact=True).click()
            result = row.get_by_label("本次核对结果")
            result.select_option("resume")
            confirm = row.get_by_role("checkbox", name="已核对备份之后的记录和当前授权")
            save = row.get_by_role("button", name="保存恢复核对", exact=True)
            expect(confirm).not_to_be_checked()
            save.click()
            assert confirm.evaluate("node => !node.validity.valid")
            expect(row.get_by_text("恢复待核对", exact=True)).to_be_visible()
            capture(terminal, "terminal-finds-paused-case-and-explicitly-checks-cutoff", full_page=False)
            confirm.check()
            save.click()
            expect(row.get_by_text("待重新签发", exact=True)).to_be_visible()

            physician = enter(doctor_context, doctor_id, detail=True)
            expect(physician.get_by_text("请核实当前安排，并在原随访重新签发。", exact=False)).to_be_visible()
            physician.get_by_text("管理计划与访问", exact=True).click()
            physician.get_by_role("button", name="读取院内预约", exact=True).click()
            expect(physician.get_by_role("heading", name="核对即将发给患者的安排")).to_be_focused()
            note = "合成恢复后的新签安排。"
            physician.get_by_label("给患者的准备说明", exact=True).fill(note)
            capture(physician, "doctor-reads-current-hospital-appointment-to-restore", full_page=False)
            with physician.expect_response("**/refresh-his") as signed:
                physician.get_by_role("button", name="确认并恢复患者安排", exact=True).click()
            assert signed.value.ok

            receiving = enter(nurse_context, nurse_id, detail=True)
            receiving.get_by_role("button", name="生成患者邀请", exact=True).click()
            fresh = receiving.get_by_label("患者邀请链接").input_value()
            assert old_invite not in fresh
            phone = phone_context.new_page()
            with phone.expect_response(address + "/api/visits/" + visit) as opened:
                phone.goto(fresh)
            assert opened.value.json()["id"] == visit and opened.value.json()["revision"] == 2
            expect(phone.get_by_role("heading", name=label, exact=True)).to_be_visible()
            expect(phone.get_by_text(note, exact=True)).to_be_visible()
            history = phone.get_by_role("region", name="近况记录")
            expect(history.get_by_text("之后已报近况但这里找不到", exact=False)).to_be_visible()
            capture(phone, "patient-uses-fresh-entry-and-sees-history-cutoff", full_page=False)


def test_hospital_form_requires_a_fresh_explicit_restore_after_concurrent_withdrawal(tmp_path, browser):
    from uuid import uuid4

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace, read_visit
    from continucare_v2.handoff import HospitalReader

    store = PilotStore(tmp_path / "hospital-plan-state.sqlite")
    account, key = store.coordinator("合成院内协调员")
    staff = store.login(key)
    day = (local_day() + timedelta(days=3)).isoformat()
    withdraw_on_read = None

    def hospital(*_args):
        nonlocal withdraw_on_read
        if withdraw_on_read:
            store.withdraw(staff, withdraw_on_read, 1)
            withdraw_on_read = None
        return 200, hospital_bundle(day)

    with stub_api(hospital) as upstream:
        store.set_hospital_scope(account, hospital_namespace(upstream), "TEST-A", "合成院内患者")
        reader = HospitalReader(upstream)
        source = read_visit(reader, "TEST-A")
        plan = store.publish(staff, {
            "kind": "check-appointment", "label": "合成院内患者", "instruction": "合成准备说明。",
            "provenance": "院内预约 · " + source["reference"], "appointment": day, "contact": "010-55550123",
        }, uuid4().hex, source)
        visit = plan["id"]
        patient = store.login(plan["access_code"], role="patient")
        with (
            voice_browser_server(store.path, None, hospital=reader) as address,
            browser.new_context(viewport={"width": 1280, "height": 844}) as context,
        ):
            page = context.new_page()
            page.goto(address + "/preparation?visit=" + visit)
            page.get_by_label("访问码", exact=True).fill(key)
            page.get_by_role("button", name="进入工作区", exact=True).click()

            def read_plan():
                page.get_by_text("管理计划与访问", exact=True).click()
                page.get_by_role("button", name="读取院内预约", exact=True).click()
                expect(page.get_by_role("heading", name="核对即将发给患者的安排")).to_be_focused()

            read_plan()
            page.get_by_label("给患者的准备说明").fill("这份合成更新不得恢复计划。")
            withdraw_on_read = visit
            with page.expect_response("**/refresh-his") as stale:
                page.get_by_role("button", name="确认并更新患者安排", exact=True).click()
            assert stale.value.status == 409 and stale.value.request.post_data_json["was_withdrawn"] == "0"
            expect(page.get_by_role("alert")).to_contain_text("计划已更新")
            expect(page.get_by_role("button", name="确认并恢复患者安排", exact=True)).to_have_count(0)
            assert store.detail(patient, visit)["stopped"]

            read_plan()
            instruction = "重新核对后确认恢复的合成说明。"
            page.get_by_label("给患者的准备说明").fill(instruction)
            restore = page.get_by_role("button", name="确认并恢复患者安排", exact=True)
            expect(restore).to_be_visible()
            capture(page, "hospital-confirm-explicit-plan-restore", full_page=False)
            with page.expect_response("**/refresh-his") as saved:
                restore.click()
            assert saved.value.ok and saved.value.request.post_data_json["was_withdrawn"] == "1"
            restored = store.detail(patient, visit)
            assert restored["revision"] == 2 and not restored["stopped"] and restored["instruction"] == instruction


def test_followup_team_across_phone_desktop_and_terminal(tmp_path, browser):
    from contextlib import ExitStack

    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    database = tmp_path / "team-browser.sqlite"
    _, key = PilotStore(database).issue_staff("演练运维", "terminal")
    day = (local_day() + timedelta(days=3)).isoformat()
    errors = []
    hospital_reachable = True

    def enter(page, address, credential):
        page.goto(address)
        page.get_by_label("访问码", exact=True).fill(credential)
        page.get_by_role("button", name="进入工作区").click()

    with (
        stub_api(lambda *_: (200, hospital_bundle(day)) if hospital_reachable else (503, {})) as hospital,
        live_url(database, "--pilot", "--his-base-url", hospital) as address,
        ExitStack() as resources,
    ):
        def new_page(width, height):
            context = browser.new_context(viewport={"width": width, "height": height}, has_touch=width < 800)
            resources.callback(context.close)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            return context, page

        _, terminal = new_page(1420, 900)
        enter(terminal, address, key)
        expect(terminal.get_by_role("heading", name="医院随访终端")).to_be_visible()

        def provision(name, role, label):
            terminal.get_by_label("医护姓名").fill(name)
            terminal.get_by_label("岗位").select_option(role)
            terminal.get_by_role("button", name="创建账号").click()
            credential = terminal.get_by_label("新医护账号访问码", exact=True).input_value()
            terminal.get_by_role("button", name="关闭访问码").click()
            terminal.get_by_label("授权给", exact=True).select_option(label=name + " · " + label)
            terminal.get_by_label("院内患者标识", exact=True).fill("TEST-A")
            terminal.get_by_label("患者显示名", exact=True).fill("合成患者")
            terminal.get_by_role("button", name="保存授权").click()
            card = terminal.locator(".terminal-person").filter(has_text=name)
            expect(card).to_contain_text("1 位院内患者")
            return credential

        doctor_key = provision("演练医生", "doctor", "医生")
        nurse_key = provision("演练护士", "nurse", "护士")
        _, doctor = new_page(414, 896)
        enter(doctor, address, doctor_key)
        doctor.get_by_label("随访名册").select_option(label="合成患者")
        doctor.get_by_role("button", name="读取院内预约").click()
        instruction = doctor.get_by_label("给患者的准备说明", exact=True)
        contact = doctor.get_by_label("随访电话与接听时段")
        recipient = doctor.locator("#hospital-nurse")
        recipient.select_option(label="演练护士")
        instruction.fill("请带上出院小结。")
        contact.fill("010-55550123，工作日 9–17 点")

        terminal.get_by_label("授权给", exact=True).select_option(label="演练医生 · 医生")
        terminal.get_by_label("院内患者标识", exact=True).fill("TEST-B")
        terminal.get_by_label("患者显示名", exact=True).fill("合成第二名册项")
        terminal.get_by_role("button", name="保存授权").click()
        expect(terminal.locator(".terminal-person").filter(has_text="演练医生")).to_contain_text("2 位院内患者")
        doctor.bring_to_front()
        instruction.focus()
        instruction.evaluate("""(node) => {
          node.setSelectionRange(2, 5);
          window.syntheticHospitalDraft = node;
        }""")
        expect(doctor.get_by_text("列表有更新，可点击“立即更新”。", exact=True)).to_be_visible(timeout=11_000)
        expect(instruction).to_be_focused()
        assert instruction.evaluate("(node) => node === window.syntheticHospitalDraft && node.selectionEnd === 5")
        doctor.get_by_role("button", name="立即更新", exact=True).click()
        expect(doctor.get_by_label("随访名册").get_by_role("option", name="合成第二名册项")).to_have_count(1)
        expect(instruction).to_have_value("请带上出院小结。")
        expect(contact).to_have_value("010-55550123，工作日 9–17 点")
        expect(recipient.locator("option:checked")).to_have_text("演练护士")
        doctor.get_by_role("button", name="读取院内预约").click()
        expect(instruction).to_have_value("请带上出院小结。")
        expect(contact).to_have_value("010-55550123，工作日 9–17 点")
        expect(recipient.locator("option:checked")).to_have_text("演练护士")

        terminal.get_by_text("撤回患者授权", exact=True).click()
        terminal.get_by_label("撤回哪位医护的权限").select_option(label="演练医生")
        terminal.get_by_label("撤回的院内患者标识").fill("TEST-A")
        terminal.get_by_role("button", name="撤回权限").click()
        expect(terminal.locator(".terminal-person").filter(has_text="演练医生")).to_contain_text("1 位院内患者")
        doctor.bring_to_front()
        instruction.focus()
        expect(doctor.get_by_text("该患者已不在你的随访名册内，请重新选择。")).to_be_visible(timeout=11_000)
        expect(instruction).to_have_count(0)
        expect(doctor.get_by_label("随访名册")).to_be_focused()
        terminal.get_by_label("授权给", exact=True).select_option(label="演练医生 · 医生")
        terminal.get_by_label("院内患者标识", exact=True).fill("TEST-A")
        terminal.get_by_label("患者显示名", exact=True).fill("合成患者")
        terminal.get_by_role("button", name="保存授权", exact=True).click()
        expect(terminal.locator(".terminal-person").filter(has_text="演练医生")).to_contain_text("2 位院内患者")
        doctor.get_by_role("button", name="立即更新", exact=True).click()
        doctor.get_by_label("随访名册").select_option(label="合成患者")
        doctor.get_by_role("button", name="读取院内预约").click()
        expect(instruction).to_have_value("")
        recipient.select_option(label="演练护士")
        instruction.fill("请带上出院小结。")
        contact.fill("010-55550123，工作日 9–17 点")
        doctor.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            const response = await fetchNow(url, options);
            if (!String(url).endsWith("/api/hospital/publish") || !response.ok) return response;
            window.fetch = fetchNow;
            window.syntheticSignedPlan = (await response.json()).id;
            throw new TypeError("synthetic connection dropped after save");
          };
        }""")
        publish = doctor.get_by_role("button", name="签署并交给护士")
        with doctor.expect_response("**/api/hospital/publish") as first_publication:
            publish.click()
        assert first_publication.value.ok
        expect(doctor.get_by_role("alert")).to_contain_text("暂时无法确认签发结果")
        saved_visit = doctor.evaluate("() => window.syntheticSignedPlan")
        draft_fields = first_publication.value.request.post_data_json
        hospital_reachable = False
        with doctor.expect_response("**/api/hospital/publish") as publication_receipt:
            publish.click()
        assert publication_receipt.value.request.post_data_json == draft_fields
        assert publication_receipt.value.json() == {"id": saved_visit, "access_code": None}
        expect(doctor.get_by_text("已签署 · 待护士生成邀请")).to_be_visible()
        capture(doctor, "doctor-signing-receipt-while-his-unavailable", full_page=False)
        hospital_reachable = True
        expect(doctor.get_by_label("患者邀请链接")).to_have_count(0)

        _, nurse = new_page(1420, 900)
        enter(nurse, address, nurse_key)
        nurse.get_by_role("button", name="合成患者", exact=False).click()
        nurse.get_by_role("button", name="生成患者邀请", exact=True).click()
        invitation = nurse.get_by_label("患者邀请链接").input_value()
        nurse.get_by_role("button", name="返回计划列表").click()

        phone_context, phone = new_page(390, 844)
        phone.goto(invitation)
        expect(phone.get_by_role("heading", name="合成患者")).to_be_visible()
        expect(phone.locator('[data-appointment="time"]')).to_be_in_viewport()
        expect(phone.locator('[data-appointment="time"]')).to_have_text("09:40")
        appointment_panel = phone.get_by_role("region", name="本次复诊安排", exact=True)
        for width, height in ((320, 568), (390, 844)):
            phone.set_viewport_size({"width": width, "height": height})
            download = appointment_panel.get_by_role("button", name="下载到院信息", exact=True)
            for title in ("报个近况", "问病症或准备事项"):
                action = appointment_panel.get_by_role("link", name=title, exact=True)
                expect(action).to_be_in_viewport()
                assert action.bounding_box()["height"] >= 44
                assert action.bounding_box()["y"] < download.bounding_box()["y"]
            assert phone.evaluate("document.documentElement.scrollWidth === innerWidth")
            if width == 320:
                capture(phone, "team-patient-first-view-320", full_page=False)
        capture(phone, "team-patient-phone", full_page=False)
        phone.get_by_role("button", name="今天先做什么").click()
        expect(phone.locator("#personal-answer")).to_contain_text("到诊地点")
        recent = "昨晚开始，今天更明显。"
        original = "今天膝盖有些痛。\n\n" + recent
        draft = phone.get_by_label("想告诉护士的变化")
        draft.fill(original)
        writes = []
        phone.on("request", lambda req: writes.append(req) if req.method == "POST" and req.url.endswith("/checkins") else None)
        note = "合成患者说伤口比昨天更红了。"
        phone.get_by_label("我想问", exact=True).fill(note)
        phone.get_by_role("button", name="提问", exact=True).click()
        personal_answer = phone.locator("#personal-answer")
        citation = personal_answer.get_by_role("link", name="CDC · 美国疾病控制与预防中心", exact=False)
        expect(personal_answer).to_contain_text("原文可免费查阅")
        expect(citation).to_have_attribute("href", "https://www.cdc.gov/surgical-site-infections/index.html")
        add_report = phone.get_by_role("button", name="用来填近况")
        add_report.click()
        combined = original + "\n\n" + note
        expect(draft).to_have_value(combined)
        expect(draft).to_be_focused()
        capture(phone, "patient-question-added-to-report", full_page=False)
        add_report.click()
        expect(draft).to_have_value(combined)
        phone.get_by_label("和上次比怎么样？").select_option("worse")
        phone.get_by_role("button", name="补充情况", exact=True).click()
        supplement = phone.get_by_label("再补充一点")
        supplement.fill(recent)
        draft.evaluate("(node) => node.setSelectionRange(3, 6)")
        add_report.click()
        expect(phone.get_by_text("请先把已填写的补充加入说明。", exact=True)).to_be_focused()
        expect(supplement).to_have_value(recent)
        expect(draft).to_have_value(combined)
        assert draft.evaluate("(node) => [node.selectionStart, node.selectionEnd]") == [3, 6]
        expect(phone.get_by_label("和上次比怎么样？")).to_have_value("worse")
        assert not writes
        capture(phone, "patient-checkin-keeps-unconfirmed-symptom-text", full_page=False)
        phone.get_by_role("button", name="加入说明", exact=True).click()
        expect(phone.get_by_text("查看已整理的原话", exact=True)).to_be_visible()
        add_report.click()
        expect(draft).to_have_value(combined + "\n\n" + recent)
        expect(draft).to_be_focused()
        add_report.click()
        combined += "\n\n" + recent
        expect(draft).to_have_value(combined)
        draft.fill("合" * 590)
        add_report.click()
        expect(phone.get_by_text("草稿放不下这段内容。", exact=False)).to_be_visible()
        expect(draft).to_have_value("合" * 590)

        draft.fill("")
        long_note = note + "合" * 610 + "目前没有发热。"
        question = phone.get_by_label("我想问", exact=True)
        question.fill(long_note)
        phone.get_by_role("button", name="提问", exact=True).click()
        add_report.click()
        expect(phone.get_by_text("这段原话超过近况的字数限制。", exact=False)).to_be_focused()
        expect(question).to_have_value(long_note)
        expect(draft).to_have_value("")
        draft.fill(combined)
        assert not writes
        phone.get_by_label("和上次比怎么样？").select_option("worse")
        phone.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = (url, options) => {
            if (options?.method || !/^\\/api\\/visits\\/[a-f0-9]{32}$/.test(url)) return fetchNow(url, options);
            window.fetch = fetchNow;
            return new Promise(resolve => {
              window.releasePlanRead = () => resolve(fetchNow(url, options));
              document.documentElement.dataset.planReadHeld = "1";
            });
          };
        }""")
        phone.get_by_role("button", name="更新计划", exact=True).click()
        expect(phone.locator("html")).to_have_attribute("data-plan-read-held", "1")
        submit_report = phone.get_by_role("button", name="提交近况", exact=True)
        expect(submit_report).to_be_disabled()
        phone.evaluate("() => window.releasePlanRead()")
        expect(submit_report).to_be_enabled()
        expect(draft).to_have_value(combined)
        expect(phone.get_by_label("和上次比怎么样？")).to_have_value("worse")
        submit_report.click()
        expect(phone.get_by_text("已记录 · 等待护士查看")).to_be_visible()
        assert len(writes) == 1

        nurse.bring_to_front()
        expect(nurse.get_by_text("1 条自报加重")).to_be_visible(timeout=8500)
        capture(nurse, "team-nurse-web", full_page=False)
        nurse.get_by_role("button", name="合成患者", exact=False).click()
        nurse_record = nurse.locator("#checkin-entries li").filter(has_text=note)
        expect(nurse_record).to_be_focused()
        expect(nurse_record.get_by_text(combined, exact=True)).to_be_in_viewport()
        nurse.get_by_role("button", name="转交这条近况").click()
        expect(nurse.get_by_text("已转给负责医生")).to_be_visible()

        phone.bring_to_front()
        draft = phone.get_by_label("想告诉护士的变化")
        draft.fill("等待医生回复期间，继续写另一条合成近况。")
        draft.evaluate("node => node.setSelectionRange(2, 6)")
        doctor.bring_to_front()
        doctor.get_by_role("button", name="返回计划列表").click()
        expect(doctor.get_by_text("1 条近况待医生回复", exact=True)).to_be_visible()
        doctor.get_by_role("button", name="合成患者", exact=False).click()
        doctor_record = doctor.locator("#checkin-entries li").filter(has_text=note)
        expect(doctor_record).to_be_focused()
        expect(doctor_record.get_by_text(combined, exact=True)).to_be_in_viewport()
        message = "已查看合成记录，请联系随访电话核对。"
        doctor.get_by_label("写下给患者的近况回复").fill(message)
        capture(doctor, "team-doctor-phone", full_page=False)
        doctor.get_by_role("button", name="回复这条近况").click()
        expect(doctor.get_by_text("医生已回复", exact=True)).to_be_visible()
        phone.bring_to_front()
        notice = phone.locator("#patient-report-reply-notice")
        expect(notice.get_by_text("医生回复了你的近况", exact=True)).to_be_visible(timeout=8500)
        expect(phone.locator("#checkin-entries [data-checkin-stage]")).to_have_text("医生已回复")
        expect(draft).to_be_focused()
        expect(draft).to_have_value("等待医生回复期间，继续写另一条合成近况。")
        assert draft.evaluate("node => node.selectionStart === 2 && node.selectionEnd === 6")
        capture(phone, "patient-near-term-reply-arrived", full_page=False)
        read_reply = notice.get_by_role("button", name="查看近况回复")
        phone.evaluate("""() => {
          const realFetch = window.fetch;
          window.fetch = async (url, options) => {
            if (!url.endsWith('/checkins') || options?.method) return realFetch(url, options);
            window.fetch = realFetch;
            const response = await realFetch(url, options);
            await new Promise(resolve => {
              window.releaseReportReply = resolve;
              document.documentElement.dataset.reportReplyHeld = "1";
            });
            return response;
          };
        }""")
        read_reply.click()
        expect(phone.locator("html")).to_have_attribute("data-report-reply-held", "1")
        draft.focus()
        draft.evaluate("node => node.setSelectionRange(3, 7)")
        phone.evaluate("() => window.releaseReportReply()")
        expect(read_reply).to_be_enabled()
        expect(draft).to_be_focused()
        assert draft.evaluate("node => node.selectionStart === 3 && node.selectionEnd === 7")
        expect(phone.locator(".checkin-reply:focus")).to_have_count(0)
        read_reply.click()
        answer = phone.locator(".checkin-reply").filter(has_text=message)
        expect(answer).to_be_focused()
        expect(answer.get_by_text(message, exact=True)).to_be_visible()
        expect(answer.get_by_text("演练医生 · 医生回复")).to_be_visible()
        terminal.get_by_role("button", name="立即更新").click()
        expect(terminal.get_by_role("button", name="立即更新")).to_be_visible()
        expect(terminal.get_by_text("已收到患者端打开请求", exact=True)).to_be_visible()
        expect(terminal.get_by_text("1 条近况未核对", exact=True)).to_have_count(0)
        expect(terminal.get_by_text(note, exact=True)).to_have_count(0)
        _, closing_shift = new_page(1420, 900)
        enter(closing_shift, address, key)
        expect(closing_shift.get_by_role("heading", name="随访交接", exact=True)).to_be_visible()
        provisioning = closing_shift.locator("#terminal-provisioning")
        expect(provisioning).to_have_js_property("open", False)
        expect(provisioning.get_by_label("医护姓名", exact=True)).to_be_hidden()
        capture(closing_shift, "team-hospital-terminal", full_page=False)
        provisioning.get_by_text("创建医护账号", exact=True).click()
        expect(provisioning.get_by_label("医护姓名", exact=True)).to_be_visible()

        for page in (phone, doctor, nurse, terminal):
            original = page.viewport_size
            for width, height in ((390, 844), (1420, 900)):
                page.set_viewport_size({"width": width, "height": height})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                expect(page.get_by_role("heading", level=1)).to_be_visible()
            page.set_viewport_size(original)
            expect(page.locator("#account")).not_to_contain_text("undefined")
        phone.wait_for_function("navigator.serviceWorker.ready.then(() => true)")
        phone.reload()
        phone.wait_for_function("!!navigator.serviceWorker.controller")
        expect(phone.get_by_role("region", name="近况记录")).to_contain_text(note)
        phone_context.set_offline(True)
        phone.reload()
        expect(phone.get_by_role("heading", name="随访暂时无法打开")).to_be_visible()
        expect(phone.get_by_text(note, exact=False)).to_have_count(0)
        assert not errors


def test_desktop_zero_key_followup_loop(demo_url, browser):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(error))
    started = time.monotonic()
    page.goto(demo_url + "/journal")
    expect(page.get_by_role("heading", name="院外随访日志")).to_be_visible()
    expect(page.get_by_role("heading", name="写一条随访")).to_be_in_viewport()
    expect(page.get_by_text("急症请走急救渠道")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    capture(page, "patient-1440x900")

    page.get_by_role("button", name="填入示例").click()
    expect(page.get_by_role("textbox", name="用自己的话写一条随访")).to_have_value(
        "昨天下午走了十分钟，昨晚睡得不太好。复诊要带什么？"
    )
    page.get_by_role("textbox", name="用自己的话写一条随访").fill("昨晚没有头晕。复诊要带什么？")
    page.get_by_role("button", name="整理成草稿").click()
    expect(page.get_by_role("heading", name="核对这条随访")).to_be_visible()
    expect(page.get_by_role("link", name="How To Prepare for a Doctor’s Appointment")).to_have_attribute(
        "href", "https://www.nia.nih.gov/health/medical-care-and-appointments/how-prepare-doctors-appointment"
    )
    page.get_by_role("button", name="护士", exact=True).click()
    expect(page.get_by_text("当前队列没有随访。")).to_be_visible()
    page.get_by_role("button", name="患者", exact=True).click()
    page.reload()
    expect(page.get_by_role("textbox", name="我想记录的变化")).to_have_value("昨晚没有头晕。")
    page.get_by_role("textbox", name="我想记录的变化").fill("更正：昨晚确有头晕。")
    page.get_by_role("button", name="确认并提交").click()
    expect(page.get_by_text("待护士处理", exact=True)).to_be_visible()

    page.get_by_role("button", name="医生", exact=True).click()
    expect(page.get_by_text("当前队列没有随访。")).to_be_visible()
    page.get_by_role("button", name="护士", exact=True).click()
    expect(page.get_by_role("heading", name="核对随访记录")).to_be_visible()
    expect(page.get_by_text("昨晚没有头晕。复诊要带什么？", exact=True)).to_be_visible()
    expect(page.get_by_text("更正：昨晚确有头晕。", exact=True).last).to_be_visible()
    capture(page, "nurse-1440x900")
    page.get_by_role("button", name="转交医生", exact=True).click()
    page.get_by_role("textbox", name="交接理由（仅医护可见）").fill("内部演示交接。")
    page.get_by_role("button", name="回复患者", exact=True).click()
    expect(page.get_by_role("textbox", name="发给患者的回复")).to_have_value("")
    page.get_by_role("button", name="转交医生", exact=True).click()
    expect(page.get_by_role("textbox", name="交接理由（仅医护可见）")).to_have_value("内部演示交接。")
    page.get_by_role("button", name="确认交接给医生").click()
    expect(page.get_by_text("护士交接备注 · 仅医护可见")).to_be_visible()
    page.get_by_role("button", name="医生", exact=True).click()
    expect(page.get_by_text("内部演示交接。", exact=True)).to_be_visible()
    page.get_by_role("textbox", name="发给患者的回复").fill("已看到更正后的记录，复诊时可以带上这份记录。")
    page.get_by_role("button", name="发送给患者").click()
    expect(page.get_by_text("医护发送回复", exact=True)).to_be_visible()

    page.get_by_role("button", name="患者", exact=True).click()
    page.reload()
    expect(page.get_by_text("已看到更正后的记录，复诊时可以带上这份记录。", exact=True)).to_be_visible()
    expect(page.locator(".human-reply").get_by_text("陈越 · 医生", exact=True)).to_be_visible()
    page.get_by_text("原话、资料与处理记录", exact=True).first.click()
    expect(page.get_by_text("护士交接给医生", exact=True)).to_be_visible()
    expect(page.get_by_text("内部演示交接。", exact=True)).to_have_count(0)
    assert page.evaluate("localStorage.length === 0 && sessionStorage.length === 0")
    assert page.url == demo_url + "/journal"
    assert not errors
    assert time.monotonic() - started < 120
    capture(page, "answered-1440x900")
    context.close()


def test_pilot_masthead_keeps_the_name_together_when_staff_text_enlarges(tmp_path, browser):
    store = PilotStore(tmp_path / "long-staff-header.sqlite")
    _, credential = store.issue_staff("合成病区超长显示名字的当班护士", "nurse")
    with voice_browser_server(store.path, None) as origin, browser.new_context(
        viewport={"width": 320, "height": 600}, has_touch=True,
    ) as phone:
        page = phone.new_page()
        page.goto(origin + "/preparation")
        page.get_by_label("访问码", exact=True).fill(credential)
        page.get_by_role("button", name="进入工作区").click()
        expect(page.get_by_role("heading", name="今日随访", exact=True)).to_be_visible()
        brand = page.locator(".pilot-nav .brand > span:last-child")
        count_lines = """node => {
          const text = [...node.childNodes].find(child => child.nodeType === Node.TEXT_NODE && child.textContent.trim());
          const range = document.createRange();
          range.selectNodeContents(text);
          return new Set([...range.getClientRects()].filter(rect => rect.width).map(rect => rect.top)).size;
        }"""
        assert brand.evaluate(count_lines) == 1
        page.locator(".pilot-nav").evaluate("""header => {
          const sizes = [...header.querySelectorAll('*')].map(node => [node, parseFloat(getComputedStyle(node).fontSize)]);
          for (const [node, size] of sizes) node.style.fontSize = (size * 2) + 'px';
        }""")
        assert brand.evaluate(count_lines) == 1
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        logout = page.get_by_role("button", name="退出", exact=True)
        expect(logout).to_be_visible()
        assert logout.bounding_box()["height"] >= 44


def test_mobile_keyboard_and_viewport_with_long_text(demo_url, browser):
    context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce", has_touch=True)
    page = context.new_page()
    page.goto(demo_url + "/journal")
    expect(page.get_by_role("heading", name="院外随访日志")).to_be_visible()
    capture(page, "patient-390x844")
    page.keyboard.press("Alt+Tab" if browser.browser_type.name == "webkit" and sys.platform == "darwin" else "Tab")
    expect(page.get_by_text("跳到主要内容")).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.get_by_role("main")).to_be_focused()

    composer = page.get_by_role("textbox", name="用自己的话写一条随访")
    composer.focus()
    assert composer.evaluate("element => getComputedStyle(element).outlineWidth") == "3px"
    assert composer.evaluate("element => getComputedStyle(element).animationName") == "none"
    control = page.get_by_role("button", name="整理成草稿")
    assert control.bounding_box()["height"] >= 44
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    composer.fill("合成随访 " + "longunbrokenword" * 28 + "。<em>字面文本</em>。")
    control.click()
    expect(page.get_by_role("heading", name="核对这条随访")).to_be_visible()
    page.get_by_text("查看原话与整理依据").click()
    expect(page.locator(".record-details em")).to_have_count(0)
    expect(page.locator("#active-draft blockquote")).to_contain_text("<em>字面文本</em>")
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    context.close()


def test_loading_failed_write_and_no_knowledge_match(demo_url, browser):
    context = browser.new_context()
    page = context.new_page()
    paused = []
    page.route("**/api/state", lambda route: paused.append(route), times=1)
    page.goto(demo_url + "/journal")
    expect(page.get_by_text("正在打开随访工作区…")).to_be_visible()
    assert len(paused) == 1
    paused[0].continue_()
    composer = page.get_by_role("textbox", name="用自己的话写一条随访")
    expect(composer).to_be_visible()
    composer.fill("我的问题在哪里记录？")
    page.route("**/api/drafts", lambda route: route.fulfill(status=503), times=1)
    page.get_by_role("button", name="整理成草稿").click()
    expect(page.get_by_text("连接暂时不可用，请稍后重试。")).to_be_visible()
    expect(composer).to_have_value("我的问题在哪里记录？")
    page.get_by_role("button", name="整理成草稿").click()
    expect(page.get_by_text("暂未找到相关资料，这个问题仍可提交给医护。")).to_be_visible()
    page.get_by_role("button", name="确认并提交").click()
    expect(page.get_by_text("待护士处理", exact=True)).to_be_visible()
    context.close()


def test_pilot_photo_response_stays_with_its_original_patient(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "photo-session.sqlite")
    _, doctor_key = store.issue_staff("合成照片签发医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成照片护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    plan = {"kind": "check-appointment", "instruction": "合成复诊安排。", "provenance": "合成签署",
            "contact": "010-55550123", "appointment": (local_day() + timedelta(days=2)).isoformat()}
    label_a, label_b = "合成照片患者甲", "合成照片患者乙"
    text_a, text_b = "仅属于甲的合成识别文字", "仅属于乙的合成识别文字"
    draft_a, draft_b = "甲还没有提交的问题", "乙刚刚写好的问题"
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aOZkAAAAASUVORK5CYII=",
    )

    class SyntheticOCR:
        ready = True

        def recognize(self, body):
            assert body in {png + b"A", png + b"B"}
            return {"text": text_a if body.endswith(b"A") else text_b, "lines": 1, "uncertain": 0, "truncated": False}

    def publish(label):
        visit = store.publish(doctor, {**plan, "label": label}, uuid4().hex, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        return visit, invite

    visit_a, invite_a = publish(label_a)
    visit_b, invite_b = publish(label_b)
    with (
        voice_browser_server(store.path, None, ocr=SyntheticOCR()) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
    ):
        page = context.new_page()
        page.goto(address + "/preparation#invite=" + invite_a)
        expect(page.get_by_role("heading", name=label_a, exact=True)).to_be_visible()
        draft = page.get_by_label("我想问")
        draft.fill(draft_a)
        page.evaluate("""path => {
          const original = window.fetch;
          window.fetch = async (url, options) => {
            const response = await original(url, options);
            if (url !== path || !response.ok) return response;
            document.documentElement.dataset.ocrFixture = (await response.clone().json()).text;
            return new Promise(resolve => {
              window.releaseOldPhoto = () => resolve(response);
              document.documentElement.dataset.oldPhoto = "held";
            });
          };
        }""", f"/api/visits/{visit_a}/photo/1")

        def upload(which):
            page.get_by_text("照片转文字", exact=True).click()
            page.get_by_label("选择资料图片").set_input_files({
                "name": "synthetic.png", "mimeType": "image/png", "buffer": png + which,
            })
            submit = page.get_by_role("button", name="识别并核对")
            if which == b"A":
                submit.evaluate("""node => {
                  const done = new MutationObserver(() => {
                    if (node.disabled) return;
                    document.documentElement.dataset.oldPhoto = "finished";
                    done.disconnect();
                  });
                  done.observe(node, { attributeFilter: ["disabled"] });
                }""")
            submit.click()

        with page.expect_response(f"**/api/visits/{visit_a}/photo/1") as waiting:
            upload(b"A")
        assert waiting.value.ok
        expect(page.locator("html")).to_have_attribute("data-old-photo", "held")
        expect(page.locator("html")).to_have_attribute("data-ocr-fixture", text_a)
        page.evaluate("() => delete document.documentElement.dataset.ocrFixture")
        other = context.new_page()
        other.goto(address + "/preparation#invite=" + invite_b)
        expect(other.get_by_role("heading", name=label_b, exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name=label_b, exact=True)).to_be_visible()
        draft.fill(draft_b)
        page.evaluate("() => window.releaseOldPhoto()")
        expect(page.locator("html")).to_have_attribute("data-old-photo", "finished")
        expect(page.get_by_alt_text("本机待核对的原图")).to_have_count(0)
        expect(page.get_by_label("核对识别文字")).to_have_value("")
        expect(draft).to_have_value(draft_b)
        expect(draft).to_be_focused()
        assert "x-continu-actor" in waiting.value.request.headers

        with page.expect_response(f"**/api/visits/{visit_b}/photo/1") as current:
            upload(b"B")
        assert current.value.ok
        assert current.value.request.headers["x-continu-actor"] != waiting.value.request.headers["x-continu-actor"]
        expect(page.get_by_label("核对识别文字")).to_have_value(text_b)
        expect(page.get_by_alt_text("本机待核对的原图")).to_be_visible()
        expect(draft).to_have_value(draft_b)
        capture(page, "patient-new-account-local-photo", full_page=False)


def test_native_photo_failure_keeps_current_image_and_manual_text(tmp_path, browser):
    import base64
    from uuid import uuid4

    from continucare_v2.ocr import OCRError

    store = PilotStore(tmp_path / "native-photo-recovery.sqlite")
    _, doctor_key = store.issue_staff("合成签发医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成当班护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    label = "合成照片核对患者"
    visit = store.publish(doctor, {
        "label": label, "kind": "check-appointment", "instruction": "合成安排。",
        "provenance": "合成签署", "contact": "010-55550123",
        "appointment": (local_day() + timedelta(days=2)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aOZkAAAAASUVORK5CYII=",
    )

    class SyntheticOCR:
        ready = True

        def __init__(self):
            self.attempts = []

        def recognize(self, body):
            marker = body[-1:]
            self.attempts.append(marker)
            if marker == b"B" and self.attempts.count(marker) == 1:
                raise OCRError(422, "没有读到文字。")
            text = "上一张纸的合成文字" if marker == b"A" else "新一张纸的合成识别结果"
            return {"text": text, "lines": 1, "uncertain": 0, "truncated": False}

    recognizer = SyntheticOCR()
    with voice_browser_server(store.path, None, ocr=recognizer) as address, browser.new_context() as context:
        page = context.new_page()
        page.goto(address + "/preparation#invite=" + invite)
        expect(page.get_by_role("heading", name=label, exact=True)).to_be_visible()
        question = page.get_by_label("我想问")
        question.fill("我原来写好的问题")
        page.get_by_text("照片转文字", exact=True).click()
        panel = page.locator("#patient-photo-reader")
        picker = panel.get_by_label("选择资料图片")
        preview = panel.get_by_alt_text("本机待核对的原图")
        edit = panel.get_by_label("核对识别文字")
        extract = panel.get_by_role("button", name="识别并核对")

        def select(marker):
            picker.set_input_files({"name": "synthetic.png", "mimeType": "image/png", "buffer": png + marker})

        select(b"A")
        expect(preview).to_be_visible()
        expect(edit).to_be_visible()
        assert not recognizer.attempts
        first_photo = preview.get_attribute("src")
        extract.click()
        expect(edit).to_have_value("上一张纸的合成文字")

        select(b"B")
        second_photo = preview.get_attribute("src")
        assert second_photo and second_photo != first_photo
        expect(edit).to_have_value("")
        extract.click()
        expect(panel.get_by_role("status")).to_contain_text("可以换一张，或照原图手填")
        expect(preview).to_have_attribute("src", second_photo)
        expect(question).to_have_value("我原来写好的问题")
        edit.fill("我照新照片手填的文字")
        extract.click()
        expect(panel.get_by_role("status")).to_contain_text("已保留你填写的文字")
        expect(edit).to_have_value("我照新照片手填的文字")
        panel.get_by_text("查看识别文字", exact=True).click()
        expect(panel.get_by_text("新一张纸的合成识别结果", exact=True)).to_be_visible()
        panel.get_by_role("button", name="把核对文字带到问题框").click()
        expect(question).to_have_value("我原来写好的问题\n我照新照片手填的文字")
        assert recognizer.attempts == [b"A", b"B", b"B"]


def test_late_amendment_receipt_preserves_new_patient_draft(tmp_path, browser):
    from uuid import uuid4

    store = PilotStore(tmp_path / "amendment-session.sqlite")
    _, doctor_key = store.issue_staff("合成更正医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成更正护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    plan = {"kind": "check-appointment", "instruction": "合成复诊安排。", "provenance": "合成签署",
            "contact": "010-55550123", "appointment": (local_day() + timedelta(days=2)).isoformat()}
    label_a, label_b = "合成更正患者甲", "合成更正患者乙"
    text_a, text_b = "甲确认提交的更正", "乙尚未提交的更正"

    def publish(label):
        visit = store.publish(doctor, {**plan, "label": label}, uuid4().hex, nurse=nurse_id)["id"]
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        store.record_checkin(patient, visit, 1, "same", "一条属于当前患者的合成近况。", uuid4().hex)
        return visit, invite

    visit_a, invite_a = publish(label_a)
    visit_b, invite_b = publish(label_b)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
    ):
        page = context.new_page()
        page.goto(address + "/preparation#invite=" + invite_a)
        expect(page.get_by_role("heading", name=label_a, exact=True)).to_be_visible()
        amend = page.get_by_role("button", name="更正这条近况", exact=True)
        submit = page.get_by_role("button", name="保存更正", exact=True)
        editor = page.get_by_label("更正后的说明")
        amend.click()
        editor.fill(text_a)
        page.evaluate("""path => {
          const original = window.fetch;
          window.fetch = async (url, options) => {
            const response = await original(url, options);
            if (url !== path || !response.ok) return response;
            return new Promise(resolve => {
              window.releaseAmendment = () => resolve(response);
              document.documentElement.dataset.amendment = "held";
            });
          };
        }""", f"/api/visits/{visit_a}/checkins/amend")
        submit.evaluate("""node => {
          const done = new MutationObserver(() => {
            if (node.disabled) return;
            document.documentElement.dataset.amendment = "finished";
            done.disconnect();
          });
          done.observe(node, { attributeFilter: ["disabled"] });
        }""")
        with page.expect_response(f"**/api/visits/{visit_a}/checkins/amend") as old:
            submit.click()
        assert old.value.ok
        expect(page.locator("html")).to_have_attribute("data-amendment", "held")

        other = context.new_page()
        other.goto(address + "/preparation#invite=" + invite_b)
        expect(other.get_by_role("heading", name=label_b, exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name=label_b, exact=True)).to_be_visible()
        amend.click()
        editor.fill(text_b)
        page.evaluate("() => window.releaseAmendment()")
        expect(page.locator("html")).to_have_attribute("data-amendment", "finished")
        expect(editor).to_have_value(text_b)
        expect(editor).to_be_focused()
        expect(page.get_by_text(text_a, exact=True)).to_have_count(0)

        with page.expect_response(f"**/api/visits/{visit_b}/checkins/amend") as current:
            submit.click()
        assert current.value.ok
        assert current.value.request.headers["x-continu-actor"] != old.value.request.headers["x-continu-actor"]
        expect(page.get_by_text(text_b, exact=True)).to_be_visible()


def test_pending_device_permission_stays_with_the_original_patient(browser, cadence):
    from uuid import uuid4

    from test_device_reminders import FakePush, subscription

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成设备医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成设备护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    plan = {"kind": "check-appointment", "instruction": "合成复诊安排。", "provenance": "合成签署",
            "contact": "010-55550123", "appointment": (first + timedelta(days=4)).isoformat()}
    label_a, label_b = "合成提醒患者甲", "合成提醒患者乙"

    def publish(label):
        visit = store.publish(doctor, {**plan, "label": label}, uuid4().hex, nurse=nurse_id)["id"]
        scheduler.sign(doctor, visit, fields)
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        return visit, invite

    visit_a, invite_a = publish(label_a)
    visit_b, invite_b = publish(label_b)
    with (
        voice_browser_server(store.path, None, push_transport=FakePush()) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
    ):
        context.add_init_script("""(() => {
          const raw = SUBSCRIPTION;
          const enrolled = "synthetic-push-shared";
          const current = {
            toJSON: () => ({endpoint: raw.endpoint, keys: {p256dh: raw.p256dh, auth: raw.auth}}),
            unsubscribe: async () => {
              localStorage.removeItem(enrolled);
              localStorage.setItem("synthetic-push-unsubscribed", "true");
              return true;
            },
          };
          const subscribe = () => {
            localStorage.setItem(enrolled, "true");
            return current;
          };
          const manager = {
            getSubscription: async () => localStorage.getItem(enrolled) && current || undefined,
            subscribe: async () => window.holdPermission ? new Promise(resolve => {
              window.finishPermission = () => resolve(subscribe());
              document.documentElement.dataset.permission = "held";
            }) : subscribe(),
          };
          Object.defineProperty(window, "Notification", {configurable: true, value: {permission: "granted"}});
          Object.defineProperty(ServiceWorkerRegistration.prototype, "pushManager", {get: () => manager});
        })();""".replace("SUBSCRIPTION", json.dumps(subscription())))

        page = context.new_page()
        outgoing = []
        page.on("request", lambda request: outgoing.append(request.url)
                if request.method == "POST" and request.url.endswith("/device-reminders") else None)
        page.goto(address + "/preparation#invite=" + invite_a)
        expect(page.get_by_role("heading", name=label_a, exact=True)).to_be_visible()
        card = page.get_by_role("region", name="设备提醒")
        button = card.get_by_role("button", name="开启这台设备的提醒", exact=True)
        expect(button).to_be_enabled()
        button.evaluate("""node => {
          window.holdPermission = true;
          const done = new MutationObserver(() => {
            if (node.disabled) return;
            document.documentElement.dataset.permission = "finished";
            done.disconnect();
          });
          done.observe(node, { attributeFilter: ["disabled"] });
        }""")
        button.click()
        expect(page.locator("html")).to_have_attribute("data-permission", "held")

        other = context.new_page()
        other.goto(address + "/preparation#invite=" + invite_b)
        expect(other.get_by_role("heading", name=label_b, exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name=label_b, exact=True)).to_be_visible()
        expect(card.get_by_role("status")).to_have_text("未开启")
        other_card = other.get_by_role("region", name="设备提醒")
        with other.expect_response(f"**/api/visits/{visit_b}/device-reminders") as enabled:
            other_card.get_by_role("button", name="开启这台设备的提醒", exact=True).click()
        assert enabled.value.ok and enabled.value.request.method == "POST"
        expect(other_card.get_by_role("status")).to_have_text("这台设备已开启")

        page.evaluate("() => window.finishPermission()")
        expect(page.locator("html")).to_have_attribute("data-permission", "finished")
        assert not outgoing
        assert other.evaluate("""() => localStorage.getItem("synthetic-push-shared") === "true"
          && !localStorage.getItem("synthetic-push-unsubscribed")""")
        with store.tx() as db:
            assert [row["visit_id"] for row in db.execute("SELECT visit_id FROM followup_push_devices")] == [visit_b]
            assert not db.execute("SELECT 1 FROM access_events WHERE visit_id=? AND action='enabled_device_reminders'",
                                  (visit_a,)).fetchone()


@pytest.mark.parametrize("work", ["report", "question", "trend"])
def test_clinician_keeps_each_unsent_reply_with_its_own_visit(browser, cadence, work):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    first_day = move(0, 8).date()
    role = "nurse" if work == "question" else "doctor"
    _, doctor_key = store.issue_staff("合成轮班医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成轮班护士", "nurse")
    successor, _ = store.issue_staff("合成备用医护", role)
    _, terminal_key = store.issue_staff("合成轮班终端", "terminal")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    terminal = store.login(terminal_key)
    plan = {"kind": "check-appointment", "instruction": "合成复诊安排。", "provenance": "合成签署",
            "contact": "010-55550123", "appointment": (first_day + timedelta(days=4)).isoformat()}
    cases = ("合成轮班患者甲", "合成轮班患者乙")
    first, second = "给第一位患者正在整理的回复。", "第二位患者还有一段待核对。"

    visits = []
    patients = []
    for label in cases:
        visit = store.publish(doctor, {**plan, "label": label}, uuid4().hex, nurse=nurse_id)["id"]
        visits.append(visit)
        invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
        patient = store.login(invite, role="patient")
        patients.append(patient)
        if work == "report":
            report = store.record_checkin(patient, visit, 1, "worse", "合成患者近况。", uuid4().hex)
            store.refer_checkin(nurse, visit, report)
        elif work == "question":
            store.advance(patient, visit, 1, 0, uuid4().hex, "ask", "合成患者有个问题。")
        else:
            scheduler.sign(doctor, visit, fields)
    if work == "trend":
        for day in range(2):
            move(day, 10)
            for visit, patient in zip(visits, patients, strict=True):
                store.record_checkin(patient, visit, 1, "worse", f"第{day + 1}天的合成近况。", uuid4().hex)

    credential = doctor_key if role == "doctor" else nurse_key
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
    ):
        page = context.new_page()
        page.goto(address)
        posts = []
        page.on("request", lambda request: posts.append(request.url)
                if request.method == "POST" and "/api/visits/" in request.url else None)
        labels = {"report": "写下给患者的近况回复", "question": "发给患者的回复", "trend": "如需回复患者，可写在这里"}
        editor = page.get_by_label(labels[work], exact=True)
        back = page.get_by_role("button", name="返回计划列表", exact=True)

        def login():
            page.get_by_label("访问码", exact=True).fill(credential)
            page.get_by_role("button", name="进入工作区", exact=True).click()

        def open_case(label):
            page.get_by_role("region", name="患者队列").get_by_role("button", name=label).click()
            expect(page.get_by_role("heading", name=label, exact=True)).to_be_visible()

        login()
        open_case(cases[0])
        editor.fill(first)
        back.click()
        open_case(cases[1])
        expect(editor).to_have_value("")
        expect(page.get_by_text(first, exact=True)).to_have_count(0)
        editor.fill(second)
        back.click()
        open_case(cases[0])
        expect(editor).to_have_value(first)
        expect(page.get_by_text(second, exact=True)).to_have_count(0)
        assert page.evaluate("""texts => [localStorage, sessionStorage].every(storage =>
          Object.values(storage).every(value => texts.every(text => !value.includes(text))))""", [first, second])
        assert not posts
        back.click()
        open_case(cases[1])
        expect(editor).to_have_value(second)

        original = store.session_account(doctor if role == "doctor" else nurse)
        renewed = []

        def handoff_between_case_and_reports(_source):
            for owner in (successor, original):
                row = next(item for item in store.terminal_status(terminal)["visits"] if item["id"] == visits[0])
                store.terminal_reassign(terminal, visits[0], role, owner, row[role + "_basis"], uuid4().hex)
                renewed.append(owner)
        page.expose_binding("handoffBetweenCaseAndReports", handoff_between_case_and_reports)
        page.evaluate("""path => {
          const fetchNow = window.fetch;
          window.fetch = async (url, options) => {
            if (url === path) {
              window.fetch = fetchNow;
              await window.handoffBetweenCaseAndReports();
            }
            return fetchNow(url, options);
          };
        }""", f"/api/visits/{visits[0]}/checkins")
        expect(editor).to_have_value(second)
        back.click()
        open_case(cases[0])
        assert renewed == [successor, original]
        expect(editor).to_have_value("")
        editor.fill("重新接手后还没发送的内容。")
        back.click()
        open_case(cases[1])
        expect(editor).to_have_value(second)
        page.get_by_role("button", name="退出", exact=True).click()
        login()
        open_case(cases[0])
        expect(editor).to_have_value("")
        assert not posts
        capture(page, "reset-permission-" + work, full_page=False)


@pytest.mark.parametrize("operation", ["close", "book"])
def test_nurse_callback_reopens_the_same_task_with_elapsed_dates(browser, cadence, monkeypatch, operation):
    from uuid import uuid4

    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成随访医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成随访护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    first = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成断网回访", "instruction": "合成复诊安排。",
        "provenance": "合成签署", "contact": "010-55550123", "appointment": (first + timedelta(days=4)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    store.detail(store.login(invite, role="patient"), visit)
    move(0, 17)
    original = scheduler.status(nurse, visit)["tasks"][0]
    if operation == "book":
        scheduler.act(nurse, visit, original["id"], "no_answer", uuid4().hex, "", original["basis"])
    tick = scheduler.tick
    monkeypatch.setattr(type(scheduler), "tick", lambda *_args: None)
    with (
        voice_browser_server(store.path, None) as address,
        browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True) as context,
    ):
        page = context.new_page()
        page.goto(address)
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        page.get_by_role("region", name="患者队列").get_by_role("button", name="合成断网回访").click()
        card = page.get_by_role("region", name="请电话核对近况")
        expect(card.get_by_text("1 天待核对", exact=False)).to_be_visible()
        now = move(1, 18, tick=False)
        finish = card.get_by_role("button", name="已联系并完成回访", exact=True)
        if operation == "book":
            card.get_by_text("安排下次回拨", exact=True).click()
            time_field = card.get_by_label("回拨时间（上海时间）")
            date_time = now.date().isoformat() + "T19:00"
            time_field.fill(date_time)
            submit = card.get_by_role("button", name="保存回拨时间", exact=True)
        else:
            submit = finish
        with page.expect_response("**/cadence/" + ("callback" if operation == "book" else "action")) as old:
            submit.click()
        assert old.value.status == 409
        expect(card.get_by_text("2 天待核对", exact=False)).to_have_text(
            f"2 天待核对 · {first.month}月{first.day}日、{now.month}月{now.day}日",
        )
        expect(card).to_be_focused()
        expect(page.get_by_role("alert")).to_contain_text("核对待回访日期")
        assert scheduler.status(nurse, visit)["tasks"][0]["id"] == original["id"]
        capture(page, "nurse-review-elapsed-days-" + operation, full_page=False)

        if operation == "book":
            expect(time_field).to_have_value(date_time)
            card.get_by_role("button", name="已核对，继续调整回拨", exact=True).click()
            expect(time_field).to_be_focused()
            expect(time_field).to_have_value(date_time)
            submit.click()
            expect(card.get_by_text("下次回拨 ·", exact=False)).to_contain_text("19:00")

        with page.expect_response("**/cadence/action") as completed:
            finish.click()
        assert completed.value.ok and completed.value.request.post_data_json["task"] == original["id"]
        expect(page.get_by_role("region", name="回访已结束")).to_be_focused()
        tick(now)
        assert len(scheduler.status(nurse, visit)["tasks"]) == 1


def test_mobile_browser_photo_stays_on_device_and_only_sends_selected_text(tmp_path, browser):
    import struct
    import zlib
    from uuid import uuid4

    from continucare_v2.browser_ocr import OCR_ASSETS

    assets = tmp_path / "browser-ocr"
    assets.mkdir()
    for name in OCR_ASSETS:
        (assets / name).touch()
    result = "识别的合成日期：11月30日\n原图里未选中的内容"
    (assets / "worker.min.js").write_text("""self.addEventListener("message", ({data}) => {
      const accepted = data.action !== "loadLanguage" || data.payload.options.cacheMethod === "none";
      const imageReady = data.action !== "recognize" || data.payload.image instanceof Uint8Array;
      self.postMessage({jobId: data.jobId, status: accepted && imageReady ? "resolve" : "reject",
                        data: {text: RESULT, confidence: 85}});
    });""".replace("RESULT", json.dumps(result.replace("识别", "识 别"))), encoding="utf-8")
    store = PilotStore(tmp_path / "mobile-photo.sqlite")
    _, doctor_key = store.issue_staff("合成照片医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成照片护士", "nurse")
    doctor, nurse = store.login(doctor_key), store.login(nurse_key)
    appointment = (local_day() + timedelta(days=3)).isoformat()
    plan = {"kind": "check-appointment", "instruction": "请带合成出院小结。", "provenance": "合成签署",
            "contact": "010-55550123", "appointment": appointment}
    labels = ["合成手机照片患者甲", "合成手机照片患者乙"]
    invites = []
    cases = []
    for label in labels:
        visit = store.publish(doctor, {**plan, "label": label}, uuid4().hex, nurse=nurse_id)["id"]
        cases.append(visit)
        invites.append(store.release_invitation(nurse, visit, 1, uuid4().hex))
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    def photo_fixture(faint_mark):
        row = b"\x00" + bytes([251, 250, 249, 249, 250, 251]) * 15
        pixels = bytearray(row * 60)
        if faint_mark:
            pixels[30 * len(row) + 1 + 15 * 3] = 245
        photo_bytes = b"\x89PNG\r\n\x1a\n"
        photo_bytes += chunk(b"IHDR", struct.pack(">IIBBBBB", 30, 60, 8, 2, 0, 0, 0))
        photo_bytes += chunk(b"IDAT", zlib.compress(pixels))
        photo_bytes += chunk(b"IEND", b"")
        return {"name": "patient-synthetic-photo.png", "mimeType": "image/png", "buffer": photo_bytes}

    photo_file = photo_fixture(faint_mark=True)
    with (
        voice_browser_server(store.path, None, browser_ocr_assets=assets) as address,
        browser.new_context(viewport={"width": 320, "height": 720}, has_touch=True) as context,
    ):
        context.add_init_script("""(() => {
          const NativeWorker = window.Worker;
          window.Worker = class extends NativeWorker {
            postMessage(job, transfer) {
              if (job.action === "recognize") {
                const png = new DataView(job.payload.image.buffer);
                document.documentElement.dataset.ocrImageSize = png.getUint32(16) + "x" + png.getUint32(20);
              }
              if (job.action === "recognize" && window.holdPhoto) {
                document.documentElement.dataset.ocrHeld = "true";
                window.releasePhoto = () => this.onmessage({data: {jobId: job.jobId,
                  status: "resolve", data: {text: "甲的延迟识别", confidence: 90}}});
              } else super.postMessage(job, transfer);
            }
            terminate() {
              document.documentElement.dataset.ocrTerminated = "true";
              super.terminate();
            }
          };
        })();""")
        page = context.new_page()
        page.goto(address + "/preparation#invite=" + invites[0])
        expect(page.get_by_role("heading", name=labels[0], exact=True)).to_be_visible()
        question = page.get_by_label("我想问")
        text = page.get_by_label("核对识别文字")
        picture = page.get_by_alt_text("本机待核对的原图")
        title = page.get_by_text("拍照取字", exact=True)
        picker = page.get_by_label("选择资料图片")
        ask = page.get_by_role("button", name="提问", exact=True)
        started = "复诊需要带什么？"
        question.fill(started)
        requests = []
        page.on("request", lambda request: requests.append((request.method, request.url))
                if request.url.startswith(("http:", "https:")) else None)
        title.click()
        context.set_offline(True)
        picker.set_input_files(photo_fixture(faint_mark=False))
        page.get_by_role("button", name="识别文字", exact=True).click()
        expect(page.get_by_role("status").filter(has_text="这张图片没读出文字")).to_be_visible()
        expect(text).to_be_visible()
        assert not requests
        page.get_by_role("button", name="移除照片", exact=True).click()
        with page.expect_file_chooser() as selected:
            page.get_by_role("button", name="拍照或选图", exact=True).click()
        selected.value.set_files(photo_file)
        expect(text).to_be_visible()
        expect(text).to_have_value("")
        expect(picture).to_be_visible()
        assert not requests
        page.get_by_role("button", name="顺时针旋转 90°").click()
        expect(picture).to_have_js_property("naturalWidth", 60)
        expect(picture).to_have_js_property("naturalHeight", 30)
        page.get_by_role("button", name="放大照片").click()
        assert page.get_by_role("region", name="照片预览").evaluate("node => node.scrollWidth > node.clientWidth")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("button", name="还原照片大小").click()
        page.get_by_role("button", name="识别文字", exact=True).click()
        expect(page.get_by_role("status").filter(has_text="本机识别资源还没就绪")).to_be_visible()
        expect(text).to_be_visible()
        expect(picture).to_be_visible()
        expect(question).to_have_value(started)
        context.set_offline(False)
        page.get_by_role("button", name="重新取字", exact=True).click()
        expect(page.get_by_role("checkbox", name=result.splitlines()[0])).to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-ocr-image-size", "60x30")
        expect(text).to_have_value("")
        expect(picture).to_be_visible()
        assert any(url.endswith("/browser-ocr/worker.min.js") for method, url in requests if method == "GET")
        assert all(method == "GET" and photo_file["name"] not in url for method, url in requests)
        requests.clear()

        context.set_offline(True)
        picker.set_input_files(photo_file)
        page.get_by_role("button", name="识别文字", exact=True).click()
        first_line = page.get_by_role("checkbox", name=result.splitlines()[0])
        expect(first_line).to_be_visible()
        first_line.check()
        expect(text).to_have_value(result.splitlines()[0])
        assert not requests
        corrected = "识别的合成日期：11月29日"
        text.fill(corrected)
        page.get_by_role("button", name="加入问题", exact=True).click()
        final = started + "\n" + corrected
        expect(question).to_have_value(final)
        expect(question).to_be_focused()
        ask.click()
        expect(page.get_by_role("alert")).to_contain_text("照片和问题已保留")
        expect(picture).to_be_visible()
        expect(question).to_have_value(final)
        context.set_offline(False)
        with page.expect_response("**/ask-plan") as sent:
            ask.click()
        assert sent.value.ok and sent.value.request.post_data_json["question"] == final
        expect(page.locator("#personal-answer")).to_contain_text("请带合成出院小结")
        assert picture.is_visible()

        context.set_offline(True)
        report = page.get_by_label("想告诉护士的变化")
        own_words = "今天按约填写这条合成近况。"
        report.fill(own_words)
        add_to_report = page.get_by_role("button", name="加入近况草稿", exact=True)
        post_count = sum(method == "POST" for method, _ in requests)
        text.fill(corrected + "\n另一行不加入近况")
        text.evaluate("(node, end) => node.setSelectionRange(0, end)", len(corrected))
        add_to_report.click(timeout=2500)
        composed_report = own_words + "\n\n照片核对文字\n" + corrected
        expect(report).to_have_value(composed_report)
        expect(report).to_be_focused()
        expect(page.get_by_text("已加入近况草稿。核对后可提交给医护。", exact=True)).to_be_visible()
        add_to_report.click()
        expect(report).to_have_value(composed_report)
        assert sum(method == "POST" for method, _ in requests) == post_count
        context.set_offline(False)
        page.get_by_label("和上次比怎么样？").select_option("same")
        with page.expect_response(lambda response: response.url.endswith("/checkins")
                                  and response.request.method == "POST") as reported:
            page.get_by_role("button", name="提交近况", exact=True).click()
        assert reported.value.ok
        assert reported.value.request.post_data_json["body"] == composed_report
        assert reported.value.request.post_data_json["separate"] == "1"
        expect(page.get_by_text(composed_report, exact=True)).to_be_visible()
        assert picture.is_visible()

        page.evaluate("() => { window.holdPhoto = true; }")
        page.get_by_role("button", name="重新取字", exact=True).click()
        expect(page.locator("html")).to_have_attribute("data-ocr-held", "true")
        handwritten = "对照原图手填的合成文字。"
        text.fill(handwritten)
        text.evaluate("node => node.setSelectionRange(3, 7)")
        verifying = text.element_handle()
        page.evaluate("() => window.releasePhoto()")
        expect(page.get_by_role("checkbox", name="甲的延迟识别")).to_be_visible()
        expect(text).to_have_value(handwritten)
        expect(text).to_be_focused()
        assert verifying.evaluate("node => node.isConnected && node.selectionStart === 3 && node.selectionEnd === 7")
        capture(page, "phone-photo-review-preserves-the-handwritten-edit", full_page=False)

        page.evaluate("() => delete document.documentElement.dataset.ocrTerminated")
        store.replace(doctor, cases[0], 1, False, {**plan, "label": labels[0], "instruction": "新版合成准备说明。"})
        expect(title).to_have_count(0, timeout=8500)
        expect(picture).to_have_count(0)
        expect(page.locator("html")).to_have_attribute("data-ocr-terminated", "true")
        page.get_by_role("button", name="更新计划", exact=True).click()
        title.click()
        page.evaluate("() => { window.holdPhoto = true; }")
        page.evaluate("() => { delete document.documentElement.dataset.ocrTerminated; delete document.documentElement.dataset.ocrHeld; }")
        picker.set_input_files(photo_file)
        page.get_by_role("button", name="识别文字", exact=True).click()
        expect(page.locator("html")).to_have_attribute("data-ocr-held", "true")
        old_picker = picker.element_handle()
        other = context.new_page()
        other.goto(address + "/preparation#invite=" + invites[1])
        expect(page.get_by_role("heading", name=labels[1], exact=True)).to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-ocr-terminated", "true")
        question.fill("乙正在写的问题")
        page.evaluate("() => window.releasePhoto()")
        old_picker.evaluate("""node => {
          const items = new DataTransfer();
          items.items.add(new File(["old synthetic image"], "detached.png", {type: "image/png"}));
          node.files = items.files;
          node.dispatchEvent(new Event("change"));
        }""")
        page.get_by_role("button", name="更新计划", exact=True).click()
        expect(picture).to_have_count(0)
        expect(text).to_have_value("")
        expect(question).to_have_value("乙正在写的问题")
        assert not any("/photo/" in url for _, url in requests)


def test_photo_text_over_limit_stays_editable(demo_url, browser):
    context = browser.new_context()
    page = context.new_page()

    def expose_scanner(route):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "ocr_ready": True})

    page.route("**/api/state", expose_scanner)
    page.route("**/api/ocr", lambda route: route.fulfill(
        json={"text": "合成文字。" * 260, "lines": 6, "uncertain": 0, "truncated": False},
    ))
    page.goto(demo_url + "/journal")
    composer = page.get_by_role("textbox", name="用自己的话写一条随访")
    original = "留在随访里的原话。"
    composer.fill(original)
    page.get_by_role("button", name="照片转文字").click()
    with page.expect_file_chooser() as chooser:
        page.get_by_role("button", name="选图片").click()
    chooser.value.set_files({
        "name": "synthetic.png", "mimeType": "image/png",
        "buffer": base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aOZkAAAAASUVORK5CYII="
        ),
    })
    page.get_by_role("button", name="开始识别").click()
    transcript = page.get_by_role("textbox", name="识别草稿")
    expect(transcript).to_have_value("合成文字。" * 260)
    attach = page.get_by_role("button", name="核对后带入随访")
    attach.click()
    expect(page.get_by_text("请删减识别草稿", exact=False)).to_be_visible()
    expect(transcript).to_be_focused()
    expect(page.get_by_alt_text("待识别照片")).to_be_visible()
    expect(composer).to_have_value(original)
    transcript.fill("核对后的合成文字。")
    attach.click()
    expect(transcript).to_have_count(0)
    expect(composer).to_have_value(original + "\n照片转写：\n核对后的合成文字。")
    context.close()


def test_knowledge_workspace_keeps_provenance_context_and_journal_text(demo_url, browser):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(demo_url + "/journal")
    composer = page.get_by_role("textbox", name="用自己的话写一条随访")
    expect(composer).to_be_visible()
    composer.fill("昨晚走了十分钟。")
    page.get_by_role("button", name="知识助手", exact=True).click()
    expect(page.get_by_role("heading", name="随访知识助手")).to_be_visible()

    search = page.get_by_role("textbox", name="输入随访资料问题")
    search.fill("药单怎么整理？我漏服了，还能补服吗？")
    submit = page.get_by_role("button", name="查找依据")
    with page.expect_response(lambda r: r.url.endswith("/api/evidence") and r.request.method == "POST") as answered:
        submit.click()
    diagnostics = answered.value.json()["result"]
    assert diagnostics["release_digest"] and diagnostics["trace"]
    outcome = page.get_by_role("region", name="本轮问答")
    expect(outcome.get_by_text("有出处", exact=True)).to_be_visible()
    expect(outcome.get_by_text("请与医护确认", exact=True)).to_be_visible()
    expect(outcome.locator("h4")).to_have_count(1)
    outcome.get_by_text("出处 · FDA", exact=False).click()
    expect(outcome.get_by_role("link", name="My Medicine Record")).to_have_attribute(
        "href", "https://www.fda.gov/media/73856/download"
    )
    expect(outcome.get_by_text("这次回答怎么得到的", exact=True)).to_have_count(0)
    expect(outcome.get_by_text("资料包指纹", exact=False)).to_have_count(0)
    capture(page, "evidence-1440x900")

    outcome.get_by_role("button", name="继续问这条资料：整理一份用药清单").click()
    expect(page.get_by_text("接着问「整理一份用药清单」")).to_be_visible()
    expect(search).to_be_focused()
    search.fill("那张要怎么准备？")
    submit.click()
    expect(outcome.get_by_text("本轮使用了你选定的一条资料。")).to_be_visible()

    outcome.get_by_role("button", name="继续问这条资料：整理一份用药清单").click()
    search.fill("那我漏服了，还能补服吗？")
    submit.click()
    expect(outcome.get_by_role("button", name="带入随访")).to_be_visible()
    outcome.get_by_role("button", name="带入随访").click()
    expect(composer).to_have_value(
        "昨晚走了十分钟。\n关于《整理一份用药清单》：那我漏服了，还能补服吗？"
    )
    page.get_by_role("button", name="整理成草稿").click()
    expect(page.get_by_role("textbox", name="我想问医护的问题")).to_have_value(
        "关于《整理一份用药清单》：那我漏服了，还能补服吗？"
    )
    page.get_by_role("button", name="确认并提交").click()
    expect(page.get_by_text("待护士处理", exact=True)).to_be_visible()
    page.get_by_role("button", name="护士", exact=True).click()
    expect(page.get_by_text("关于《整理一份用药清单》：那我漏服了，还能补服吗？", exact=False).first).to_be_visible()
    page.get_by_role("button", name="随访资料", exact=True).click()
    expect(page.get_by_role("heading", name="随访资料库").first).to_be_visible()
    expect(page.get_by_role("textbox", name="输入随访资料问题")).to_have_count(0)
    expect(page.get_by_text("那我漏服了", exact=False)).to_have_count(0)

    page.get_by_role("button", name="患者", exact=True).click()
    page.get_by_role("button", name="知识助手", exact=True).click()
    page.reload()
    assert page.url == demo_url + "/knowledge"
    expect(outcome.get_by_text("那我漏服了，还能补服吗？", exact=True).first).to_be_visible()
    expect(page.get_by_text("最近问答", exact=True)).to_be_visible()
    assert not errors
    context.close()


def test_mobile_knowledge_history_loading_keeps_focus(demo_url, browser):
    context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce", has_touch=True)
    page = context.new_page()
    page.goto(demo_url + "/journal")
    paused = []
    page.route("**/api/evidence", lambda route: paused.append(route), times=1)
    page.get_by_role("button", name="知识助手", exact=True).click()
    expect(page.get_by_text("正在恢复问答记录…")).to_be_visible()
    assert len(paused) == 1
    suggestion = page.get_by_role("button", name="症状怎么记", exact=True)
    suggestion.focus()
    paused[0].continue_()
    expect(page.get_by_text("正在恢复问答记录…")).to_have_count(0)
    expect(suggestion).to_be_focused()
    suggestion.click()
    search = page.get_by_role("textbox", name="输入随访资料问题")
    expect(search).to_be_focused()
    expect(search).to_have_value("这几天的症状怎么记？")
    page.get_by_role("button", name="查找依据").click()
    expect(page.get_by_role("region", name="本轮问答").get_by_text("有出处")).to_be_visible()
    page.get_by_role("heading", name="随访知识助手").scroll_into_view_if_needed()
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    capture(page, "evidence-390x844")
    page.get_by_role("button", name="展开资料库").click()
    button = page.get_by_role("button", name="就这条资料提问：视频复诊前准备")
    expect(button).to_be_visible()
    capture(page, "evidence-library-390x844")
    button.click()
    expect(search).to_have_value("想了解《视频复诊前准备》。")
    page.go_back()
    expect(page.get_by_role("heading", name="院外随访日志")).to_be_visible()
    context.close()


def test_failed_evidence_request_preserves_question_and_history_progress(demo_url, browser):
    context = browser.new_context()
    page = context.new_page()
    page.goto(demo_url + "/journal")
    paused = {}

    def pause(route):
        paused[route.request.method] = route

    page.route("**/api/evidence", pause)
    page.get_by_role("button", name="知识助手", exact=True).click()
    pending_history = page.get_by_text("正在恢复问答记录…")
    expect(pending_history).to_be_visible()
    search = page.get_by_role("textbox", name="输入随访资料问题")
    search.fill("症状怎么记？")
    with page.expect_request(lambda request: request.url.endswith("/api/evidence") and request.method == "POST"):
        page.get_by_role("button", name="查找依据").click()
    paused["GET"].continue_()
    expect(pending_history).to_have_count(0)
    paused["POST"].fulfill(status=503)
    expect(page.get_by_text("连接暂时不可用，请稍后重试。")).to_be_visible()
    expect(search).to_have_value("症状怎么记？")
    page.unroute("**/api/evidence", pause)
    page.get_by_role("button", name="查找依据").click()
    expect(page.get_by_role("region", name="本轮问答").get_by_text("有出处")).to_be_visible()
    context.close()


def test_patient_owns_the_next_step_and_can_ask_for_specific_help(demo_url, browser):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    page.goto(demo_url)
    expect(page.get_by_role("heading", name="复诊下一步")).to_be_visible()
    expect(page.get_by_role("heading", name="把复诊资料收在一起")).to_be_visible()
    capture(page, "care-start-1440x900")
    page.get_by_role("checkbox", name="找到出院小结").click()
    expect(page.get_by_role("checkbox", name="找到出院小结")).to_be_checked()
    page.get_by_role("button", name="我卡住了").click()
    expect(page.get_by_role("heading", name="怎么接着准备？")).to_be_focused()
    page.get_by_role("button", name="继续", exact=False).last.click()
    expect(page.get_by_text("复诊预约照常。", exact=False)).to_be_visible()
    capture(page, "care-later-1440x900")
    page.get_by_role("button", name="护士", exact=True).click()
    expect(page.get_by_role("heading", name="暂无协助请求")).to_be_visible()

    page.get_by_role("button", name="患者", exact=True).click()
    page.get_by_role("button", name="把复诊资料收在一起", exact=False).click()
    page.get_by_role("button", name="现在继续").click()
    expect(page.get_by_role("checkbox", name="找到出院小结")).to_be_checked()
    page.get_by_role("checkbox", name="整理目前的用药清单").click()
    expect(page.get_by_role("checkbox", name="整理目前的用药清单")).to_be_checked()
    page.get_by_role("button", name="我已办妥").click()
    expect(page.get_by_text("已记下，这是你确认完成的一项准备。")).to_be_visible()

    page.get_by_role("button", name="把复诊想问的事写下来", exact=False).click()
    page.get_by_role("button", name="我卡住了").click()
    page.get_by_role("button", name="请医生确认").click()
    page.get_by_label("想请医生确认什么？").fill("之前写好的问题可以带去逐项核对吗？")
    page.get_by_role("button", name="发给医生").click()
    expect(page.get_by_text("已交给医生。回复会留在这里。")).to_be_visible()
    page.get_by_role("button", name="护士", exact=True).click()
    expect(page.get_by_role("heading", name="暂无协助请求")).to_be_visible()
    page.get_by_role("button", name="医生", exact=True).click()
    expect(page.get_by_text("之前写好的问题可以带去逐项核对吗？")).to_be_visible()
    expect(page.get_by_role("checkbox")).to_have_count(0)
    page.get_by_label("发给患者的回复").fill("可以把问题带到诊室，我们一起逐项核对。")
    page.get_by_role("button", name="把回复交还给患者").click()
    expect(page.get_by_text("等待患者办妥后确认。")).to_be_visible()
    page.get_by_role("button", name="患者", exact=True).click()
    expect(page.get_by_text("可以把问题带到诊室，我们一起逐项核对。")).to_be_visible()
    expect(page.get_by_role("progressbar")).to_have_attribute("value", "1")
    capture(page, "care-returned-1440x900")
    page.get_by_role("checkbox", name="写下最想确认的问题").click()
    expect(page.get_by_role("checkbox", name="写下最想确认的问题")).to_be_checked()
    page.get_by_role("button", name="我已办妥").click()
    expect(page.get_by_role("progressbar")).to_have_attribute("value", "2")
    page.reload()
    expect(page.get_by_role("progressbar")).to_have_attribute("value", "2")
    context.close()


def test_authenticated_plan_publication_and_patient_action(tmp_path, browser):
    database = tmp_path / "pilot.sqlite"
    _, coordinator_code = PilotStore(database).coordinator("协调员核验")

    def login(page, address, code):
        page.goto(address + "/preparation")
        page.get_by_label("访问码").fill(code)
        page.get_by_role("button", name="进入工作区").click()
        expect(page.get_by_role("button", name="退出", exact=True)).to_be_visible()

    with live_url(database, "--pilot") as address:
        coordinator = browser.new_context(viewport={"width": 1440, "height": 900})
        patient = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
        staff, member = coordinator.new_page(), patient.new_page()
        login(staff, address, coordinator_code)
        expect(staff.get_by_role("heading", name="待处理随访")).to_be_visible()
        staff.get_by_label("患者称呼或院内代号").fill("工作流核验患者")
        staff.get_by_label("复诊日期").fill((local_day() + timedelta(days=6)).isoformat())
        staff.get_by_label("要给患者的准备说明").fill("请从准备袋取出核对过的出院小结。")
        staff.get_by_label("出处或核对依据").fill("核验预约单 · A")
        staff.get_by_label("人工联系渠道和接听时段").fill("核验窗口 · 工作日上午")
        with staff.expect_response(lambda result: result.url.endswith("/api/visits") and result.status == 201) as created:
            staff.get_by_role("button", name="签发并生成访问码").click()
        login(member, address, created.value.json()["access_code"])
        expect(member.get_by_text("请从准备袋取出核对过的出院小结。")).to_be_visible()
        assert member.evaluate("document.documentElement.scrollWidth === innerWidth")
        capture(member, "pilot-390x844")

        question = member.get_by_label("我想问")
        question.fill("药单怎么整理？我漏服了，还能补服吗？")
        member.get_by_role("button", name="提问", exact=True).click()
        result = member.locator("#personal-answer")
        expect(result.get_by_role("heading", name="药单怎么整理？")).to_be_visible()
        expect(result.get_by_role("link", name="整理一份用药清单", exact=False)).to_have_attribute(
            "href", "https://www.fda.gov/media/73856/download",
        )
        expect(result.get_by_text("请联系开药科室或随访人员核对。", exact=False)).to_be_visible()
        expect(result.get_by_role("button", name="整理给护士")).to_be_visible()
        expect(result.get_by_text("资料库", exact=False)).to_have_count(0)
        capture(member, "patient-answer-and-what-to-do-next")
        question.fill("我没有找到出院小结。")
        member.get_by_role("button", name="提问", exact=True).click()
        expect(member.get_by_role("heading", name="资料与出处")).to_be_visible()
        expect(member.locator(".pilot-run summary").first).to_have_text("我没有找到出院小结。")
        expect(member.get_by_role("button", name="确认标记已准备")).to_have_count(0)
        question.fill("我已经找到了出院小结。")
        member.get_by_role("button", name="提问", exact=True).click()
        expect(member.get_by_role("checkbox", name="找到出院小结")).not_to_be_checked()
        member.get_by_role("button", name="确认标记已准备").click()
        expect(member.get_by_role("checkbox", name="找到出院小结")).to_be_checked()
        member.get_by_role("button", name="请协调员确认").click()
        member.get_by_label("想请协调员确认什么？").fill("还需要带打印件吗？")
        member.get_by_role("button", name="确认发送").click()
        expect(member.get_by_text("回复会回到这里。", exact=False)).to_be_visible()
        expect(staff.get_by_role("heading", name="工作流核验患者")).to_be_visible()
        staff.get_by_role("button", name="更新计划").click()
        expect(staff.get_by_text("还需要带打印件吗？")).to_be_visible()
        staff.get_by_label("发给患者的回复").fill("请带上手头的材料，现场核对。")
        staff.get_by_role("button", name="发送给患者").click()
        expect(staff.get_by_text("由患者确认准备结果。", exact=False)).to_be_visible()
        staff.get_by_role("button", name="返回计划列表").click()
        plan = staff.get_by_role("button", name="工作流核验患者", exact=False)
        expect(plan).not_to_contain_text("null")
        capture(staff, "pilot-coordinator-1440x900")
        member.get_by_role("button", name="更新计划").click()
        expect(member.get_by_text("有新回复")).to_be_visible()
        member.get_by_role("button", name="我已办妥").click()
        expect(member.get_by_text("已保存你确认的准备结果。")).to_be_visible()
        member.reload()
        expect(member.get_by_text("已保存你确认的准备结果。")).to_be_visible()
        assert member.evaluate("localStorage.length === 0 && sessionStorage.length === 0")
        coordinator.close()
        patient.close()


def test_handoff_accessible_skip_does_not_reset_authentication(tmp_path, browser):
    from sys import platform

    from continucare_v2.handoff_app import agent_key

    database = tmp_path / "desk.sqlite"
    code_file = tmp_path / "desk.access.local"
    code = agent_key(code_file)
    with live_url(database, "--agent", "--agent-key-file", str(code_file)) as address:
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(address)
        expect(page.get_by_label("访问码", exact=True)).to_be_visible()
        page.keyboard.press("Alt+Tab" if browser.browser_type.name == "webkit" and platform == "darwin" else "Tab")
        expect(page.get_by_text("跳到工作区", exact=True)).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("main")).to_be_focused()
        page.get_by_label("访问码", exact=True).fill(code)
        page.get_by_role("button", name="打开工作区").click()
        expect(page.get_by_role("heading", name="准备下一班的随访")).to_be_visible()
        expect(page.get_by_role("group", name="资料入口")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        page.close()


def test_handoff_review_reopens_history_and_preview(tmp_path, browser):
    from continucare_v2.handoff_bench import appointment, bundle
    from continucare_v2.handoff_store import Ledger

    database = tmp_path / "handoff.sqlite"
    ledger = Ledger(database)
    run = ledger.start("合成复诊交班", [("A", "病例甲"), ("B", "病例乙")], connect=False)
    first, second = ledger.view(run)["cases"]
    stamp = (local_day() + timedelta(days=2)).isoformat()
    ledger.change(run, 1, first["id"], "import", bundle(appointment(start=stamp + "T09:00:00+08:00")))
    ledger.change(run, 2, first["id"], "approve")
    ledger.change(run, 3, second["id"], "import", bundle(appointment(patient="B", start=stamp + "T11:00:00+08:00")))
    with live_url(database, "--agent") as address:
        context = browser.new_context(viewport={"width": 390, "height": 800})
        try:
            page = context.new_page()
            page.goto(address + "/?run=" + run)
            key = database.with_suffix(".access.local").read_text().strip()
            page.get_by_label("访问码").fill(key)
            page.get_by_role("button", name="打开工作区").click()
            expect(page.get_by_text("1 条待人工确认")).to_be_visible()
            expect(page.get_by_text("0 条需核对来源")).to_be_visible()
            page.get_by_role("button", name="预览交班表").click()
            table = page.get_by_role("table")
            expect(table.get_by_role("row", name="病例甲", exact=False)).to_contain_text("09:00")
            expect(table.get_by_role("row", name="病例乙", exact=False)).not_to_contain_text("11:00")
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            page.get_by_role("button", name="关闭预览").click()
            page.get_by_role("button", name="病例甲", exact=False).click()
            page.get_by_role("button", name="打开交班问答").click()
            page.get_by_label("要核对什么").fill("那哪天复诊？")
            page.get_by_role("button", name="发送查询").click()
            expect(page.get_by_text("复诊日期为 " + stamp, exact=False)).to_be_visible()

            page.reload()
            page.get_by_role("button", name="病例乙", exact=False).click()
            page.get_by_role("button", name="打开交班问答").click()
            page.get_by_label("查询范围").select_option("remember")
            page.get_by_label("要核对什么").fill("那几点来？")
            page.get_by_role("button", name="发送查询").click()
            expect(page.get_by_text("报到时间为 09:00。", exact=False)).to_be_visible()
            expect(page.get_by_text("报到时间为 11:00。", exact=False)).to_have_count(0)
        finally:
            context.close()


def test_clinical_rag_provenance_is_visible_on_the_workbench(tmp_path, browser):
    from test_clinical_rag import FOLLOWUP_QUOTE, HOSPITAL_QUOTE, bundle, doc, followup

    from continucare_v2.handoff_store import Ledger

    database = tmp_path / "clinical.sqlite"
    ledger = Ledger(database)
    run = ledger.start("慢病证据核对", [("A", "演练病例")], connect=False)
    case = ledger.view(run)["cases"][0]["id"]
    ledger.import_clinical(run, 1, case, "record", bundle(doc()))
    ledger.import_clinical(run, 2, case, "followup", bundle(followup()))
    with live_url(database, "--agent") as address:
        context = browser.new_context(viewport={"width": 390, "height": 800})
        try:
            page = context.new_page()
            page.goto(address + "/?run=" + run)
            key = database.with_suffix(".access.local").read_text().strip()
            page.get_by_label("访问码").fill(key)
            page.get_by_role("button", name="打开工作区").click()
            page.get_by_role("button", name="打开交班问答").click()
            page.get_by_label("要核对什么").fill("核对病历和随访里糖化血红蛋白的依据")
            with page.expect_response(lambda r: r.url.endswith("/review") and r.request.method == "POST") as reviewed:
                page.get_by_role("button", name="发送查询").click()
            assert {"trace", "mode"}.isdisjoint(reviewed.value.json())
            assert ledger.view(run)["cases"][0]["result"]["trace"]
            rows = page.request.get(address + "/api/runs/" + run).json()["cases"]
            assert all("trace" not in entry["result"] for entry in rows)
            turns = page.request.get(address + "/api/runs/" + run + "/review").json()
            assert turns and all({"trace", "mode"}.isdisjoint(turn) for turn in turns)

            latest = page.get_by_role("article").first
            expect(latest.get_by_text("工具记录", exact=True)).to_have_count(0)
            expect(latest.get_by_text(HOSPITAL_QUOTE, exact=True)).to_be_visible()
            expect(latest.get_by_text(FOLLOWUP_QUOTE, exact=True)).to_be_visible()
            reference = latest.get_by_text("v3:DocumentReference/chart-a.description@5", exact=True)
            expect(reference).to_be_hidden()
            reference.locator("xpath=..").get_by_text("出处详情", exact=True).click()
            expect(reference).to_be_visible()
            capture(page, "handoff-justifications-with-expandable-references")
            expect(latest.get_by_role("link", name="美国 CDC", exact=False)).to_have_attribute(
                "href", "https://www.cdc.gov/diabetes/diabetes-testing/prediabetes-a1c-test.html",
            )
            expect(latest.get_by_text("离线导入", exact=False).first).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")

            page.get_by_label("查询范围").select_option("remember")
            page.get_by_label("要核对什么").fill("这个指标代表什么？")
            page.get_by_role("button", name="发送查询").click()
            expect(page.get_by_role("article").first.get_by_text("平均血糖水平", exact=False)).to_be_visible()
            expect(page.get_by_text(HOSPITAL_QUOTE, exact=True)).to_have_count(0)
        finally:
            context.close()


def test_workbench_groups_two_indicators_and_asks_before_using_an_ambiguous_reference(tmp_path, browser):
    from test_clinical_rag import (
        BP_QUOTE,
        BP_REPORT,
        FOLLOWUP_QUOTE,
        HOSPITAL_QUOTE,
        bundle,
        doc,
        followup,
    )

    from continucare_v2.handoff_store import Ledger

    database = tmp_path / "grouped-clinical.sqlite"
    ledger = Ledger(database)
    run = ledger.start("合成多项查证", [("A", "合成甲"), ("B", "合成乙")], connect=False)
    case, other_case = [item["id"] for item in ledger.view(run)["cases"]]
    ledger.import_clinical(run, 1, case, "record", bundle(doc(), doc(BP_QUOTE, identifier="chart-bp", encounter="two")))
    ledger.import_clinical(run, 2, case, "followup", bundle(
        followup(), followup(BP_REPORT, identifier="call-bp", encounter="three"),
    ))
    with live_url(database, "--agent") as address, browser.new_context(viewport={"width": 390, "height": 844}) as context:
        page = context.new_page()
        page.goto(address + "/?run=" + run)
        page.get_by_label("访问码").fill(database.with_suffix(".access.local").read_text().strip())
        page.get_by_role("button", name="打开工作区").click()
        page.get_by_role("button", name="打开交班问答").click()
        editor = page.get_by_label("要核对什么")
        latest = page.locator("#review-answer article").first
        editor.fill("请核对病历和随访记录里的血压和糖化血红蛋白，并分别给医学依据。")
        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = async (...args) => {
            const response = await fetchNow(...args);
            if (!args[0].endsWith("/review") || args[1]?.method !== "POST") return response;
            window.fetch = fetchNow;
            return new Promise(resolve => {
              window.releaseClinicalResult = () => resolve(response);
              document.documentElement.dataset.clinicalResultHeld = "true";
            });
          };
        }""")
        page.get_by_role("button", name="发送查询", exact=True).click()
        expect(page.locator("html")).to_have_attribute("data-clinical-result-held", "true")
        next_draft = "我要继续核对的合成问题。"
        editor.fill(next_draft)
        page.evaluate("window.releaseClinicalResult()")
        pressure = latest.get_by_role("region", name="家庭自测血压", exact=True)
        glucose = latest.get_by_role("region", name="糖化血红蛋白（HbA1c）", exact=True)
        expect(pressure.get_by_text(BP_QUOTE, exact=True)).to_be_visible()
        expect(pressure.get_by_text("无法核对为同次就诊", exact=False)).to_be_visible()
        expect(pressure.get_by_text(BP_REPORT, exact=True)).to_have_count(0)
        expect(glucose.get_by_text(HOSPITAL_QUOTE, exact=True)).to_be_visible()
        expect(glucose.get_by_text(FOLLOWUP_QUOTE, exact=True)).to_be_visible()
        assert latest.locator("h4").all_text_contents() == ["家庭自测血压", "糖化血红蛋白（HbA1c）"]
        expect(editor).to_be_focused()
        expect(editor).to_have_value(next_draft)
        citation = pressure.get_by_text("v3:DocumentReference/chart-bp.description@5", exact=True)
        expect(citation).to_be_hidden()
        citation.locator("xpath=..").get_by_text("出处详情", exact=True).click()
        expect(citation).to_be_visible()
        expect(glucose.get_by_role("link", name="美国 CDC", exact=False)).to_have_count(1)
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        capture(page, "two-indicators-with-separate-checkable-sources", full_page=False)

        page.get_by_label("查询范围").select_option("remember")
        editor.fill("这个指标代表什么？")
        page.get_by_role("button", name="发送查询", exact=True).click()
        expect(latest.get_by_text("你想先核对哪一项？", exact=True)).to_be_visible()
        expect(latest.get_by_role("button", name="糖化血红蛋白（HbA1c）", exact=True)).to_be_visible()
        roster = page.get_by_role("complementary", name="本次交班病例")
        roster.get_by_role("button", name="合成乙", exact=False).click()
        expect(page.get_by_label("查询范围")).to_have_value(other_case)
        expect(latest.get_by_role("button", name="家庭自测血压", exact=True)).to_have_count(0)
        expect(page.get_by_text(HOSPITAL_QUOTE, exact=True)).to_have_count(0)
        roster.get_by_role("button", name="合成甲", exact=False).click()
        expect(page.get_by_label("查询范围")).to_have_value(case)
        with page.expect_response(lambda response: response.url.endswith("/review")
                                  and response.request.method == "POST") as spoken:
            latest.get_by_role("button", name="家庭自测血压", exact=True).click()
        assert spoken.value.ok and spoken.value.json()["case"] == case
        assert [ref["source_type"] for ref in spoken.value.json()["citations"]] == ["knowledge"]
        expect(pressure.get_by_role("link")).to_be_visible()
        expect(glucose).to_have_count(0)
        expect(page.get_by_text(HOSPITAL_QUOTE, exact=True)).to_have_count(0)


def test_learning_from_verified_evidence_in_the_workbench(tmp_path, browser):
    from test_learning import ALIAS, TARGET, seed

    database = tmp_path / "learning.sqlite"
    _, run, _, _ = seed(database)
    with live_url(database, "--agent") as address:
        context = browser.new_context(viewport={"width": 1000, "height": 800})
        try:
            page = context.new_page()
            page.goto(address + "/?run=" + run)
            page.get_by_label("访问码").fill(database.with_suffix(".access.local").read_text().strip())
            page.get_by_role("button", name="打开工作区").click()

            def open_questions():
                page.get_by_role("button", name="打开交班问答").click()

            def query(text):
                page.get_by_label("要核对什么").fill(text)
                page.get_by_role("button", name="发送查询").click()
                return page.locator("#review-answer article").first

            open_questions()
            latest = query(TARGET)
            expect(latest.locator(".review-citations li").first).to_contain_text("原稿")
            latest.locator(".feedback-panel summary").click()
            latest.get_by_role("radio", name="复核稿", exact=False).check()
            latest.get_by_role("button", name="确认这条引用").click()
            expect(page.get_by_text("已确认引用更正", exact=False)).to_be_visible()
            page.reload()
            open_questions()
            latest = query(TARGET)
            expect(latest.locator(".review-citations li").first).to_contain_text("复核稿")
            latest.locator(".feedback-panel summary").click()
            latest.get_by_role("button", name="撤销这项更正").click()
            expect(page.get_by_text("已撤销引用更正", exact=False)).to_be_visible()
            expect(query(TARGET).locator(".review-citations li").first).to_contain_text("原稿")

            for _ in range(2):
                expect(query(ALIAS)).to_contain_text("没有找到可对应的条目")
            page.get_by_role("button", name="打开改进记录").click()
            expect(page.get_by_text("待审核", exact=False)).to_be_visible()
            page.get_by_role("button", name="核对后发布检索词").click()
            expect(page.get_by_role("button", name="回滚检索词")).to_be_visible()
            expect(query(ALIAS).get_by_role("link", name="美国 CDC", exact=False)).to_be_visible()
            page.get_by_role("button", name="回滚检索词").click()
            expect(page.get_by_role("button", name="核对后发布检索词")).to_be_visible()
            expect(page.locator("#review-answer").get_by_role("link", name="美国 CDC", exact=False)).to_have_count(0)
            expect(query(ALIAS)).to_contain_text("没有找到可对应的条目")
        finally:
            context.close()


def test_discharge_from_hospital_to_patient_mobile_and_back(tmp_path, browser):
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace

    database = tmp_path / "own-plan.sqlite"
    store = PilotStore(database)
    account_id, credential = store.coordinator("演练协调员")
    day = (local_day() + timedelta(days=3)).isoformat()
    with stub_api(lambda *_: (200, hospital_bundle(day))) as hos:
        store.set_hospital_scope(account_id, hospital_namespace(hos), "TEST-A", "合成患者")
        with live_url(database, "--pilot", "--his-base-url", hos) as server:
            staff = browser.new_context(viewport={"width": 1420, "height": 900})
            mobile = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
            try:
                coordinator = staff.new_page()
                coordinator.goto(server + "/")
                coordinator.get_by_label("访问码").fill(credential)
                coordinator.get_by_role("button", name="进入工作区").click()
                coordinator.get_by_label("随访名册").select_option(label="合成患者")
                coordinator.get_by_role("button", name="读取院内预约").click()
                expect(coordinator.get_by_role("heading", name="核对即将发给患者的安排")).to_be_visible()
                coordinator.get_by_label("给患者的准备说明", exact=True).fill("请带上出院小结。")
                coordinator.get_by_label("随访电话与接听时段").fill("010-55550123，工作日 9–17 点")
                coordinator.get_by_role("button", name="确认并生成患者邀请").click()
                invite = coordinator.get_by_label("患者邀请链接")
                expect(invite).to_be_visible()
                invitation_url = invite.input_value()

                phone = mobile.new_page()
                requests = []
                phone.on("request", lambda request: requests.append(request.url))
                phone.goto(invitation_url)
                expect(phone.get_by_role("heading", name="合成患者", exact=True)).to_be_visible()
                assert not phone.evaluate("location.hash")
                assert all("invite=" not in url for url in requests)
                assert phone.get_by_label("访问码").count() == 0
                for item, value in (("day", day), ("time", "09:40"), ("place", "西区门诊三楼")):
                    cell = phone.locator(f"[data-appointment={item}]")
                    expect(cell).to_be_in_viewport()
                    if item == "day":
                        expect(cell.locator("time")).to_have_attribute("datetime", value)
                    else:
                        expect(cell).to_have_text(value)
                expect(phone.get_by_role("link", name="拨打随访电话")).to_have_attribute("href", "tel:01055550123")
                assert phone.evaluate("document.documentElement.scrollWidth === innerWidth")
                capture(phone, "discharge-first-view-390", full_page=False)

                phone.get_by_role("button", name="复诊在哪儿").click()
                expect(phone.locator("#personal-answer")).to_contain_text("西区门诊三楼")
                phone.get_by_role("button", name="请协调员确认").click()
                phone.get_by_label("想请协调员确认什么？").fill("入口在哪一侧？")
                phone.get_by_role("button", name="确认发送").click()
                expect(phone.get_by_text("已发送给演练协调员。回复会回到这里。")).to_be_visible()
                phone.reload()
                expect(phone.get_by_text("入口在哪一侧？")).to_be_visible()

                coordinator.get_by_role("button", name="返回计划列表").click()
                expect(coordinator.get_by_text("1 位患者在等回复")).to_be_visible()
                coordinator.get_by_role("button", name="合成患者", exact=False).click()
                coordinator.get_by_label("发给患者的回复").fill("请从西区门诊北门进入。")
                coordinator.get_by_role("button", name="发送给患者").click()
                expect(coordinator.get_by_text("由患者确认准备结果。", exact=False)).to_be_visible()
                phone.reload()
                expect(phone.get_by_text("请从西区门诊北门进入。")).to_be_visible()
                phone.get_by_role("button", name="我已办妥").click()
                expect(phone.get_by_text("已保存你确认的准备结果。")).to_be_visible()
            finally:
                staff.close()
                mobile.close()


def test_discharge_preview_is_cleared_when_staff_account_changes(tmp_path, browser):
    from test_handoff_review import stub_api
    from test_patient_discharge import hospital_bundle

    from continucare_v2.discharge import hospital_namespace

    database = tmp_path / "staff-preview.sqlite"
    store = PilotStore(database)
    allowed, first = store.coordinator("名册内协调员")
    _, second = store.coordinator("未分配协调员")
    day = (local_day() + timedelta(days=3)).isoformat()
    with stub_api(lambda *_: (200, hospital_bundle(day))) as hos:
        store.set_hospital_scope(allowed, hospital_namespace(hos), "TEST-A", "专属患者")
        with live_url(database, "--pilot", "--his-base-url", hos) as server:
            context = browser.new_context()
            try:
                page = context.new_page()
                page.goto(server + "/preparation")
                page.get_by_label("访问码").fill(first)
                page.get_by_role("button", name="进入工作区").click()
                page.get_by_label("随访名册").select_option(label="专属患者")
                page.get_by_role("button", name="读取院内预约").click()
                expect(page.get_by_text("西区门诊三楼")).to_be_visible()
                page.get_by_role("button", name="退出", exact=True).click()
                page.get_by_label("访问码").fill(second)
                page.get_by_role("button", name="进入工作区").click()
                expect(page.get_by_text("当前名册为空", exact=False)).to_be_visible()
                expect(page.get_by_text("西区门诊三楼")).to_have_count(0)
                expect(page.get_by_text("专属患者")).to_have_count(0)
            finally:
                context.close()
