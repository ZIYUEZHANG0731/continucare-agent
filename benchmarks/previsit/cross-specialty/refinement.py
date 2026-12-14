import json
from contextlib import ExitStack
from itertools import permutations

from counterchecks import DEPARTMENTS, visit
from transfer import change, observe, open_round, review
from workflows import check, client, command, team

RECORD = {"value": "单独抄在小册子上的合成记录", "when": "本周五起床以后", "context": "吃完早餐在客厅休息"}
DONE = "confirm_submission"


def replay(index, trigger, ask, other):
    target, first, second = (DEPARTMENTS * 2)[index:index + 3]
    with team() as clinic, ExitStack() as sessions:
        origin, _, _, terminal, _ = clinic
        for source in (first, second):
            visit(clinic, source, (trigger,), ask)
            visit(clinic, source, (trigger, ask), "complete")
            visit(clinic, source, (other,), "complete")
        change(terminal, target, "enable")
        drafts = []
        for mask in range(8):
            patient = sessions.enter_context(client(origin))
            path, state, fields = open_round(clinic, patient, target)
            record = {role for bit, role in enumerate(RECORD) if mask & (1 << bit)}
            values = {fields[role]: RECORD[role] for role in record}
            command(patient, path, "save", state, reason="整理家中记录", changes="这周没有新变化",
                    daily="照常出门买菜", **values)
            drafts.append((patient, path, fields, record))

        def actions():
            return [observe(patient, path, fields) for patient, path, fields, _ in drafts]

        expected = [ask if record == {trigger} else DONE for *_, record in drafts]
        broad = actions()
        check(broad == [ask if trigger in record and ask not in record else DONE for *_, record in drafts])
        visit(clinic, first, (trigger, other), "complete")
        suspended = actions()
        check(suspended == [DONE] * 8 and not review(terminal)[target]["rules"])
        visit(clinic, second, (trigger, other), "complete")
        pending = review(terminal)[target]
        check(pending["state"] == "needs_review" and actions() == suspended)
        if pending["rules"]:
            change(terminal, target, "enable")
        revised = actions()
        if pending["rules"]:
            change(terminal, target, "pause")
            check(actions() == suspended)
        return {"target": target, "sources": [first, second], "given": trigger, "ask": ask, "unless": other,
                "expected": expected, "original": broad, "suspended": suspended, "reviewed": revised,
                "candidate": bool(pending["rules"])}


if __name__ == "__main__":
    cases = [replay(i, *roles) for i, roles in enumerate(permutations(RECORD))]
    print(json.dumps(cases, ensure_ascii=False, indent=2))
    check(all(row["candidate"] and row["expected"] == row["reviewed"] for row in cases))
