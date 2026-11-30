import io
import wave
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_followup_cadence import amend, report, respond, status
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared synthetic clock
from test_followup_team import nurse_checkin_action, reassign, staff_assignment
from test_followup_team import team as team  # noqa: PLC0414 — shared synthetic hospital
from test_patient_discharge import ORIGIN, send

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError
from continucare_v2.voice import MAX_AUDIO, read_audio


def synthetic_wave(seconds=1, rate=16000, channels=1):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as recording:
        recording.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        recording.writeframes(b"\x00\x01" * channels * rate * seconds)
    return stream.getvalue()


class SyntheticVoice:
    ready = True
    text = "昨晚八点开始，今天没有发热。"

    def __init__(self):
        self.count = 0
        self.held = False
        self.started = Event()
        self.release = Event()

    def transcribe(self, body):
        assert read_audio(body)[0] == 16000
        self.count += 1
        if self.held:
            self.started.set()
            assert self.release.wait(6)
        return self.text


def test_voice_wav_bounds_check_actual_format_and_sample_duration():
    wav = synthetic_wave()
    assert read_audio(wav) == (16000, b"\x00\x01" * 16000)
    for bad in (wav[:-4], synthetic_wave(channels=2), b"FAKE"):
        with pytest.raises(WorkflowError) as error:
            read_audio(bad)
        assert error.value.status == 422
    for long in (synthetic_wave(31), b"x" * (MAX_AUDIO + 1)):
        with pytest.raises(WorkflowError) as error:
            read_audio(long)
        assert error.value.status == 413


def test_voice_authorizes_before_audio_and_drops_result_after_handoff(team, cadence):
    patient, nurse, doctor, _, path, visit, _, _ = team
    fields, move, scheduler = cadence
    move(0, 10)
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    voice = SyntheticVoice()
    app = create_pilot_app(scheduler.store.path, origin=ORIGIN, voice=voice)
    audio = synthetic_wave()

    def portal(session):
        return TestClient(app, base_url=ORIGIN, cookies=dict(session.cookies))

    def post(client, kind, *, content=audio, **extra):
        account = client.get("/api/visits").json()["actor"]["id"]
        return client.post(path + "/voice/1/" + kind, content=content, headers={
            "Origin": ORIGIN, "X-Continu-Actor": account, "Content-Type": "audio/wav", **extra,
        })

    with portal(patient) as phone, portal(nurse) as workstation, portal(doctor) as clinical:
        assert "microphone=(self)" in phone.get("/preparation").headers["permissions-policy"]
        assert "microphone=()" in phone.get("/comparison").headers["permissions-policy"]
        assert phone.get("/api/visits").json()["voice_ready"]
        identifier = {"X-Voice-Day": local_day().isoformat(), "X-Voice-Schedule": "1"}
        assert post(phone, "checkin", **{**identifier, "Origin": "http://not-the-pilot.invalid"}).status_code == 403
        assert post(phone, "checkin", **{**identifier, "X-Continu-Actor": uuid4().hex}).status_code == 401
        assert post(phone, "checkin", content=b"bad", **identifier).status_code == 422
        assert post(phone, "checkin", **{**identifier, "Content-Type": "text/plain"}).status_code == 415
        assert post(phone, "checkin", **{**identifier, "X-Voice-Day": "2000-01-01"}).status_code == 409
        assert post(phone, "checkin", **{**identifier, "X-Voice-Schedule": "2"}).status_code == 409
        assert post(workstation, "checkin", **identifier).status_code == 403
        assert voice.count == 0
        assert post(phone, "checkin", **identifier).json() == {"text": voice.text}

        assert send(phone, path + "/action", {
            "action": "ask", "revision": "1", "version": "0",
            "request_id": uuid4().hex, "detail": "这是合成问单。",
        }).is_success
        assert post(clinical, "question", **{"X-Voice-Version": "1"}).status_code == 409
        nurse_scope = staff_assignment(nurse, path)
        voice_headers = {"X-Voice-Version": "1", "X-Voice-Question-Assignment": nurse_scope["assignment"]}
        voice.held = True
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(post, workstation, "question", **voice_headers)
            try:
                assert voice.started.wait(5)
                assert post(phone, "checkin", **identifier).status_code == 429
                assert send(nurse, path + "/escalate", {"revision": "1", "version": "1", **nurse_scope}).is_success
            finally:
                voice.release.set()
            obsolete = waiting.result(timeout=5)
        assert obsolete.status_code == 409 and "text" not in obsolete.json()
        doctor_scope = staff_assignment(doctor, path)["assignment"]
        result = post(clinical, "question", **{"X-Voice-Version": "1", "X-Voice-Question-Assignment": doctor_scope})
        assert result.json() == {"text": voice.text, "basis": doctor_scope}
        voice.started.clear()
        voice.release.clear()
        with ThreadPoolExecutor() as pool:
            pending_checkin = pool.submit(post, phone, "checkin", **identifier)
            try:
                assert voice.started.wait(5)
                current = status(patient, path)
                assert respond(patient, path, current, "same", "合成的另一端签到。").is_success
            finally:
                voice.release.set()
            assert pending_checkin.result(timeout=5).status_code == 409

    assert voice.count == 4
    with scheduler.store.tx() as db:
        assert [row[0] for row in db.execute("SELECT action FROM actions WHERE visit_id=?", (visit,))] == ["ask"]
        assert [row[0] for row in db.execute("SELECT body FROM followup_checkins WHERE visit_id=?", (visit,))] == [
            "合成的另一端签到。",
        ]


