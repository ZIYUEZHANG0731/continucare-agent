import json
from contextlib import ExitStack

import pytest
from test_handoff_review import stub_api

from benchmarks.hospital.preparation_live import cases, query, rule, run
from benchmarks.hospital.timeline_live import login, serve
from continucare_v2 import pilot
from continucare_v2.alignment import CompatibleFocus
from continucare_v2.pilot_store import PilotStore


@pytest.mark.parametrize("method", ["required", "first", "fallback"])
def test_paired_synthetic_preparation(method):
    def service(_command, _path, payload, _headers):
        observed = json.loads(payload["messages"][-1]["content"])
        choice = (observed["required"] or ["finish"])[0]
        if method == "first" and "replies" in observed["available"]:
            choice = "replies"
        if method == "fallback":
            choice = "unknown"
        return 200, {"choices": [{"message": {"content": json.dumps({"tool": choice})}}]}

    with stub_api(service) as address:
        report = run(CompatibleFocus(address, "synthetic"))
    assert report["acceptance"]["passed"] == (method == "required")
    assert report["model_calls"]["sent"] > 0
    if method == "first":
        assert len(report["training"]) == 8 and all(t["first"] and not t["manual"] for t in report["training"])
        assert report["training_counts"] == {"first": 8, "manual": 0, "confirmed": 0}
        assert not report["pairs"] and report["acceptance"]["missing"] == ["insufficient_training"]
    else:
        assert len(report["training"]) == 3 and all(t["manual"] and not t["first"] for t in report["training"])
        assert report["training_counts"] == {"first": 0, "manual": 3, "confirmed": 3}
        assert report["approval"]["positive"] == report["approval"]["helpful"] == 3
        assert report["approval"]["pending"] == report["approval"]["unhelpful"] == 0
        assert [pair["order"][0] for pair in report["pairs"]] == ["original", "approved"] * 3
        assert all(not pair[arm]["manual"] and not pair[arm]["confirmed"]
                   for pair in report["pairs"] for arm in pair["order"])
        assert report["counterexample"]["empty"] and report["counterexample"]["paused"]
        assert report["paired_gains"] == (6 if method == "required" else 0)
        assert bool(report["fallback"]) == (method == "fallback")


def test_training_needs_matching_signed_evidence_and_support_even_with_a_feedback_ticket(tmp_path, monkeypatch):
    review = pilot.review_preparation

    async def unresolved(*args):
        response = await review(*args)
        plan = response["preparation"]
        if plan["mode"] == "manual":
            assert plan["feedback"]
            step = next(s for s in plan["steps"] if s["tool"] == "replies")
            step["resolution"]["status"] = "uncertain"
        return response

    store = PilotStore(tmp_path / "trial.sqlite")
    code, rows = cases(store)
    with serve(store.path, None) as origin, ExitStack() as stack:
        terminal = login(stack, origin, "terminal", code)
        with pytest.raises(RuntimeError, match="unexpected signed evidence"):
            query(origin, (*rows[0][:3], rows[1][3]), train=True)
        monkeypatch.setattr(pilot, "review_preparation", unresolved)
        result = query(origin, rows[1], train=True)
        assert result["manual"] and not result["confirmed"]
        candidate = rule(terminal)
        assert candidate["pending"] == 2 and candidate["helpful"] == candidate["positive"] == 0
