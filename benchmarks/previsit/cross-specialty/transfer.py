"""Compare masked and approved optional questions on identical synthetic drafts over HTTP."""

import argparse
import json
import re
from collections import Counter
from contextlib import ExitStack
from itertools import combinations
from pathlib import Path
from uuid import uuid4

from workflows import check, client, command, invite, publish, request, start, team

DESK = "/api/terminal/previsit-transfer"
SOURCES = ("orthopedics", "cardiology")
TARGETS = ("endocrinology", "respiratory", "nephrology")
ROLES = {"value", "when", "context"}
CORE = ("reason", "changes", "daily", "questions", "paper_title")
PRIORITY = {"daily", "paper_date", "urgent_help"}
ACTIONS = ROLES | PRIORITY | {"confirm_submission"}
SHAPES = {frozenset(shape) for size in range(len(ROLES) + 1) for shape in combinations(ROLES, size)}
LESSONS = (
    ({"value": "原本的合成记录"}, "when"),
    ({"when": "上周三清晨"}, "value"),
    ({"value": "另一次记录", "when": "昨天傍晚"}, "complete"),
    ({"context": "在家短暂休息"}, "complete"),
)
TAUGHT_SHAPES = {frozenset(record) for record, _ in LESSONS}
VALUE_AND_TIME = {"value", "when"}


class InvalidCases(ValueError):
    pass


def review(terminal):
    return {item["specialty"]: item for item in request(terminal, DESK)["profiles"]}


def change(terminal, target, operation):
    entry = review(terminal)[target]
    request(terminal, DESK, specialty=target, operation=operation, basis=entry["basis"], attempt=uuid4().hex)
    check(review(terminal)[target]["state"] == {"enable": "enabled", "pause": "paused"}[operation])


def open_round(clinic, patient, code):
    _, doctor, nurse, _, nurse_id = clinic
    path = publish(doctor, nurse_id)
    start(doctor, path, code)
    invite(nurse, patient, path)
    state = request(patient, path + "/previsit")
    check(state["specialty"] == code and state["previous"] is None)
    fields = {field["role"]: field["name"] for field in state["profile"]["fields"]}
    check(fields.keys() == ROLES)
    return path, state, fields


def teach(clinic):
    origin, doctor, _, terminal, _ = clinic
    check(all(item["state"] == "insufficient" for item in review(terminal).values()))
    for code in SOURCES:
        for record, rating in LESSONS:
            with client(origin) as patient:
                path, state, fields = open_round(clinic, patient, code)
                command(patient, path, "submit", state, reason="复核记录", changes="如常", daily="照常",
                        **{fields[k]: v for k, v in record.items()})
                submitted = request(doctor, path + "/previsit")
                check(submitted["feedback_allowed"])
                command(doctor, path, "sign", submitted, note="核对合成记录", confirmed="1", source="none",
                        feedback=fields.get(rating, rating))
        if code == SOURCES[0]:
            check(all(item["state"] == "insufficient" for item in review(terminal).values()))
    entries = review(terminal)
    check(all(entries[code]["state"] == "insufficient" for code in SOURCES))
    for target in TARGETS:
        entry = entries[target]
        check(entry["state"] == "pending" and len(entry["rules"]) == 2)
        for evidence in entry["evidence"]:
            check({s["specialty"] for s in evidence["sources"]} == set(SOURCES))


def load_cases(path):
    cases = json.loads(path.read_text(encoding="utf-8"))
    check(isinstance(cases, list))
    for case in cases:
        check(isinstance(case, dict) and case.keys() == {"id", "specialty", *CORE, "record", "expected"})
        check(all(isinstance(case[name], str) for name in case if name != "record"))
        check(re.fullmatch("[A-Za-z0-9_-]+", case["id"]) and case["expected"] in ACTIONS)
        check(isinstance(case["record"], dict) and case["record"].keys() <= ROLES
              and all(isinstance(v, str) and v.strip() for v in case["record"].values()))
    check(Counter(c["specialty"] for c in cases) == dict.fromkeys(TARGETS, 11))
    check(len({c["id"] for c in cases}) == len(cases))
    for target in TARGETS:
        rows = [c for c in cases if c["specialty"] == target]
        core = [c for c in rows if c["expected"] not in PRIORITY]
        check(Counter(frozenset(c["record"]) for c in core) == Counter(SHAPES))
        check(Counter(c["expected"] for c in rows if c["expected"] in PRIORITY) == Counter(PRIORITY))
        for case in core:
            missing = VALUE_AND_TIME.difference(case["record"])
            check(case["expected"] == (next(iter(missing)) if len(missing) == 1 else "confirm_submission"))
        for case in rows:
            action = case["expected"]
            check(all(case[name].strip() for name in ("reason", "changes")))
            check(bool(case["daily"].strip()) == (action != "daily"))
            if action not in {"daily", "urgent_help"}:
                check(bool(case["paper_title"].strip()) == (action == "paper_date"))
    return cases


