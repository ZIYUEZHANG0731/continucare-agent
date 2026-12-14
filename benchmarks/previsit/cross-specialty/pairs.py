"""Replay signed two-field prompts across five held-out specialties through the pilot HTTP API."""

import json
from contextlib import ExitStack
from itertools import combinations

from counterchecks import DEPARTMENTS, VALUES, visit
from transfer import change, observe, open_round, review
from workflows import check, client, command, request, team

SHAPES = [shape for size in range(4) for shape in combinations(VALUES, size)]
CONFIRM = "confirm_submission"


def expected(shape):
    return next(role for role in VALUES if role not in shape) if len(shape) == 2 else CONFIRM


def exercise(index):
    target, *sources = (DEPARTMENTS * 2)[index:index + 3]
    with team() as clinic, ExitStack() as sessions:
        origin, _, nurse, terminal, nurse_id = clinic
        for source in sources:
            doctor = sessions.enter_context(client(origin))
            staff = request(terminal, "/api/terminal/staff", role="doctor", name="合成接诊医生" + source)
            request(doctor, "/api/login", code=staff["access_code"])
            for shape in SHAPES[1:]:
                vote = expected(shape)
                visit((origin, doctor, nurse, terminal, nurse_id), source, shape, "complete" if vote == CONFIRM else vote)
            if source == sources[0]:
                check(not review(terminal)[target]["rules"])
        drafts = []
        for shape in SHAPES:
            patient = sessions.enter_context(client(origin))
            path, state, fields = open_round(clinic, patient, target)
            command(patient, path, "save", state, reason="整理复诊记录", changes="近来如常", daily="照常上班",
                    **{fields[role]: VALUES[role] for role in shape})
            drafts.append((patient, path, fields))

        def actions(verify_home=False):
            steps = []
            for patient, path, fields in drafts:
                step = observe(patient, path, fields)
                if verify_home:
                    home = request(patient, path + "/checkins")["cadence"]["next_action"]
                    reply = request(patient, path + "/ask-plan", question="今天先做什么？", revision="1")
                    check(reply == {**home, "today_action": True} and home["previsit_step"] == fields.get(step, step))
                steps.append(step)
            return steps

        before = actions()
        check(before == [CONFIRM] * len(SHAPES))
        rules = review(terminal)[target]["rules"]
        result = {"target": target, "sources": sources, "proposed": len(rules), "before": before}
        if not rules:
            return result
        check(len(rules) == 3)
        change(terminal, target, "enable")
        result["approved"] = actions(verify_home=True)
        check(result["approved"] == [expected(shape) for shape in SHAPES])
        veto = [shape for shape in SHAPES if len(shape) == 2][index % 3]
        visit(clinic, target, veto, "complete")
        check(review(terminal)[target]["state"] == "needs_review" and actions() == before)
        change(terminal, target, "enable")
        result.update(veto=veto, revised=actions(verify_home=True))
        check(result["revised"] == [CONFIRM if shape == veto else expected(shape) for shape in SHAPES])
        change(terminal, target, "pause")
        check(actions() == before)
        return result


if __name__ == "__main__":
    rows = [exercise(index) for index in range(len(DEPARTMENTS))]
    print(json.dumps({"shapes": SHAPES, "results": rows}, indent=2))
    check(all(row["proposed"] == 3 for row in rows))
