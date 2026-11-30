from contextlib import ExitStack
from datetime import datetime, time, timedelta
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_handoff_review import stub_api
from test_patient_discharge import ORIGIN, hospital_bundle, send

from continucare_v2.discharge import read_visit
from continucare_v2.handoff import HospitalReader
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence, stamp
from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError


def test_an_independent_backup_preserves_discoverable_team_cases(tmp_path, monkeypatch):
    current = datetime.combine(local_day(), time(8), SHANGHAI)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz) if tz is not None else current.replace(tzinfo=None)

    monkeypatch.setattr("continucare_v2.pilot_cadence.datetime", Clock)
    monkeypatch.setattr("continucare_v2.pilot_store.datetime", Clock)
    monkeypatch.setattr("continucare_v2.pilot_store.utc_now", lambda: stamp(current))
    source = PilotStore(tmp_path / "first-host" / "pilot.sqlite")
    terminal_id, terminal_key = source.issue_staff("合成终端", "terminal")
    doctor_id, doctor_key = source.issue_staff("合成原医生", "doctor")
    successor_id, successor_key = source.issue_staff("合成接班医生", "doctor")
    nurse_id, nurse_key = source.issue_staff("合成护士", "nurse")
    doctor, nurse = source.login(doctor_key), source.login(nurse_key)
    day = (local_day() + timedelta(days=4)).isoformat()
    fields = {"kind": "check-appointment", "label": "合成恢复病例", "instruction": "合成准备说明。",
              "provenance": "合成纸面签署", "contact": "010-55550123", "appointment": day}
    with stub_api(lambda *_args: (200, hospital_bundle(day))) as origin:
        hospital = HospitalReader(origin)
        authority = read_visit(hospital, "TEST-A")
        for member in (doctor_id, nurse_id):
            source.set_hospital_scope(member, authority["namespace"], "TEST-A", fields["label"])
        active = source.publish(doctor, fields, uuid4().hex, authority, nurse=nurse_id)["id"]
        access = source.release_invitation(nurse, active, 1, uuid4().hex)
        patient = source.login(access, role="patient")
        source.advance(patient, active, 1, 0, uuid4().hex, "ask", "合成备份前问题")
        source.advance(nurse, active, 1, 1, uuid4().hex, "answer", "合成备份前回复")
        retired = source.publish(doctor, fields, uuid4().hex, nurse=nurse_id)["id"]
        source.withdraw(doctor, retired, 1)
        closed_with_work = source.publish(doctor, fields, uuid4().hex, nurse=nurse_id)["id"]
        earlier_invite = source.release_invitation(nurse, closed_with_work, 1, uuid4().hex)
        earlier_patient = source.login(earlier_invite, role="patient")
        source.advance(earlier_patient, closed_with_work, 1, 0, uuid4().hex, "ask", "合成已停止计划的原留言")
        scheduler = FollowupCadence(source)
        today = local_day().isoformat()
        scheduler.sign(doctor, closed_with_work, {
            "revision": "1", "schedule": "0", "enabled": "1", "starts": today, "ends": today,
            "prompt": "09:00", "reminder": "12:00", "cutoff": "17:00", "threshold": "0", "repeat": "daily",
        })
        current = current.replace(hour=17, minute=5)
        scheduler.tick()
        callback = scheduler.status(nurse, closed_with_work)["tasks"][0]
        source.withdraw(doctor, closed_with_work, 1)
        stopped_after = source.publish(doctor, {**fields, "label": "合成后来退出"}, uuid4().hex, nurse=nurse_id)["id"]
        backup = tmp_path / "second-host" / "recovered.sqlite"
        backup.parent.mkdir()
        source.backup(backup)
        # A post-snapshot revocation must be applied again from the current roster.
        source.advance(nurse, closed_with_work, 1, 1, uuid4().hex, "answer", "合成备份后实际回复")
        scheduler.act(nurse, closed_with_work, callback["id"], "contacted", uuid4().hex, "", callback["basis"])
        source.withdraw(doctor, stopped_after, 1)
        source.revoke(doctor_id)
        recovered = PilotStore(backup)
        app = create_pilot_app(backup, origin=ORIGIN, hospital=hospital)
        with ExitStack() as clients:
            terminal, new_doctor, new_nurse, patient_web = [
                clients.enter_context(TestClient(app, base_url=ORIGIN)) for _ in range(4)
            ]
            route = "/api/visits/" + active

            def queue():
                return {item["id"]: item for item in terminal.get("/api/terminal").json()["visits"]}

            def staff_queue(client):
                return {item["id"]: item for item in client.get("/api/visits").json()["visits"]}

            def update(case, decision, basis=None, receipt=None, *, client=terminal):
                return send(client, "/api/terminal/recovery", {
                    "visit": case, "basis": basis or queue()[case]["recovery"]["basis"],
                    "decision": decision, "request_id": receipt or uuid4().hex,
                })

            assert send(terminal, "/api/login", {"code": terminal_key}).status_code == 401
            assert send(new_doctor, "/api/login", {"code": successor_key}).status_code == 401
            assert send(new_nurse, "/api/login", {"code": nurse_key}).status_code == 401
            assert send(patient_web, "/api/invite", {"code": access}).status_code == 401
            assert send(terminal, "/api/login", {"code": recovered.rotate_coordinator(terminal_id)}).is_success
            snapshot = queue()
            assert set(snapshot) == {active, stopped_after, closed_with_work}
            assert snapshot[active]["stopped"] and snapshot[active]["last_action"] == "answer"
            assert snapshot[closed_with_work]["last_action"] == "ask" and snapshot[closed_with_work]["recovery"]["archive"]
            assert update(closed_with_work, "resume").status_code == 409
            assert update(closed_with_work, "keep_stopped").is_success
            assert "合成准备说明" not in terminal.get("/api/terminal").text
            assert "合成备份前回复" not in terminal.get("/api/terminal").text
            assert update(active, "resume").status_code == 409
            assert update(stopped_after, "keep_stopped").is_success
            assert queue()[stopped_after]["recovery"]["decision"] == "keep_stopped"

            assert send(terminal, "/api/terminal/revoke", {"account": doctor_id}).is_success
            with pytest.raises(WorkflowError, match="找不到"):
                recovered.rotate_coordinator(doctor_id)
            for account, client in ((successor_id, new_doctor), (nurse_id, new_nurse)):
                assert send(client, "/api/login", {"code": recovered.rotate_coordinator(account)}).is_success
                assert client.get(route).status_code == 404
                assert send(terminal, "/api/terminal/scope", {
                    "account": account, "subject": "TEST-A", "label": fields["label"],
                }).is_success
            archived_route = "/api/visits/" + closed_with_work
            archived = new_nurse.get(archived_route).json()
            assert archived["stopped"] and archived["task"]["events"][0]["detail"] == "合成已停止计划的原留言"
            assert staff_queue(new_nurse)[closed_with_work]["recovery_history"]
            assert active not in staff_queue(new_nurse)
            cannot_reply = send(new_nurse, archived_route + "/action", {
                "action": "answer", "detail": "合成待核对回复", "version": "1",
                "revision": "1", "request_id": uuid4().hex,
            })
            assert cannot_reply.status_code == 409
            frozen_callback = new_nurse.get(archived_route + "/cadence").json()["tasks"][0]
            cannot_call = send(new_nurse, archived_route + "/cadence/action", {
                "task": frozen_callback["id"], "outcome": "contacted", "request_id": uuid4().hex,
                "basis": frozen_callback["basis"], "message": "",
            })
            assert cannot_call.status_code == 409
            assert frozen_callback["id"] == callback["id"] and "来自已停止的备份" in cannot_call.json()["error"]
            assert send(patient_web, "/api/invite", {"code": earlier_invite}).status_code == 401
            old_basis = snapshot[active]["recovery"]["basis"]
            assert send(terminal, "/api/terminal/reassign-doctor", {
                "visit": active, "doctor": successor_id, "basis": queue()[active]["doctor_basis"], "request_id": uuid4().hex,
            }).is_success
            assert update(active, "resume", old_basis).status_code == 409
            assert new_doctor.get(route).status_code == 404
            assert active not in staff_queue(new_doctor)
            p = send(new_doctor, "/api/hospital/preview", {"subject": "TEST-A"}).json()
            duplicate = send(new_doctor, "/api/hospital/publish", {
                "subject": "TEST-A", "fingerprint": p["fingerprint"], "kind": fields["kind"], "contact": fields["contact"],
                "instruction": fields["instruction"], "request_id": uuid4().hex, "nurse": nurse_id,
            })
            assert duplicate.status_code == 409

            basis = queue()[active]["recovery"]["basis"]
            assert update(active, "resume", basis, client=new_doctor).status_code == 403
            receipt = uuid4().hex
            assert update(active, "resume", basis, receipt).is_success
            assert update(active, "resume", basis, receipt).is_success
            old = new_doctor.get(route).json()
            assert old["stopped"] and old["recovery"]["decision"] == "resume"
            assert staff_queue(new_doctor)[active]["recovery_history"]
            assert staff_queue(new_nurse)[active]["recovery_history"]
            assert any(item["detail"] == "合成备份前回复" and item["answer_author"] == "合成护士"
                       for item in old["task"]["events"] if item["action"] == "answer")
            assert send(new_nurse, route + "/deliver", {"revision": "1", "request_id": uuid4().hex}).status_code == 409
            preview = send(new_doctor, route + "/preview-his", {"revision": "1"}).json()
            signed = {"revision": "1", "was_withdrawn": "1", "kind": fields["kind"], "contact": fields["contact"],
                      "instruction": "合成重新核对后的安排。", "fingerprint": preview["fingerprint"]}
            assert send(new_doctor, route + "/refresh-his", signed).status_code == 409
            assert update(active, "keep_stopped").is_success
            assert update(active, "resume").is_success
            assert send(new_doctor, route + "/refresh-his", {
                **signed, "recovery_basis": old["recovery"]["basis"],
            }).status_code == 409
            recovery_basis = new_doctor.get(route).json()["recovery"]["basis"]
            manual = send(new_doctor, route + "/revise", {
                **{key: value for key, value in fields.items() if key != "label"},
                "revision": "1", "was_withdrawn": "1", "recovery_basis": recovery_basis,
            })
            assert manual.status_code == 409 and new_doctor.get(route).json()["revision"] == 1
            assert send(new_doctor, route + "/refresh-his", {**signed, "recovery_basis": recovery_basis}).is_success
            assert "recovery" not in queue()[active]
            assert not staff_queue(new_doctor)[active].get("recovery_history")
            fresh = send(new_nurse, route + "/deliver", {"revision": "2", "request_id": uuid4().hex}).json()["access_code"]
            assert send(patient_web, "/api/invite", {"code": fresh}).is_success
            restored_plan = patient_web.get(route).json()
            assert restored_plan["id"] == active and restored_plan["revision"] == 2
            assert restored_plan["instruction"] == signed["instruction"]
            assert restored_plan["recovered_history_at"] == old["recovery"]["captured_at"]
            assert send(patient_web, "/api/invite", {"code": access}).status_code == 401

            second = tmp_path / "third-host" / "recovered-again.sqlite"
            second.parent.mkdir()
            backup_time = queue()[stopped_after]["recovery"]["captured_at"]
            current += timedelta(minutes=30)
            recovered.backup(second)
            next_store = PilotStore(second)
            next_desk = next_store.login(next_store.rotate_coordinator(terminal_id))
            carried = {row["id"]: row["recovery"] for row in next_store.terminal_status(next_desk)["visits"]}
            assert carried[stopped_after]["decision"] == "keep_stopped"
            assert carried[stopped_after]["captured_at"] == backup_time
            assert carried[closed_with_work]["archive"] and not carried[closed_with_work]["ready"]
            assert not carried[active]["decision"] and not carried[active]["ready"]
            with next_store.tx() as db:
                assert db.execute("SELECT count(*) FROM hospital_followup_scope").fetchone()[0] == 0
            next_store.terminal_reassign(
                next_desk, stopped_after, "doctor", successor_id, queue()[stopped_after]["doctor_basis"], uuid4().hex,
            )
            last_doctor = next_store.login(next_store.rotate_coordinator(successor_id))
            with pytest.raises(WorkflowError, match="核对恢复记录"):
                next_store.replace(last_doctor, stopped_after, 1, True, fields)