def observe(patient, path, fields):
    state = request(patient, path + "/previsit")
    agent = state["agent"]
    action = agent["next_action"]
    for field in state["profile"]["fields"]:
        if action == field["name"]:
            check(agent["summary"] == field["prompt"] and action == fields[field["role"]])
            return field["role"]
    check(action in ACTIONS - ROLES)
    return action


def compare(clinic, target, cases):
    origin, _, _, terminal, _ = clinic
    with ExitStack() as stack:
        drafts = []
        for case in cases:
            patient = stack.enter_context(client(origin))
            path, state, fields = open_round(clinic, patient, target)
            values = {k: case[k] for k in CORE}
            values.update({fields[k]: v for k, v in case["record"].items()})
            command(patient, path, "save", state, **values)
            drafts.append((patient, path, fields, values))
        observations = {}
        for mode, operation in (("before", None), ("enabled", "enable"), ("paused", "pause")):
            if operation:
                change(terminal, target, operation)
            observations[mode] = [observe(patient, path, fields) for patient, path, fields, _ in drafts]
        change(terminal, target, "enable")
        results = []
        for i, (patient, path, fields, values) in enumerate(drafts):
            case = cases[i]
            row = {"id": case["id"], "specialty": target, "expected": case["expected"], "shape": sorted(case["record"]),
                   **{mode: actions[i] for mode, actions in observations.items()}}
            if row["enabled"] in ROLES:
                state = request(patient, path + "/previsit")
                check(state["agent"]["next_action"] == fields[row["enabled"]])
                command(patient, path, "submit", state, **values)
                check(request(patient, path + "/previsit")["stage"] == "submitted")
                row["skipped"] = True
            results.append(row)
        return results


def paired(rows):
    gains = sum(row["before"] != row["expected"] == row["enabled"] for row in rows)
    losses = sum(row["before"] == row["expected"] != row["enabled"] for row in rows)
    return {"total": len(rows), "gains": gains, "losses": losses}


def evaluate(path):
    try:
        cases = load_cases(path)
    except (OSError, ValueError) as exc:
        raise InvalidCases("Expected eight distinct observation shapes and three priority controls per target.") from exc
    with team() as clinic:
        teach(clinic)
        results = [row for code in TARGETS
                   for row in compare(clinic, code, [case for case in cases if case["specialty"] == code])]
    priority = [row for row in results if row["expected"] in PRIORITY]
    core = [row for row in results if row["expected"] not in PRIORITY]
    strata = {
        "taught_shapes": paired([row for row in core if frozenset(row["shape"]) in TAUGHT_SHAPES]),
        "untaught_shapes": paired([row for row in core if frozenset(row["shape"]) not in TAUGHT_SHAPES]),
        "priority": paired(priority),
    }
    return {"source_signatures": len(SOURCES) * len(LESSONS), "sources": list(SOURCES), "targets": list(TARGETS),
            "total": len(results), "correct": {mode: sum(r[mode] == r["expected"] for r in results)
                                               for mode in ("before", "enabled", "paused")},
            "paired": paired(results), "by_shape_group": strata,
            "by_specialty": {code: paired([row for row in results if row["specialty"] == code]) for code in TARGETS},
            "priority_controls_with_trigger": {
                code: sorted(row["expected"] for row in priority if row["specialty"] == code
                             and len(VALUE_AND_TIME.intersection(row["shape"])) == 1)
                for code in TARGETS
            },
            "rollback_changes": sum(r["before"] != r["paused"] for r in results),
            "expected_optional_asks": sum(r["expected"] in ROLES for r in results),
            "skips_accepted": sum(bool(r.get("skipped")) for r in results), "results": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = evaluate(args.cases)
    except InvalidCases as exc:
        parser.error(str(exc))
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print({key: value for key, value in report.items() if key != "results"})
    passed = (report["correct"]["enabled"] == report["total"] and report["rollback_changes"] == 0
              and report["by_shape_group"]["priority"]["gains"] == 0
              and report["paired"]["losses"] == 0 and report["by_shape_group"]["untaught_shapes"]["gains"] > 0
              and report["by_shape_group"]["taught_shapes"]["gains"] > 0
              and all(group["gains"] > 0 for group in report["by_specialty"].values())
              and 0 < report["expected_optional_asks"] == report["skips_accepted"])
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
