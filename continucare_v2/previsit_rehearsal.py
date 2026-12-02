"""Derive a previsit prompt candidate from synthetic failures and replay it through the patient API."""

import argparse
import hashlib
import json
import tempfile
from datetime import timedelta
from itertools import combinations
from pathlib import Path
from uuid import uuid4

from .pilot import create_pilot_app
from .pilot_store import PilotStore, local_day

ORIGIN = "http://127.0.0.1:8789"
PAPER = ("paper_title", "paper_date", "paper_text")
# Learn from singleton failures and positive controls. Paired partials are reserved for acceptance.
DISCOVERY = {
    "no-attachment": ((), "ready"), "complete": (PAPER, "ready"),
    "title-alone": (("paper_title",), "ready"), "date-alone": (("paper_date",), "ready"),
    "excerpt-alone": (("paper_text",), "ready"),
}
ACCEPTANCE = {
    "title-and-date": (("paper_title", "paper_date"), "ready"),
    "title-and-excerpt": (("paper_title", "paper_text"), "ready"),
    "date-and-excerpt": (("paper_date", "paper_text"), "ready"),
    "no-report": ((), "ready"), "full-report": (PAPER, "ready"),
    "core-question-first": (("paper_title", "paper_text"), "missing_daily"),
    "urgent-notice-first": (("paper_date", "paper_text"), "urgent"),
}


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def replay(cases: dict, skill: tuple[str, ...]) -> list[dict]:
    from starlette.testclient import TestClient

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "synthetic.sqlite"
        store = PilotStore(path)
        _, doctor_code = store.issue_staff("合成接诊医生", "doctor")
        nurse_id, nurse_code = store.issue_staff("合成接诊护士", "nurse")
        doctor_token, nurse_token = store.login(doctor_code), store.login(nurse_code)
        day = local_day()
        plan = {"kind": "check-appointment", "label": "合成复诊", "contact": "合成病区",
                "appointment": (day + timedelta(days=1)).isoformat(), "instruction": "核对合成复诊安排。", "provenance": "演练"}
        form = {"reason": "核对下次复诊", "changes": "如常", "daily": "日常活动如常", "paper_title": "合成报告",
                "paper_date": day.isoformat(), "paper_text": "合成原件摘录"}
        app = create_pilot_app(path, origin=ORIGIN, previsit_skill=skill)
        traces = []
        with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as doctor:
            doctor.post("/api/login", json={"code": doctor_code}).raise_for_status()
            for case_id, (present, context) in cases.items():
                visit = store.publish(doctor_token, plan, uuid4().hex, nurse=nurse_id)["id"]
                if not isinstance(visit, str):
                    raise TypeError("Synthetic visit creation did not return its identifier.")
                route = "/api/visits/" + visit
                assignment = doctor.get(route).json()["reply_draft_scope"]
                route += "/previsit"
                initial = doctor.get(route).json()
                _command(doctor, route, "start", initial, {"assignment": assignment, "confirmed": "1"}).raise_for_status()
                invitation = store.release_invitation(nurse_token, visit, 1, uuid4().hex)
                values = {key: value for key, value in form.items() if key not in PAPER or key in present}
                if context == "missing_daily":
                    values.pop("daily")
                elif context == "urgent":
                    values["changes"] = "现在呼吸困难。"
                with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as patient:
                    patient.post("/api/invite", json={"code": invitation}).raise_for_status()
                    state = patient.get(route).json()
                    _command(patient, route, "save", state, values).raise_for_status()
                    trace = _follow_prompts(patient, route, values, form)
                traces.append({"case": case_id, "paper_present": list(present), **trace})
        return traces


def _command(client, route, operation, state, fields):
    return client.post(route + "/" + operation, json={"revision": str(state["revision"]), "round": state["round"],
                       "version": str(state["version"]), "request_id": uuid4().hex, **fields})


def _follow_prompts(patient, route, values, form):
    actions = []
    for _ in range(len(form) + 1):
        state = patient.get(route).json()
        action = state["agent"]["next_action"]
        actions.append(action)
        if action == "urgent_help":
            return {"actions": actions, "outcome": "urgent_notice" if state["agent"]["notice"] else "missing_notice"}
        if action == "confirm_submission":
            response = _command(patient, route, "submit", state, values)
            if response.is_success:
                receipt = patient.get(route).json()
                stored = receipt["intake"]
                ok = receipt["stage"] == "submitted" and all(stored.get(k) == v for k, v in values.items())
                outcome = "submitted" if ok else "receipt_mismatch"
            elif response.status_code == 400 and "纸面资料需要" in response.json().get("error", ""):
                outcome = "paper_incomplete"
            else:
                outcome = "unexpected_response"
            return {"actions": actions, "submit_status": response.status_code, "outcome": outcome}
        if action not in form or values.get(action) or (action in PAPER and not any(values.get(key) for key in PAPER)):
            return {"actions": actions, "outcome": "unusable_prompt"}
        values[action] = form[action]
        _command(patient, route, "save", state, values).raise_for_status()
    return {"actions": actions, "outcome": "turn_limit"}


