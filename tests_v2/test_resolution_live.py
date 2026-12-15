import json
import sys

import pytest
from test_handoff_review import stub_api

from benchmarks.hospital.resolution_live import CASES, MeteredReviewer, main, run
from continucare_v2.alignment import CompatibleFocus
from continucare_v2.answer_resolution import REVIEW


def test_offline_manual_lookups_are_not_model_choices(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["resolution_live", "--offline"])
    assert main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "offline" and report["manual_lookups"] == report["correct"] == 6
    assert report["model_calls"] == {"sent": 0, "valid": 0, "correct": None, "input_rejected": 0}
    assert all(row["review_mode"] == "local" and row["decision"] is None for row in report["results"])
    assert [row["status"] for row in report["results"]] == [
        "supported", "supported", "unsupported", "unsupported", "uncertain", "uncertain",
    ]
    assert [row["case"] for row in report["results"] if row["feedback_offered"]] == ["bring", "waive"]


@pytest.mark.parametrize("method", ["correct", "masked", "extra_field", "unavailable"])
def test_signed_reply_review_over_http(method):
    requests = []

    def service(_command, _path, payload, _headers):
        messages = payload["messages"]
        requests.append((messages[0]["content"], json.loads(messages[1]["content"])))
        if method == "unavailable":
            return 503, {}
        case = CASES[len(requests) - 1]
        reply = {"decision": case.expected}
        if method == "masked" and case.name == "receipt":
            reply["decision"] = "supported"
        if method == "extra_field" and case.name == "partial":
            reply["text"] = "UNEXPECTED-OUTPUT"
        return 200, {"choices": [{"message": {"content": json.dumps(reply)}}]}

    with stub_api(service) as address:
        report = run(CompatibleFocus(address, "synthetic"))
    assert requests == [(REVIEW, case.observations()) for case in CASES]
    assert report["mode"] == "live" and report["manual_lookups"] == report["model_calls"]["sent"] == len(CASES)
    assert report["acceptance"]["passed"] == (method == "correct")
    assert "UNEXPECTED-OUTPUT" not in json.dumps(report)
    if method == "unavailable":
        assert report["fallback"] == len(CASES) and report["model_calls"]["valid"] == 0
        assert all(not row["feedback_offered"] for row in report["results"])
    elif method == "extra_field":
        assert report["fallback"] == 1 and report["model_calls"]["valid"] == len(CASES) - 1
        assert report["correct"] == len(CASES) and report["acceptance"]["missing"] == ["reviewer"]
    else:
        assert report["correct"] == report["model_calls"]["valid"] == len(CASES)
        assert report["model_calls"]["correct"] == len(CASES) - int(method == "masked")
        if method == "masked":
            receipt = next(row for row in report["results"] if row["case"] == "receipt")
            assert receipt["decision"] == "supported" and receipt["status"] == "unsupported"
            assert report["acceptance"]["missing"] == ["reviewer"]


def test_reviewer_rejects_unknown_or_replayed_inputs_before_sending():
    class Invalid:
        calls = 0

        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            self.calls += 1
            return {"decision": "unsure"}

    model = Invalid()
    meter = MeteredReviewer(model)
    meter.case = CASES[0]
    data = meter.case.observations()
    for prompt, value in [(REVIEW + " extra", data), (REVIEW, data | {"text": "unexpected"}),
                          (REVIEW, data | {"requested": ["unexpected"]}),
                          (REVIEW, data | {"records": [{"signals": ["unexpected"], "topics": []}]})]:
        with pytest.raises(ValueError, match="request"):
            meter.complete_json(prompt, value, timeout=1)
    assert not model.calls
    with pytest.raises(ValueError, match="decision"):
        meter.complete_json(REVIEW, data, timeout=1)
    with pytest.raises(ValueError, match="request"):
        meter.complete_json(REVIEW, data, timeout=1)
    assert model.calls == 1 and not meter.decisions