def test_question_voice_cannot_return_or_be_inserted_after_the_nurse_assignment_returns(team, cadence):
    patient, nurse, _, terminal, path, visit, provision, _ = team
    _, _, scheduler = cadence
    assert send(patient, path + "/action", {
        "revision": "1", "version": "0", "action": "ask", "detail": "合成留言。",
        "request_id": uuid4().hex,
    }).is_success
    original = nurse.get("/api/visits").json()["actor"]["id"]
    successor, other_client = provision("nurse", "合成接班护士")
    voice = SyntheticVoice()
    app = create_pilot_app(scheduler.store.path, origin=ORIGIN, voice=voice)
    url = path + "/voice/1/question"
    assignment = staff_assignment(nurse, path)["assignment"]
    headers = {"Origin": ORIGIN, "X-Continu-Actor": original, "Content-Type": "audio/wav",
               "X-Voice-Version": "1", "X-Voice-Question-Assignment": assignment}
    audio = synthetic_wave()
    with other_client, TestClient(app, base_url=ORIGIN, cookies=dict(nurse.cookies)) as client:
        assert client.post(url, content=audio, headers=headers).json()["basis"] == assignment
        voice.held = True
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(client.post, url, content=audio, headers=headers)
            try:
                assert voice.started.wait(5)
                assert reassign(terminal, visit, "nurse", successor).is_success
                assert reassign(terminal, visit, "nurse", original).is_success
            finally:
                voice.release.set()
            response = pending.result(timeout=5)
        assert response.status_code == 409 and "text" not in response.json()
        assert client.get(url, headers={**headers, "X-Voice-Question-Basis": assignment}).status_code == 409
        fresh = staff_assignment(nurse, path)["assignment"]
        fresh_headers = {**headers, "X-Voice-Question-Assignment": fresh}
        assert client.get(url, headers={**fresh_headers, "X-Voice-Question-Basis": assignment}).status_code == 409
        latest = client.post(url, content=audio, headers=fresh_headers)
        assert latest.json() == {"text": voice.text, "basis": fresh}
        assert client.get(url, headers={**fresh_headers, "X-Voice-Question-Basis": fresh}).status_code == 204
    assert patient.get(path).json()["task"]["status"] == "waiting"


