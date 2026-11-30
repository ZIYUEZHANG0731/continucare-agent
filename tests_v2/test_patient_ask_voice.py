from datetime import timedelta
from uuid import uuid4

import pytest
from playwright.sync_api import expect
from starlette.testclient import TestClient
from test_browser import SYNTHETIC_MIC, capture, voice_browser_server
from test_browser import browser as browser  # noqa: PLC0414
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import ORIGIN
from test_voice import SyntheticVoice, synthetic_wave

from continucare_v2 import pilot
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day


def test_patient_can_ask_about_symptoms_by_reviewed_voice_at_phone_width(tmp_path, browser):
    store = PilotStore(tmp_path / "synthetic-patient-ask-voice.sqlite")
    _, doctor_key = store.issue_staff("合成医生", "doctor")
    nurse_id, nurse_key = store.issue_staff("合成护士", "nurse")
    doctor, nurse = map(store.login, (doctor_key, nurse_key))
    visit = store.publish(doctor, {
        "kind": "check-appointment", "label": "合成口述症状",
        "instruction": "合成出院安排。", "provenance": "合成签发",
        "contact": "科室电话见出院小结", "appointment": (local_day() + timedelta(days=3)).isoformat(),
    }, uuid4().hex, nurse=nurse_id)["id"]
    invite = store.release_invitation(nurse, visit, 1, uuid4().hex)
    voice = SyntheticVoice()
    voice.text = "伤口今天开始红，昨晚没有红。"
    spoken = "伤口昨晚开始发红，今天更红。"
    with (
        voice_browser_server(store.path, voice) as address,
        browser.new_context(viewport={"width": 320, "height": 680}, has_touch=True) as handset,
    ):
        page = handset.new_page()
        queries = []
        page.on("request", lambda request: queries.append(request.post_data_json)
                if request.method == "POST" and request.url.endswith("/ask-plan") else None)
        page.add_init_script("(" + SYNTHETIC_MIC + ")()")
        page.goto(address + "/preparation#invite=" + invite)
        assistant = page.get_by_role("heading", name="问随访助手", exact=True).locator("..")
        question = assistant.get_by_label("我想问", exact=True)
        question.fill("我想问，")
        assistant.get_by_role("button", name="说出问题", exact=True).click(timeout=2500)
        with page.expect_response("**/voice/1/patient-guide") as response:
            assistant.get_by_role("button", name="停止并转写", exact=True).click()
        assert response.value.ok and len(queries) == 0
        review = assistant.get_by_label("核对转写文字", exact=True)
        expect(review).to_have_value(voice.text)
        expect(assistant.get_by_role("status").filter(has_text="时间、数字、单位")).to_be_visible()
        review.fill(spoken)
        assistant.get_by_role("button", name="我有点不舒服", exact=True).click()
        expect(assistant.get_by_text("请先插入转写文字或取消语音，再提交。", exact=True)).to_be_visible()
        assert not queries
        expect(question).to_have_value("我想问，")
        capture(page, "patient-reviews-spoken-symptom-question", full_page=False)
        assistant.get_by_role("button", name="加到问题", exact=True).click()
        expect(question).to_have_value("我想问，" + spoken)
        expect(assistant.get_by_text("已加到问题。点「提问」才会发送。", exact=True)).to_be_visible()
        expect(question).to_be_focused()
        assert not queries and not store.checkins(nurse, visit)["entries"]
        with page.expect_response("**/ask-plan") as answer:
            assistant.get_by_role("button", name="提问", exact=True).click()
        assert answer.value.ok
        assert [query["question"] for query in queries] == ["我想问，" + spoken]
        expect(assistant.get_by_role("button", name="整理给护士", exact=True)).to_be_visible()
        assert not store.checkins(nurse, visit)["entries"] and voice.count == 1
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        question.fill("家里量血压时手臂怎么放？")
        assistant.get_by_role("button", name="提问", exact=True).click()
        assistant.get_by_role("button", name="追问这条资料 · 家庭自测血压怎样记录", exact=True).click()
        question.fill("已经手写的后续问题。")
        assistant.get_by_role("button", name="说出问题", exact=True).click()
        assistant.get_by_role("button", name="停止并转写", exact=True).click()
        expect(review).to_have_value(voice.text)
        assistant.get_by_role("button", name="换个问题", exact=True).click()
        expect(review).to_be_hidden()
        expect(question).to_have_value("已经手写的后续问题。")
        assert len(queries) == 2 and voice.count == 2


def test_patient_question_voice_route_enforces_actor_scope_and_plan_revision(team, tmp_path):
    patient, nurse, doctor, _, path, _, _, _ = team
    # Use the same isolated case but enable a counter so denied requests cannot reach the recognizer.
    database = tmp_path / "team.sqlite"
    voice = SyntheticVoice()
    app = create_pilot_app(database, origin=ORIGIN, voice=voice)

    def transcribe(source, suffix="1/patient-guide", **headers):
        actor = source.get("/api/visits").json()["actor"]["id"]
        with TestClient(app, base_url=ORIGIN, cookies=dict(source.cookies)) as browser:
            return browser.post(path + "/voice/" + suffix, content=synthetic_wave(), headers={
                "Origin": ORIGIN, "Content-Type": "audio/wav", "X-Continu-Actor": actor, **headers,
            })

    assert transcribe(patient, "2/patient-guide").status_code == 409
    assert transcribe(patient, **{"X-Continu-Actor": uuid4().hex}).status_code == 401
    assert transcribe(nurse).status_code == 403
    assert transcribe(doctor).status_code == 403
    assert voice.count == 0
    assert transcribe(patient).json() == {"text": voice.text}


@pytest.mark.parametrize("stop_at", ["before-worker", "after-worker"])
def test_patient_question_voice_fails_closed_when_plan_ends_during_request(team, tmp_path, monkeypatch, stop_at):
    patient, _, doctor, _, path, visit, _, _ = team
    store = PilotStore(tmp_path / "team.sqlite")
    voice = SyntheticVoice()
    app = create_pilot_app(store.path, origin=ORIGIN, voice=voice)
    token = doctor.cookies["continucare_pilot"]
    read, transcribe = pilot.read_audio, voice.transcribe

    def ending_plan(operation, audio):
        result = operation(audio)
        store.withdraw(token, visit, 1)
        return result

    if stop_at == "before-worker":
        monkeypatch.setattr(pilot, "read_audio", lambda audio: ending_plan(read, audio))
    else:
        monkeypatch.setattr(voice, "transcribe", lambda audio: ending_plan(transcribe, audio))
    actor = patient.get("/api/visits").json()["actor"]["id"]
    with TestClient(app, base_url=ORIGIN, cookies=dict(patient.cookies)) as client:
        response = client.post(path + "/voice/1/patient-guide", content=synthetic_wave(), headers={
            "Origin": ORIGIN, "Content-Type": "audio/wav", "X-Continu-Actor": actor,
        })
    assert response.status_code == 409 and "text" not in response.json()
    assert voice.count == int(stop_at == "after-worker")
