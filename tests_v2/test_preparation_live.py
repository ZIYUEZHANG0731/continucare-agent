import json

import pytest
from test_handoff_review import stub_api

from benchmarks.hospital.preparation_live import run
from continucare_v2.alignment import CompatibleFocus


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
        assert not report["pairs"] and report["acceptance"]["missing"] == ["insufficient_training"]
    else:
        assert len(report["training"]) == 3 and all(t["manual"] and not t["first"] for t in report["training"])
        assert [pair["order"][0] for pair in report["pairs"]] == ["original", "approved"] * 3
        assert report["counterexample"]["empty"] and report["counterexample"]["paused"]
        assert report["paired_gains"] == (6 if method == "required" else 0)
        assert bool(report["fallback"]) == (method == "fallback")
