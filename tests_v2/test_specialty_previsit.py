import hashlib
import json
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import team as team  # noqa: PLC0414
from test_ortho_previsit import command, radiology

from continucare_v2.store import utc_now

DEPARTMENTS = [
    ("orthopedics", "骨科", "activity", "RAD"),
    ("cardiology", "心内科", "pressure", "EC"),
    ("endocrinology", "内分泌科", "glucose", "LAB"),
    ("respiratory", "呼吸科", "breathing", "PF"),
    ("nephrology", "肾内科", "weight", "LAB"),
]
CORE = {"reason": "核对记录本", "changes": "记在纸上了", "daily": "和以往一样"}


@pytest.mark.parametrize("code,label,prefix,category", DEPARTMENTS)
def test_profile_stays_with_original_submission_and_report(team_on_controlled_clock, cadence, code, label, prefix, category):
    patient, nurse, doctor, terminal, path, _, _, source = team_on_controlled_clock
    route = path + "/previsit"
    _, move, _ = cadence
    move(4, 9)
    queries = []
    answer = radiology(source["day"])
    report = answer["entry"][0]["resource"]
    report["category"][0]["coding"][0]["code"] = category
    report["code"]["text"] = "本次合成报告"

    def fetch(method, url, *args):
        queries.append(parse_qs(urlsplit(url).query)["category"])
        return 200, answer

    source["clinical"] = fetch
    assignment = doctor.get(path).json()["reply_draft_scope"]
    before = doctor.get(route).json()
    assert {p["code"] for p in before["profiles"]} == {d[0] for d in DEPARTMENTS}
    start = {"confirmed": "1", "specialty": code}
    key = uuid4().hex
    first = command(doctor, route, "start", before, data=start, assignment=assignment, key=key)
    assert first.is_success
    assert command(doctor, route, "start", before, data=start, assignment=assignment, key=key).json() == first.json()
    altered = {**start, "specialty": "cardiology" if code != "cardiology" else "respiratory"}
    assert command(doctor, route, "start", before, data=altered, assignment=assignment, key=key).status_code == 409
    assert nurse.get(route).status_code == 403 and terminal.get(route).status_code == 403
    state = patient.get(route).json()
    assert state["specialty"] == code and state["profile"]["label"] == label and not state["profiles"]
    assert state["profile"]["version"] == 1
    assert patient.get(path).json()["previsit_specialty"] == label
    assert [field["name"] for field in state["profile"]["fields"]] == [prefix + "_" + role for role in ("value", "when", "context")]
    observation = {prefix + "_value": "这是本次记录原话", prefix + "_context": "在家记录"}
    for wrong in ({"specialty": code}, {"feedback": "complete"}, {prefix + "_value": "字" * 201},
                  {"activity_when" if prefix != "activity" else "glucose_when": "不属于本次记录"}):
        assert command(patient, route, "submit", state, data={**CORE, **wrong}).status_code == 400
    command(patient, route, "save", state, data={**CORE, **observation}).raise_for_status()
    assert not doctor.get(route).json()["intake"]
    command(patient, route, "submit", patient.get(route).json(), data={**CORE, **observation}).raise_for_status()
    submitted = doctor.get(route).json()
    assert all(submitted["intake"][name] == value for name, value in observation.items())
    assert submitted["feedback_allowed"]
    pending = doctor.get("/api/visits").json()["visits"][0]
    assert pending["previsit_specialty"] == label and pending["ortho_pending"]
    report_path = route + "/reports?revision=1&round=" + state["round"]
    for client in (doctor, patient):
        assert client.get(route + "/reports?revision=1&round=" + uuid4().hex).status_code == 409
    assert not queries
    reports = doctor.get(report_path).json()
    assert reports["state"] == "current"
    evidence = reports["reports"][0]
    sign = {"note": "合成医生核对完成。", "confirmed": "1", "source": evidence["reference"],
            "report_basis": evidence["basis"], "feedback": prefix + "_when"}
    for wrong in ({"specialty": code}, {"feedback": prefix + "_value"}, {"feedback": "unknown"}):
        assert command(doctor, route, "sign", submitted, assignment=assignment, data={**sign, **wrong}).status_code == 400
    report["meta"]["versionId"] = "2"
    assert command(doctor, route, "sign", submitted, assignment=assignment, data=sign).status_code == 409
    sign["report_basis"] = doctor.get(report_path).json()["reports"][0]["basis"]
    key = uuid4().hex
    signed = command(doctor, route, "sign", submitted, assignment=assignment, data=sign, key=key)
    signed.raise_for_status()
    assert command(doctor, route, "sign", submitted, assignment=assignment, data=sign, key=key).json() == signed.json()
    state = patient.get(route).json()
    assert state["signed"]["specialty"] == code and state["signed"]["specialty_label"] == label
    assert state["signed"]["report"]["version"] == "2" and state["signed"]["note"] == sign["note"]
    assert "feedback" not in state["signed"]
    assert queries and all(q == ["http://terminology.hl7.org/CodeSystem/v2-0074|" + category] for q in queries)


def test_existing_start_without_specialty_preserves_original_receipt_and_payload(team_on_controlled_clock, cadence):
    patient, _, doctor, _, path, visit, *_ = team_on_controlled_clock
    store = cadence[2].store
    route = path + "/previsit"
    before = doctor.get(route).json()
    doctor_id = doctor.get("/api/visits").json()["actor"]["id"]
    assignment = doctor.get(path).json()["reply_draft_scope"]
    key, original = uuid4().hex, uuid4().hex
    fields = {"confirmed": "1", "new_appointment": "", "round": "", "assignment": assignment}
    request = json.dumps(["start", 1, 0, fields], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(request.encode()).hexdigest()
    with store.tx(write=True) as db:
        bound = store._bound_source(db, visit, 1)
        payload = json.dumps({"appointment_basis": bound["namespace"] + "/" + bound["reference"],
                              "appointment_day": before["appointment"], "intake": {}})
        db.execute("INSERT INTO orthopedic_rounds VALUES (?,?,1)", (original, visit))
        db.execute("INSERT INTO orthopedic_round_events VALUES (?,1,1,?,?,?,?,'start',?)",
                   (original, doctor_id, key, digest, utc_now(), payload))
    replay = command(doctor, route, "start", before, data={"confirmed": "1"}, assignment=assignment, key=key)
    assert replay.json() == {"round": original, "version": 1, "saved": True}
    state = patient.get(route).json()
    assert state["specialty"] == "orthopedics" and state["profile"]["version"] == 1
    command(patient, route, "save", state, data={**CORE, "activity_when": "昨天"}).raise_for_status()
    assert patient.get(route).json()["round"] == original
    with store.tx() as db:
        persisted = db.execute("SELECT payload,request_hash FROM orthopedic_round_events WHERE request_id=?", (key,))
        assert tuple(persisted.fetchone()) == (payload, digest)


def test_doctor_only_start_rejects_unrecognized_specialties(team):
    patient, nurse, doctor, _, path, *_ = team
    route = path + "/previsit"
    state = doctor.get(route).json()
    assignment = doctor.get(path).json()["reply_draft_scope"]
    for role in (patient, nurse):
        attempt = command(role, route, "start", state, data={"confirmed": "1", "specialty": "respiratory"}, assignment=assignment)
        assert attempt.status_code == 403
    for invalid in ("", " ", "other", "心内科", "CARDIOLOGY", "cardiology/orthopedics"):
        result = command(doctor, route, "start", state, data={"confirmed": "1", "specialty": invalid}, assignment=assignment)
        assert result.status_code == 400
    assert doctor.get(route).json()["stage"] == "inactive"