def test_callback_voice_rechecks_the_original_nurse_assignment_and_never_records_an_attempt(team, cadence):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 17)
    task = status(nurse, path)["tasks"][0]
    account = nurse.get("/api/visits").json()["actor"]["id"]
    voice = SyntheticVoice()
    voice.text = "患者晚上六点半以后方便接听。"
    app = create_pilot_app(scheduler.store.path, origin=ORIGIN, voice=voice)
    endpoint = path + "/voice/1/callback-note"
    headers = {"Origin": ORIGIN, "Content-Type": "audio/wav", "X-Continu-Actor": account,
               "X-Voice-Task": task["id"], "X-Voice-Basis": task["basis"],
               "X-Voice-Callback-Assignment": nurse.get(path).json()["reply_draft_scope"]}

    with (
        TestClient(app, base_url=ORIGIN, cookies=dict(nurse.cookies)) as client,
        TestClient(app, base_url=ORIGIN, cookies=dict(patient.cookies)) as untrusted,
    ):
        wrong_actor = untrusted.get("/api/visits").json()["actor"]["id"]
        assert untrusted.post(endpoint, content=b"not read", headers={**headers, "X-Continu-Actor": wrong_actor}).status_code == 403
        assert client.post(endpoint, content=b"not read", headers={**headers, "X-Voice-Basis": "f" * 64}).status_code == 409
        assert voice.count == 0
        preview = client.post(endpoint, content=synthetic_wave(), headers=headers).json()
        assert preview["text"] == voice.text
        check = {**headers, "X-Voice-Callback-Basis": preview["basis"]}
        assert client.get(endpoint, headers=check).status_code == 204

        closing, backup = provision("nurse", "合成接班护士")
        with backup, ThreadPoolExecutor() as pool:
            voice.held = True
            waiting = pool.submit(client.post, endpoint, content=synthetic_wave(), headers=headers)
            try:
                assert voice.started.wait(5)
                assert reassign(terminal, visit, "nurse", closing).is_success
                assert reassign(terminal, visit, "nurse", account).is_success
            finally:
                voice.release.set()
            past = waiting.result(timeout=5)
        assert past.status_code == 409 and "text" not in past.json()
        assert client.get(endpoint, headers=check).status_code == 409
        model_runs = voice.count
        before_upload = client.post(endpoint, content=synthetic_wave(), headers=headers)
        assert before_upload.status_code == 409 and voice.count == model_runs
        fresh_assignment = nurse.get(path).json()["reply_draft_scope"]
        fresh_task = status(nurse, path)["tasks"][0]
        assert fresh_task["id"] == task["id"] and fresh_task["basis"] != task["basis"]
        updated_headers = {**headers, "X-Voice-Callback-Assignment": fresh_assignment}
        assert client.post(endpoint, content=synthetic_wave(), headers=updated_headers).status_code == 409
        fresh_response = client.post(endpoint, content=synthetic_wave(), headers={
            **updated_headers, "X-Voice-Basis": fresh_task["basis"],
        })
        assert fresh_response.is_success
        fresh = fresh_response.json()
        assert fresh["basis"] != preview["basis"] and fresh["text"] == voice.text

    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_cadence_actions WHERE task_id=?", (task["id"],)).fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM followup_cadence_contact_notes").fetchone()[0] == 0


def test_review_voice_requires_the_current_evidence_and_never_closes_the_task(team, cadence):
    patient, _, doctor, _, path, visit, _, _ = team
    fields, move, scheduler = cadence
    assert send(doctor, path + "/cadence", fields).is_success
    assert patient.get(path).is_success
    move(0, 10)
    original = report(patient, path, "worse", "合成第一条近况。").json()["id"]
    move(1, 10)
    assert report(patient, path, "worse", "合成第二条近况。").is_success
    task = next(item for item in status(doctor, path)["tasks"] if item["kind"] == "trend")
    voice = SyntheticVoice()
    app = create_pilot_app(scheduler.store.path, origin=ORIGIN, voice=voice)

    with TestClient(app, base_url=ORIGIN, cookies=dict(doctor.cookies)) as client:
        actor = client.get("/api/visits").json()["actor"]["id"]

        def transcribe(basis):
            return client.post(path + "/voice/1/review", content=synthetic_wave(), headers={
                "Origin": ORIGIN, "Content-Type": "audio/wav", "X-Continu-Actor": actor,
                "X-Voice-Task": task["id"], "X-Voice-Basis": basis,
            })

        voice.held = True
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(transcribe, task["basis"])
            try:
                assert voice.started.wait(5)
                assert amend(patient, path, original, "same", "合成更正发生在口述期间。").is_success
            finally:
                voice.release.set()
            assert waiting.result(timeout=5).status_code == 409
        updated = next(item for item in status(doctor, path)["tasks"] if item["id"] == task["id"])
        assert transcribe(updated["basis"]).json() == {"text": voice.text}
        assert updated["closed_at"] is None
        assert status(patient, path)["replies"] == []
    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM followup_cadence_actions WHERE task_id=?", (task["id"],)).fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM followup_checkins WHERE visit_id=?", (visit,)).fetchone()[0] == 2