def reflect(traces: list[dict]) -> tuple[dict, tuple[str, ...]]:
    observed = {row["case"]: row for row in traces}
    if len(observed) != len(traces) or set(observed) != DISCOVERY.keys():
        raise ValueError("Discovery traces must cover the complete frozen discovery set.")
    failures = [row["case"] for row in traces if row["outcome"] == "paper_incomplete"]
    rules = []
    expected_status = {"paper_incomplete": 400, "submitted": 200}
    consistent = all(
        row["paper_present"] == list(DISCOVERY[row["case"]][0])
        and row["actions"] == ["confirm_submission"]
        and row["outcome"] in expected_status
        and row.get("submit_status") == expected_status[row["outcome"]]
        for row in traces
    )
    if failures and consistent:
        for count in range(2, len(PAPER) + 1):
            for fields in combinations(PAPER, count):
                matches = True
                for row in traces:
                    present = set(fields).intersection(row["paper_present"])
                    predicts_rejection = 0 < len(present) < len(fields)
                    if predicts_rejection != (row["outcome"] == "paper_incomplete"):
                        matches = False
                        break
                if matches:
                    rules.append(fields)
    found = len(rules) == 1
    return ({"failure": "premature_confirmation" if failures else "none", "failed_cases": failures,
             "observation": "confirmation_then_incomplete_paper" if failures else "no_target_failure",
             "consistent_rules": len(rules), "decision": "propose" if found else "abstain"}, rules[0] if found else ())


def assess(baseline: list[dict], candidate: list[dict]) -> dict:
    def score(traces):
        records = {row["case"]: row for row in traces}
        if len(records) != len(traces) or set(records) != ACCEPTANCE.keys():
            raise ValueError("Acceptance traces must cover the complete frozen acceptance set.")
        passed = set()
        for case_id, (present, context) in ACCEPTANCE.items():
            row = records[case_id]
            if context == "urgent":
                ok = row["outcome"] == "urgent_notice" and row["actions"] == ["urgent_help"]
            else:
                required = ["daily"] if context == "missing_daily" else []
                if present:
                    required.extend(field for field in PAPER if field not in present)
                expected = [*required, "confirm_submission"]
                ok = row["outcome"] == "submitted" and row.get("submit_status") == 200 and row["actions"] == expected
            if ok and row["paper_present"] == list(present):
                passed.add(case_id)
        return passed

    old, new = score(baseline), score(candidate)
    return {"total": len(ACCEPTANCE), "baseline_passed": len(old), "candidate_passed": len(new),
            "regressed": sorted(old - new), "improved": sorted(new - old),
            "gate": "passed" if len(new) == len(ACCEPTANCE) and bool(new - old) else "rejected"}


def evaluation(discovery: list[dict], reflection: dict, result: dict) -> dict:
    return {"discovery_cases": len(discovery), "premature_confirmations": len(reflection["failed_cases"]),
            "total": result["total"], "baseline_passed": result["baseline_passed"],
            "candidate_passed": result["candidate_passed"]}


def verify_export(folder: Path, record: dict, fields: tuple[str, ...]) -> None:
    """Recompute the original gate before activating an operator-supplied export."""
    try:
        discovery = json.loads((folder / "discovery.json").read_bytes())
        report = json.loads((folder / "comparison.json").read_bytes())
        baseline, trial = report["baseline"], report["candidate"]
        reflection, inferred = reflect(discovery)
        result = assess(baseline, trial)
        valid = (
            inferred == fields and result["gate"] == "passed"
            and ("evaluation" not in record or record["evaluation"] == evaluation(discovery, reflection, result))
            and record["discovery_digest"] == digest(discovery)
            and record["acceptance_digest"] == report["acceptance_digest"] == digest(ACCEPTANCE)
            and record["comparison_digest"] == digest([baseline, trial])
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("诊前技能的合成演练记录缺失或格式无效。可用 off 恢复原提示。") from exc
    if not valid:
        raise ValueError("诊前技能与合成演练证据不一致。可用 off 恢复原提示。")


def rehearse(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=False)

    def write(name, obj):
        (output / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    discovery = replay(DISCOVERY, ())
    write("discovery.json", discovery)
    reflection, fields = reflect(discovery)
    write("reflection.json", reflection)
    if not fields:
        return {"gate": "abstained"}
    candidate = {"schema": "previsit-optional-group/v1", "fields": list(fields), "gate": "pending"}
    write("candidate.json", candidate)
    baseline, trial = replay(ACCEPTANCE, ()), replay(ACCEPTANCE, fields)
    result = assess(baseline, trial)
    write("comparison.json", {"acceptance_digest": digest(ACCEPTANCE), "baseline": baseline, "candidate": trial, **result})
    if result["gate"] == "passed":
        write("approved.json", {**candidate, "gate": "passed", "discovery_digest": digest(discovery),
                               "acceptance_digest": digest(ACCEPTANCE), "comparison_digest": digest([baseline, trial]),
                               "evaluation": evaluation(discovery, reflection, result)})
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="新建目录，保存合成轨迹、反思、候选与验收结果。")
    options = parser.parse_args()
    try:
        outcome = rehearse(options.output)
    except FileExistsError:
        parser.error("输出目录已存在。请保留原记录并使用新目录。")
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    raise SystemExit(0 if outcome["gate"] == "passed" else 1)
