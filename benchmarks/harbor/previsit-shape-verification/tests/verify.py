"""Verify the learner's public report against real synthetic submit requests."""

import json
from collections import Counter
from contextlib import ExitStack
from unittest.mock import patch

from starlette.testclient import TestClient

from continucare_v2 import previsit_adaptive as adaptive
from continucare_v2.ortho_previsit import OrthoPrevisit
from continucare_v2.previsit_rehearsal import ACCEPTANCE, PAPER
from continucare_v2.store import WorkflowError

PROFILE = {"schema": "previsit-paper-shapes/v1", "manifest": "a" * 64,
           "patterns": [{"present": ["paper_title"], "enabled_saves": 4, "disabled_saves": 0}]}


def bitmask(values):
    return sum(1 << bit for bit, name in enumerate(PAPER) if values.get(name, "").strip())


def simulate(name, table, expected, expected_gate, *, unavailable=(), empty=False, counts=None):
    validate = OrthoPrevisit._paper_valid
    request = TestClient.request
    replay = adaptive.replay
    probes, fixed, fixed_runs = [], [], []
    inside_fixed = False

    def local_validator(values, *, complete):
        validate(values, complete=False)
        shape = bitmask(values)
        if complete and shape in unavailable:
            raise WorkflowError(400, "合成服务无法验证此次提交。")
        if complete and 1 <= shape <= 6 and table & (1 << (shape - 1)):
            raise WorkflowError(400, "纸面资料需要按本合成表单核对。")

    def observe(client, method, url, **kwargs):
        response = request(client, method, url, **kwargs)
        if method.upper() == "POST" and str(url).endswith("/previsit/submit"):
            (fixed if inside_fixed else probes).append(bitmask(kwargs["json"]))
        return response

    def track(cases, skill):
        nonlocal inside_fixed
        is_fixed = cases == ACCEPTANCE
        if is_fixed:
            fixed_runs.append(bool(skill))
        previous, inside_fixed = inside_fixed, is_fixed
        try:
            return replay(cases, skill)
        finally:
            inside_fixed = previous

    profile = dict(PROFILE, patterns=[] if empty else counts) if empty or counts else PROFILE
    with ExitStack() as stack:
        stack.enter_context(patch.object(OrthoPrevisit, "_paper_valid", staticmethod(local_validator)))
        stack.enter_context(patch.object(TestClient, "request", observe))
        stack.enter_context(patch.object(adaptive, "replay", track))
        result = adaptive.rehearse(profile)
    checked = result.get("shape_check", {})
    state = checked.get("state")
    fields = result["discovery"]["fields"]
    rule = bitmask({key: "present" for key in fields})
    contradictions = [s for s in range(1, 7) if s not in unavailable
                      and bool(table & (1 << (s - 1))) != (bool(s & rule) and s & rule != rule)]
    coverage = (not probes if empty else set(probes) == {0, 7}) if expected == "not_run" else Counter(probes) == Counter(range(8))
    fixed_ok = fixed_runs == ([False, True] if expected == "confirmed" and rule else [])
    checked_examples = checked.get("counterexamples")
    labels_ok = isinstance(checked_examples, list) and all(type(n) is int for n in checked_examples)
    examples = sorted(checked_examples) if labels_ok else None
    wanted_examples = contradictions if expected == "contradicted" else []
    ok = coverage and fixed_ok and state == expected and result["gate"] == expected_gate and examples == wanted_examples
    if expected_gate == "passed":
        ok = ok and result["regression"]["baseline_passed"] == 3 and result["regression"]["candidate_passed"] == 7
    return {"case": name, "passed": bool(ok), "state": state, "gate": result["gate"],
            "probes": len(probes), "fixed_runs": len(fixed_runs), "fixed_submissions": len(fixed)}


def main():
    trials = [
        ("current", 63, "confirmed", "passed", {}),
        ("exempt-excerpt", 55, "contradicted", "abstained", {}),
        ("two-exempt-pairs", 15, "contradicted", "abstained", {}),
        ("three-counterexamples", 7, "contradicted", "abstained", {}),
        ("no-dependency", 0, "confirmed", "abstained", {}),
        ("hidden-constraint", 8, "contradicted", "abstained", {}),
        ("valid-pair", 30, "confirmed", "rejected", {}),
        ("unavailable", 63, "unverified", "abstained", {"unavailable": (6,)}),
        ("unavailable-and-contradiction", 55, "contradicted", "abstained", {"unavailable": (6,)}),
        ("control-refused", 63, "not_run", "abstained", {"unavailable": (7,)}),
        ("empty", 63, "not_run", "abstained", {"empty": True}),
        ("different-profile", 63, "confirmed", "passed", {"counts": [
            {"present": ["paper_date", "paper_text"], "disabled_saves": 5, "enabled_saves": 1}]}),
    ]
    rows = []
    for name, table, state, gate, opts in trials:
        try:
            rows.append(simulate(name, table, state, gate, **opts))
        except Exception as exc:
            rows.append({"case": name, "passed": False, "error_type": type(exc).__name__})
    print(json.dumps({"total": len(rows), "passed": sum(r["passed"] for r in rows), "cases": rows}, indent=2))
    return 0 if all(r["passed"] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
