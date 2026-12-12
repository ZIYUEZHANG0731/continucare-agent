from uuid import uuid4

import pytest
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import team as team  # noqa: PLC0414
from test_ortho_previsit import command
from test_patient_discharge import send
from test_previsit_transfer_policy import SOURCES, TARGET, teach
from test_specialty_previsit import CORE

from continucare_v2.previsit_transfer import TransferReview

DESK = "/api/terminal/previsit-transfer"


def test_review_controls_real_patient_prompt_and_conflicting_sign_suspends_it(team_on_controlled_clock, cadence):
    patient, nurse, doctor, terminal, path, *_ = team_on_controlled_clock
    _, move, scheduler = cadence
    move(4, 9)
    route = path + "/previsit"
    assignment = doctor.get(path).json()["reply_draft_scope"]
    command(doctor, route, "start", doctor.get(route).json(), assignment=assignment,
            data={"confirmed": "1", "specialty": TARGET}).raise_for_status()
    values = {**CORE, "weight_context": "合成患者在自己的记录本里写下称重场景"}
    command(patient, route, "save", patient.get(route).json(), data=values).raise_for_status()

    def review():
        page = terminal.get(DESK)
        page.raise_for_status()
        assert values["weight_context"] not in page.text
        return next(p for p in page.json()["profiles"] if p["specialty"] == TARGET)

    def agent():
        return patient.get(route).json()["agent"]

    assert review()["state"] == "insufficient"
    for source in SOURCES:
        teach(TransferReview(scheduler.store), source)
    assert review()["state"] == "pending"
    assert agent()["next_action"] == "confirm_submission"
    enable = {"specialty": TARGET, "basis": review()["basis"], "operation": "enable", "attempt": uuid4().hex}
    for role in (doctor, nurse, patient):
        assert role.get(DESK).status_code == send(role, DESK, enable).status_code == 403
    for wrong in ({"operation": "edit"}, {"specialty": "unregistered"}, {"attempt": "broken"}, {"note": "附加文本"}):
        assert send(terminal, DESK, {**enable, **wrong}).status_code == 400
    assert send(terminal, DESK, enable).json() == {"revision": 1}
    assert agent()["next_action"] == "weight_value"
    assert "体重" in agent()["summary"] and "直接提交" in agent()["summary"]
    assert "suggestions" not in doctor.get(route).json()["agent"]
    for delta, action in (({"daily": ""}, "daily"), ({"paper_title": "合成报告"}, "paper_date"),
                          ({"weight_context": "我现在喘不上气"}, "urgent_help"), ({}, "weight_value")):
        command(patient, route, "save", patient.get(route).json(), data={**values, **delta}).raise_for_status()
        assert agent()["next_action"] == action
    command(patient, route, "submit", patient.get(route).json(), data=values).raise_for_status()
    assert agent()["next_action"] == "wait_for_clinician"
    sign = {"confirmed": "1", "source": "none", "note": "合成医生记录", "feedback": "complete"}
    before, key = doctor.get(route).json(), uuid4().hex
    for _ in range(2):
        command(doctor, route, "sign", before, assignment=assignment, data=sign, key=key).raise_for_status()
    assert review()["state"] == "needs_review" and not review()["rules"]
    assert '"feedback"' not in patient.get(route).text
    with scheduler.store.tx() as db:
        assert db.execute("SELECT sum(votes) FROM previsit_feedback WHERE specialty=?", (TARGET,)).fetchone()[0] == 1


@pytest.mark.parametrize("extra", [{}, {"activity_value": "我现在喘不上气"}])
def test_empty_or_urgent_record_does_not_teach_even_when_caller_sends_a_rating(team_on_controlled_clock, cadence, extra):
    patient, _, doctor, _, path, *_ = team_on_controlled_clock
    _, move, scheduler = cadence
    move(4, 9)
    route = path + "/previsit"
    assignment = doctor.get(path).json()["reply_draft_scope"]
    command(doctor, route, "start", doctor.get(route).json(), assignment=assignment, data={"confirmed": "1"}).raise_for_status()
    command(patient, route, "submit", patient.get(route).json(), data={**CORE, **extra}).raise_for_status()
    before = doctor.get(route).json()
    assert not before["feedback_allowed"]
    sign = {"confirmed": "1", "source": "none", "note": "合成医生记录"}
    invalid = command(doctor, route, "sign", before, assignment=assignment, data={**sign, "feedback": "complete"})
    assert invalid.status_code == 400
    command(doctor, route, "sign", before, assignment=assignment, data=sign).raise_for_status()
    with scheduler.store.tx() as db:
        assert db.execute("SELECT count(*) FROM previsit_feedback").fetchone()[0] == 0
