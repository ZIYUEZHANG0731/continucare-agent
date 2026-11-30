from datetime import timedelta
from uuid import uuid4

from playwright.sync_api import expect
from test_browser import SYNTHETIC_MIC, voice_browser_server
from test_browser import browser as browser  # noqa: PLC0414
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_voice import SyntheticVoice

from continucare_v2.pilot_store import PilotStore, local_day


def test_patient_can_replay_and_correct_dictation_before_confirming(tmp_path, browser):
    store = PilotStore(tmp_path / "synthetic-voice-review.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成语音核对", "instruction": "合成出院计划。",
        "provenance": "合成签发", "appointment": (local_day() + timedelta(days=3)).isoformat(),
        "contact": "010-55550123",
    }, uuid4().hex, nurse=nurse_id)["id"]
    invitation = store.release_invitation(nurse, visit, 1, uuid4().hex)
    voice = SyntheticVoice()
    voice.text = "今天吃了早餐，十八点十分，五毫升。"
    corrected = "今天没有吃早餐，十八点三十分，五毫克。"
    with (
        voice_browser_server(store.path, voice) as address,
        browser.new_context(viewport={"width": 320, "height": 640}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.add_init_script("(" + SYNTHETIC_MIC.replace("3200", "48000") + ")()")
        page.add_init_script("""(() => {
          const create = URL.createObjectURL.bind(URL);
          const revoke = URL.revokeObjectURL.bind(URL);
          const play = HTMLMediaElement.prototype.play;
          window.clipReview = { chunks: [], revoked: [] };
          URL.createObjectURL = data => {
            const url = create(data);
            window.clipReview.chunks.push({ url, type: data.type });
            return url;
          };
          URL.revokeObjectURL = url => {
            window.clipReview.revoked.push(url);
            revoke(url);
          };
          HTMLMediaElement.prototype.play = function() {
            window.clipReview.audio = this;
            this.addEventListener("playing", () => {
              document.documentElement.dataset.clipPlayed = "true";
            }, { once: true });
            return play.call(this);
          };
        })()""")
        received = []
        page.on("request", lambda request: received.append(request.url)
                if request.method == "POST" and "/voice/" in request.url else None)
        page.goto(address + "/preparation#invite=" + invitation)
        report = page.locator("#patient-checkin-form")
        body = report.get_by_label("想告诉护士的变化")
        body.fill("患者先写。")
        report.get_by_label("和上次比怎么样？").select_option("same")
        preview = report.get_by_label("核对转写文字", exact=True)

        def record():
            report.get_by_role("button", name="语音输入", exact=True).click()
            with page.expect_response("**/voice/1/checkin") as submitted:
                report.get_by_role("button", name="停止并转写", exact=True).click()
            assert submitted.value.ok
            expect(preview).to_have_value(voice.text)

        record()
        assert page.evaluate("window.clipReview.chunks.length") == 0
        replay = report.get_by_role("button", name="重听本次录音", exact=True)
        expect(replay).to_be_focused(timeout=2500)
        replay.press("Enter")
        expect(page.locator("html")).to_have_attribute("data-clip-played", "true")
        assert page.evaluate("window.clipReview.chunks.at(-1).type") == "audio/wav"
        assert page.evaluate("window.clipReview.audio.currentSrc.startsWith('blob:')")
        report.get_by_role("button", name="停止回听", exact=True).click()
        assert page.evaluate("window.clipReview.audio.paused")
        assert page.evaluate("window.clipReview.chunks.at(-1).url === window.clipReview.revoked.at(-1)")

        report.get_by_role("button", name="重听本次录音", exact=True).click()
        expect(report.get_by_role("button", name="停止回听", exact=True)).to_be_visible()
        report.get_by_role("button", name="取消语音", exact=True).click()
        expect(preview).to_have_count(1)
        expect(preview).to_be_hidden()
        expect(body).to_have_value("患者先写。")
        assert page.evaluate("window.clipReview.audio.paused")
        assert page.evaluate("window.clipReview.chunks.at(-1).url === window.clipReview.revoked.at(-1)")

        record()
        preview.fill(corrected)
        report.get_by_role("button", name="重听本次录音", exact=True).click()
        report.get_by_role("button", name="插入草稿", exact=True).click()
        expect(body).to_have_value("患者先写。" + corrected)
        assert page.evaluate("window.clipReview.audio.paused")
        assert page.evaluate("window.clipReview.chunks.at(-1).url === window.clipReview.revoked.at(-1)")
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        assert voice.count == len(received) == 2
        with store.tx() as db:
            assert db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (visit,)).fetchone()[0] == 0
        with page.expect_response(
            lambda response: response.request.method == "POST" and response.url.endswith("/checkins")
        ) as submitted:
            report.get_by_role("button", name="提交近况", exact=True).click()
        assert submitted.value.status == 201
        with store.tx() as db:
            records = db.execute("SELECT body FROM followup_checkins WHERE visit_id=?", (visit,)).fetchall()
            assert [record["body"] for record in records] == ["患者先写。" + corrected]


def test_closing_nurse_handoff_stops_replay_and_keeps_typed_note(browser, cadence):
    fields, move, scheduler = cadence
    store = scheduler.store
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    day = move(0, 8).date()
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成交班语音",
        "instruction": "合成复诊说明。", "provenance": "合成签署",
        "contact": "科室电话见出院小结", "appointment": (day + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    scheduler.sign(doctor, visit, fields)
    store.release_invitation(nurse, visit, 1, uuid4().hex)
    move(0, 17)
    with (
        voice_browser_server(store.path, SyntheticVoice()) as address,
        browser.new_context(viewport={"width": 320, "height": 640}, has_touch=True) as handset,
    ):
        page = handset.new_page()
        page.add_init_script("(" + SYNTHETIC_MIC.replace("3200", "256000") + ")()")
        page.add_init_script("""(() => {
          const play = HTMLMediaElement.prototype.play;
          const revoke = URL.revokeObjectURL.bind(URL);
          URL.revokeObjectURL = url => {
            document.documentElement.dataset.endedNoteAudio = "true";
            revoke(url);
          };
          HTMLMediaElement.prototype.play = function() {
            window.handoffAudio = this;
            this.addEventListener("playing", () => {
              document.documentElement.dataset.notePlaying = "true";
            }, { once: true });
            return play.call(this);
          };
        })()""")
        page.goto(address + "/preparation?visit=" + visit)
        page.get_by_label("访问码", exact=True).fill(nurse_key)
        page.get_by_role("button", name="进入工作区", exact=True).click()
        card = page.get_by_role("region", name="请电话核对近况", exact=True)
        disclosure = card.get_by_text("添加交班记录", exact=True)
        disclosure.click()
        note = card.get_by_label("交班记录", exact=True)
        note.fill("原手写内容。")
        card.get_by_role("button", name="语音输入", exact=True).click()
        card.get_by_role("button", name="停止并转写", exact=True).click()
        card.get_by_role("button", name="重听本次录音", exact=True).click()
        expect(page.locator("html")).to_have_attribute("data-note-playing", "true")
        disclosure.click()
        expect(page.locator("html")).to_have_attribute("data-ended-note-audio", "true", timeout=2200)
        assert page.evaluate("window.handoffAudio.paused")
        disclosure.click()
        expect(card.get_by_label("核对转写文字", exact=True)).to_be_hidden()
        expect(card.get_by_role("button", name="语音输入", exact=True)).to_be_visible()
        expect(note).to_have_value("原手写内容。")
        assert scheduler.status(nurse, visit)["tasks"][0]["attempt_count"] == 0
