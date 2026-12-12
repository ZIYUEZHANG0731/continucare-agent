"""Challenge each pair of roles and replay incomplete drafts against the local application."""

import argparse
import json
from itertools import permutations
from pathlib import Path

from transfer import CORE, SOURCES, TARGETS, change, open_round, review, teach
from workflows import check, client, command, request, team

DEPARTMENTS = SOURCES + TARGETS
VALUES = {"value": "按原记录填写", "when": "周二早上", "context": "晨间记录时"}


def visit(clinic, specialty, record, rating=None):
    origin, doctor, _, _, _ = clinic
    with client(origin) as patient:
        path, state, fields = open_round(clinic, patient, specialty)
        form = path + "/previsit"
        answers = {fields[r]: VALUES[r] for r in record}
        command(patient, path, "submit" if rating else "save", state, reason="核对带回的记录",
                changes="和以前一样", daily="平时活动如常", **answers)
        if rating:
            command(doctor, path, "sign", request(doctor, form), note="核对合成记录", source="none",
                    confirmed="1", feedback=fields.get(rating, rating))
            check(request(patient, form)["signed"] is not None)
        return request(patient, form)["agent"]["next_action"], fields


def directions():
    results = []
    for i, (trigger, ask, contrast) in enumerate(permutations(VALUES)):
        target, *sources = (DEPARTMENTS * 2)[i:i+3]
        with team() as clinic:
            terminal = clinic[3]
            for source in sources:
                visit(clinic, source, (trigger,), ask)
                visit(clinic, source, (trigger, ask), "complete")
            check(review(terminal)[target]["state"] == "insufficient")
            for source in sources:
                visit(clinic, source, (contrast,), "complete")
            check(review(terminal)[target]["state"] == "pending")
            change(terminal, target, "enable")
            visit(clinic, sources[0], (trigger,), ask)
            check(review(terminal)[target]["state"] == "enabled")
            correct = 0
            for shape in range(8):
                record = [name for bit, name in enumerate(VALUES) if shape & (1 << bit)]
                action, fields = visit(clinic, target, record)
                expected = fields[ask] if trigger in record and ask not in record else "confirm_submission"
                correct += action == expected
            visit(clinic, target, (trigger, contrast), "complete")
            check(review(terminal)[target]["state"] == "needs_review")
            check(visit(clinic, target, (trigger,))[0] == "confirm_submission")
            results.append({"sources": sources, "target": target, "trigger": trigger, "ask": ask, "correct": correct,
                            "total": 8, "target_veto": True})
    return results


def incomplete(path):
    rows = [row for row in json.loads(path.read_text(encoding="utf-8")) if not row["changes"].strip()]
    check(len(rows) == 25 and {row["specialty"] for row in rows} == set(TARGETS))
    with team() as clinic:
        teach(clinic)
        for code in TARGETS:
            change(clinic[3], code, "enable")
        correct = 0
        for case in rows:
            with client(clinic[0]) as patient:
                path, state, fields = open_round(clinic, patient, case["specialty"])
                values = {name: case[name] for name in CORE}
                values.update({fields[k]: v for k, v in case["record"].items()})
                command(patient, path, "save", state, **values)
                correct += request(patient, path + "/previsit")["agent"]["next_action"] == "changes"
    return {"correct": correct, "total": len(rows), "required_field": "changes"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incomplete", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = {"directions": directions(), "incomplete": incomplete(args.incomplete)}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return int(any(r["correct"] != r["total"] for r in [*report["directions"], report["incomplete"]]))


if __name__ == "__main__":
    raise SystemExit(main())
