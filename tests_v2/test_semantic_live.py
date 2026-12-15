import json

import pytest

from benchmarks.hospital.semantic_live import (
    CASES,
    INTERPRET,
    RELATION,
    REVIEW,
    Meter,
    run,
)


class SyntheticModel:
    def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
        assert 0 < timeout <= 2.5
        if prompt == INTERPRET:
            words = {word for row in observations["clauses"] for word in row}
            return {"intent": "other" if words & {"procedure", "other_person"} else "requirements"}
        assert prompt == RELATION
        row = observations["replies"][0][0]
        if "unclear" in row["signals"]:
            return {"decision": "uncertain"}
        return {"decision": "supported" if row["topics"] == observations["requested"] else "unsupported"}


def test_swapping_signed_records_changes_the_answer_without_changing_the_question():
    assert len(CASES) == len({c.name for c in CASES}) == 15
    questions = {c.question for c in CASES if c.expected != "other"}
    assert len(questions) == 4
    for question in questions:
        assert {c.expected for c in CASES if c.question == question} == {"supported", "unsupported", "uncertain"}
    report = run(SyntheticModel())
    assert report["first_found"] == report["strict_passed"] == report["materials"] == 12
    assert report["correct"] == 15 and report["acceptance"]["passed"]
    assert report["manual_found"] == report["misrouted"] == report["false_support"] == report["fallback"] == 0
    calls = report["model_calls"]
    assert calls["sent"] == calls["valid"] <= 27 and calls["decision"] == 12
    encoded = json.dumps(report, ensure_ascii=False)
    assert encoded.isascii() and all(c.question not in encoded and c.reply not in encoded for c in CASES)


def test_offline_and_patient_supplements_are_never_strict_passes():
    offline = run()
    assert offline["mode"] == "offline" and offline["model_calls"]["sent"] == 0
    assert offline["strict_passed"] == offline["false_support"] == offline["misrouted"] == 0
    assert offline["first_found"] + offline["manual_found"] >= 6

    class Progress(SyntheticModel):
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            reply = super().complete_json(prompt, observations, timeout=timeout)
            return {"intent": "progress"} if reply.get("intent") == "requirements" else reply

    report = run(Progress())
    assert report["correct"] == 15 and report["manual_found"] == 12
    assert report["strict_passed"] == report["first_found"] == 0
    assert report["acceptance"]["missing"] == ["model"]


def test_raw_overclaim_is_not_credited_when_the_server_corrects_it():
    class AlwaysSupports:
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            return {"intent": "requirements"} if prompt == INTERPRET else {"decision": "supported"}

    report = run(AlwaysSupports())
    assert report["strict_passed"] == 4 and not report["acceptance"]["passed"]
    assert report["model_calls"]["false_support"] == 8 + report["misrouted"]
    assert all(r["correct"] for r in report["results"] if r["expected"] != "other")
    assert report["false_support"] == report["misrouted"]


def test_errors_and_invalid_output_do_not_leak_into_reports_or_pass_as_model_results():
    class Unavailable:
        def complete_json(self, prompt, observations, *, timeout) -> dict[str, object]:
            if prompt == INTERPRET:
                raise TimeoutError("private-error")
            return {"decision": "uncertain", "extra": "private-response"}

    report = run(Unavailable())
    assert report["model_calls"]["valid"] == report["model_calls"]["input_rejected"] == 0
    assert report["manual_found"] >= 6 and report["fallback"] >= 12
    assert not report["strict_passed"] and not report["acceptance"]["passed"]
    assert "private-" not in json.dumps(report)


def test_model_boundary_rejects_unexpected_nested_fields_and_duplicate_calls_before_forwarding():
    meter = Meter(SyntheticModel())
    row = {"topics": ["referral"], "signals": ["bring"]}
    for prompt, data in (
        (INTERPRET, {"documents": [], "clauses": [[CASES[0].question]]}),
        (INTERPRET + "extra", {"documents": [], "clauses": [["carry"]]}),
        (INTERPRET, {"documents": [], "clauses": [["carry"] * 13]}),
        (RELATION, {"document_match": "full", "intent": "requirements", "question": [["carry"]], "requested": ["referral"],
                    "replies": [[{**row, "concepts": [CASES[0].reply]}]]}),
        (REVIEW, {"requested": ["referral"], "records": [{**row, "text": CASES[0].reply}]}),
    ):
        with pytest.raises(ValueError):
            meter.complete_json(prompt, data, timeout=1)
    assert meter.counts == {"input_rejected": 5}
    meter.complete_json(INTERPRET, {"documents": [], "clauses": [["carry"]]}, timeout=1)
    with pytest.raises(ValueError):
        meter.complete_json(INTERPRET, {"documents": [], "clauses": [["carry"]]}, timeout=1)
    assert meter.counts == {"intent": 1, "input_rejected": 6}
