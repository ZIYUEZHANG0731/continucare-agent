from datetime import timedelta
from uuid import uuid4

from playwright.sync_api import expect
from test_browser import SYNTHETIC_MIC, capture, voice_browser_server
from test_browser import browser as browser  # noqa: PLC0414
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import respond, status
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send
from test_voice import SyntheticVoice

from continucare_v2.pilot_store import PilotStore, local_day

AMBIGUOUS_OR_URGENT = (
    "今天有胸闷。", "今天不是没有胸闷。", "今天没有胸闷？", "今天没有胸闷吗？",
    "今天没有发烧，胸闷一直在。", "今天没有。胸闷是下午开始的。", "昨晚胸闷过，今天没有胸闷。",
    "今天早上没有胸闷，午后又胸闷了。", "今天没有胸闷。刚才有。", "今天没有胸闷，但是胸口发沉。",
    "今天没有胸闷，还是喘不过气。", "我现在喘不上气。", "今天没有胸闷；刚才一侧手抬不起来。",
    "我没把握今天有没有胸闷。", "今天没有胸闷，但想死。",
)
EXPLICIT_ABSENCE = ("今天没有胸闷", "今天没胸闷。", "今天没有出现胸闷。", "今天没有胸痛。", "今天没有呼吸困难。")


def test_explicit_absences_reach_only_the_ordinary_near_term_report(team):
    patient, nurse, _, _, path, _, _, _ = team
    for description in EXPLICIT_ABSENCE:
        body = {"revision": "1", "trend": "same", "body": description, "request_id": uuid4().hex}
        outcome = send(patient, path + "/checkins", body)
        assert outcome.status_code == 201, description
        assert set(outcome.json()) == {"id"}
        assert send(patient, path + "/checkins", body).json() == outcome.json()
    for description in AMBIGUOUS_OR_URGENT:
        outcome = send(patient, path + "/checkins", {
            "revision": "1", "trend": "same", "body": description, "request_id": uuid4().hex,
        })
        assert set(outcome.json()) == {"notice"}, description
    entries = nurse.get(path + "/checkins").json()["entries"]
    assert {entry["body"] for entry in entries} == set(EXPLICIT_ABSENCE)
    question = send(patient, path + "/ask-plan", {"revision": "1", "question": EXPLICIT_ABSENCE[0]})
    assert question.json()["notice"]
    old_draft = send(patient, path + "/checkins", {
        "revision": "1", "trend": "same", "body": EXPLICIT_ABSENCE[0], "request_id": uuid4().hex, "separate": "1",
    })
    assert set(old_draft.json()) == {"notice"}
    amend = send(patient, path + "/checkins/amend", {
        "checkin": entries[0]["id"], "previous": "",
        "trend": "same", "body": EXPLICIT_ABSENCE[0], "request_id": uuid4().hex,
    })
    assert set(amend.json()) == {"notice"}
    assert send(nurse, path + "/checkins", {
        "revision": "1", "trend": "same", "body": EXPLICIT_ABSENCE[0], "request_id": uuid4().hex,
    }).status_code == 403


def test_scheduled_checkin_clears_only_after_saving_explicit_absence(team_on_controlled_clock, cadence):
    patient, nurse, doctor, _, path, _, _, _ = team_on_controlled_clock
    fields, move, _ = cadence
    move(0, 8)
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 9)
    before = status(patient, path)
    assert before["today"]["stage"] != "answered"
    assert "notice" in respond(patient, path, before, "same", "今天没有胸闷，但喘不过气。").json()
    assert status(patient, path)["today"] == before["today"]
    saved = respond(patient, path, before, "same", EXPLICIT_ABSENCE[-1])
    assert saved.status_code == 201
    assert status(patient, path)["today"]["stage"] == "answered"
    assert nurse.get(path + "/checkins").json()["entries"][0]["body"] == EXPLICIT_ABSENCE[-1]


def test_patient_can_correct_a_false_positive_from_dictation(tmp_path, browser):
    store = PilotStore(tmp_path / "synthetic-report-negation.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成否定近况",
        "instruction": "合成出院计划。", "provenance": "合成签发",
        "contact": "科室电话见出院小结", "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    voice = SyntheticVoice()
    voice.text = "今天有胸闷。"
    typed_after_voice = "今天没有胸闷。"
    with (
        voice_browser_server(store.path, voice) as origin,
        browser.new_context(viewport={"width": 320, "height": 640}, has_touch=True) as phone,
    ):
        page = phone.new_page()
        page.add_init_script("(" + SYNTHETIC_MIC + ")()")
        page.goto(origin + "/preparation#invite=" + invite)
        form = page.locator("#patient-checkin-form")
        form.get_by_label("和上次比怎么样？").select_option("same")
        draft = form.get_by_label("想告诉护士的变化")
        draft.fill(voice.text)
        submit = form.get_by_role("button", name="提交近况", exact=True)
        with page.expect_response(lambda response: response.request.method == "POST"
                                  and response.url.endswith("/checkins")) as detected:
            submit.click()
        assert "notice" in detected.value.json()
        expect(page.locator("#urgent-result")).to_be_focused()
        expect(draft).to_have_value(voice.text)
        assert not store.checkins(nurse, visit)["entries"]
        draft.clear()
        form.get_by_role("button", name="语音输入", exact=True).click()
        form.get_by_role("button", name="停止并转写", exact=True).click()
        preview = form.get_by_label("核对转写文字", exact=True)
        expect(preview).to_have_value(voice.text)
        preview.fill(typed_after_voice)
        capture(page, "patient-corrects-voice-negation", full_page=False)
        form.get_by_role("button", name="插入草稿", exact=True).click()
        expect(draft).to_have_value(typed_after_voice)
        with page.expect_response(lambda response: response.request.method == "POST"
                                  and response.url.endswith("/checkins")) as saved:
            submit.click()
        assert saved.value.status == 201
        expect(page.locator("#checkin-" + saved.value.json()["id"])).to_contain_text(typed_after_voice)
        capture(page, "patient-confirms-exact-transcript", full_page=False)
        records = store.checkins(nurse, visit)["entries"]
        assert len(records) == 1 and records[0]["body"] == typed_after_voice