def test_report_reply_voice_checks_amendment_pending_state_and_handoff_version(tmp_path, team):
    patient, nurse, doctor, terminal, path, visit, provision, _ = team
    clinician = doctor.get("/api/visits").json()["actor"]["id"]
    other_id, other = provision("doctor", "合成交接医生")
    checkin = report(patient, path, "same", "合成的待转交近况。").json()["id"]
    voice = SyntheticVoice()
    store = PilotStore(tmp_path / "team.sqlite")
    app = create_pilot_app(store.path, origin=ORIGIN, voice=voice)
    audio = synthetic_wave()
    route = path + "/voice/1/report-reply"

    def portal(session):
        return TestClient(app, base_url=ORIGIN, cookies=dict(session.cookies))

    def headers(client, amendment="", *, basis=""):
        actor = client.get("/api/visits").json()["actor"]["id"]
        return {"Origin": ORIGIN, "X-Continu-Actor": actor, "X-Voice-Checkin": checkin,
                "X-Voice-Amendment": amendment, "X-Voice-Doctor-Basis": basis, "Content-Type": "audio/wav"}

    def record(client, amendment=""):
        return client.post(route, content=audio, headers=headers(client, amendment))

    def check(client, amendment, basis):
        return client.get(route, headers=headers(client, amendment, basis=basis))

    def while_recording(client, selected, change):
        voice.held = True
        voice.started.clear()
        voice.release.clear()
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(record, client, selected)
            try:
                assert voice.started.wait(5)
                change()
            finally:
                voice.release.set()
            result = waiting.result(timeout=5)
        voice.held = False
        assert "text" not in result.json()
        return result

    with other, portal(nurse) as workstation, portal(doctor) as clinical, portal(other) as replacement:
        assert record(workstation).status_code == 403
        assert record(clinical).status_code == 409
        assert voice.count == 0
        assert nurse_checkin_action(nurse, path, "refer", {"checkin": checkin}).is_success
        original = record(clinical)
        assert original.json()["text"] == voice.text
        assert check(clinical, "", original.json()["basis"]).status_code == 204

        def correct():
            assert amend(patient, path, checkin, "same", "转写时提交的合成更正。").is_success

        invalidated = while_recording(clinical, "", correct)
        assert invalidated.status_code == 409 and invalidated.json()["code"] == "checkin_changed"
        correction = patient.get(path + "/checkins").json()["entries"][0]["amendment_id"]
        assert check(clinical, "", original.json()["basis"]).status_code == 409
        corrected = record(clinical, correction)
        assert corrected.json()["text"] == voice.text

        def handoff_round_trip():
            assert reassign(terminal, visit, "doctor", other_id).is_success
            assert reassign(terminal, visit, "doctor", clinician).is_success

        assert while_recording(clinical, correction, handoff_round_trip).status_code == 409
        assert check(clinical, correction, corrected.json()["basis"]).status_code == 409

        def handoff():
            assert reassign(terminal, visit, "doctor", other_id).is_success

        assert while_recording(clinical, correction, handoff).status_code == 404
        assert record(replacement, correction).json()["text"] == voice.text
        assert send(other, path + "/cancel", {"revision": "1"}).is_success
        assert record(replacement, correction).json()["text"] == voice.text
        assert send(other, path + "/checkins/amend/action", {
            "checkin": checkin, "amendment": correction, "kind": "reply", "body": "合成医生手动发送的回复。",
        }).is_success
        assert record(replacement, correction).status_code == 409
    with store.tx() as db:
        replies = [row[0] for row in db.execute("SELECT body FROM followup_amendment_actions WHERE kind='reply'")]
        assert replies == ["合成医生手动发送的回复。"]
