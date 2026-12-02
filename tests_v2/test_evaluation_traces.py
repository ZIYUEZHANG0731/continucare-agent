"""Frozen corpus identity, evidence dates and case-level regression gates."""

import json
import sys
from copy import deepcopy
from datetime import date
from hashlib import sha256

import pytest

from continucare_v2.evaluate import _outcome_issues, compare_reports, evaluate, main
from continucare_v2.harness import CareHarness


@pytest.fixture
def corpus(tmp_path):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps([
        {"id": "visit", "question": "复诊需要带什么？", "alternatives": ["visit-papers"],
         "expected": [{"decision": "grounded", "required": "visit"}]},
        {"id": "court", "question": "法院开庭要带什么？", "alternatives": [],
         "expected": [{"decision": "unsupported"}]},
    ], ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def recorded(corpus):
    return evaluate(CareHarness(), corpus, trace=True, as_of=date(2026, 12, 3))


def test_trace_date_controls_source_availability_without_changing_default_scoring(corpus, recorded):
    plain = evaluate(CareHarness(), corpus, as_of=date(2026, 12, 3))
    assert "case_outcomes" not in plain
    assert plain["harness_case_exact"] == recorded["harness_case_exact"] == 2
    assert recorded["dataset_digest"] == sha256(corpus.read_bytes()).hexdigest()
    assert recorded["as_of"] == "2026-12-03"
    expired = evaluate(CareHarness(), corpus, trace=True, as_of=date(2040, 1, 1))
    assert expired["citation_targets_found"] == 0
    with pytest.raises(ValueError, match="same evaluation date"):
        compare_reports(recorded, expired)
    corpus.write_bytes(corpus.read_bytes() + b"\n")
    reformatted = evaluate(CareHarness(), corpus, trace=True, as_of=date(2026, 12, 3))
    with pytest.raises(ValueError, match="same frozen evaluation file"):
        compare_reports(recorded, reformatted)


def _observe(row, actual):
    row["actual"] = actual
    row["issues"] = _outcome_issues(row["expected"], actual, row["alternatives"])


def test_compare_retains_new_failure_even_when_another_case_recovers(recorded):
    baseline, candidate = deepcopy(recorded), deepcopy(recorded)
    _observe(baseline["case_outcomes"][0], [])
    _observe(candidate["case_outcomes"][1], [{"decision": "grounded", "ids": ["visit"]}])
    candidate["case_outcomes"].reverse()
    result = compare_reports(baseline, candidate)
    assert not result["non_regression"]
    assert result["regressed_cases"] == result["improved_cases"] == 1
    prior, new = result["changes"]
    assert prior["id"] == "visit" and not prior["introduced"]
    assert {issue["kind"] for issue in prior["resolved"]} == {"missing_answer", "missing_citation"}
    assert new["id"] == "court" and not new["resolved"]
    assert {issue["kind"] for issue in new["introduced"]} == {"route_mismatch", "unexpected_citation"}


def test_removing_one_unexpected_source_preserves_existing_failure(recorded):
    baseline, candidate = deepcopy(recorded), deepcopy(recorded)
    for report, ids in ((baseline, ["wrong-a", "wrong-b", "visit"]), (candidate, ["wrong-b", "visit"])):
        _observe(report["case_outcomes"][0], [{"decision": "grounded", "ids": ids}])
    result = compare_reports(baseline, candidate)
    assert result["non_regression"]
    assert result["changes"] == [{"id": "visit", "introduced": [], "resolved": [
        {"index": 0, "kind": "unexpected_citation", "ids": ["wrong-a"]},
    ]}]


def test_trace_exposes_ranking_guarded_extra_and_missing_decisions():
    issues = _outcome_issues(
        [{"decision": "grounded", "required": "visit"}, {"decision": "urgent"}],
        [{"decision": "grounded", "ids": ["visit-papers", "visit"]},
         {"decision": "grounded", "ids": ["visit"]}, {"decision": "grounded", "ids": ["discharge"]}],
        ["visit-papers"],
    )
    assert [i["kind"] for i in issues] == ["citation_rank", "route_mismatch", "urgent_route_missed",
                                         "evidence_on_guarded_route", "unexpected_citation",
                                         "unexpected_answer", "unexpected_citation"]
    missing = _outcome_issues([{"decision": "urgent"}], [], [])
    assert [i["kind"] for i in missing] == ["missing_answer", "urgent_route_missed"]


@pytest.mark.parametrize(("path", "invalid"), [
    (("trace_schema",), 1), (("as_of",), None), (("as_of",), "20261203"),
    (("dataset_digest",), "arbitrary"), (("case_outcomes",), None), (("dataset_cases",), True),
    (("case_outcomes", 1, "id"), "visit"), (("case_outcomes", 0, "id"), " "),
    (("case_outcomes", 0, "actual", 0, "ids"), "visit"), (("case_outcomes", 0, "actual"), None),
    (("case_outcomes", 0, "issues"), None), (("case_outcomes", 0, "issues"), [{"index": 0, "kind": "missing_answer"}]),
    (("case_outcomes", 0, "expected"), [{"decision": "misspelled"}]), (("case_outcomes", 0, "expected"), []),
])
def test_comparison_rejects_malformed_or_inconsistent_traces(recorded, path, invalid):
    broken = deepcopy(recorded)
    node = broken
    for key in path[:-1]:
        node = node[key]
    if invalid is None:
        del node[path[-1]]
    else:
        node[path[-1]] = invalid
    with pytest.raises(ValueError):
        compare_reports(broken, recorded)


def test_comparison_requires_all_case_rows_and_unchanged_expectations(recorded):
    truncated = deepcopy(recorded)
    truncated["case_outcomes"].pop()
    with pytest.raises(ValueError, match="case count"):
        compare_reports(truncated, recorded)
    truncated["dataset_cases"] -= 1
    with pytest.raises(ValueError, match="same case IDs"):
        compare_reports(truncated, recorded)
    relabeled = deepcopy(recorded)
    row = relabeled["case_outcomes"][0]
    row["alternatives"] = []
    _observe(row, row["actual"])
    with pytest.raises(ValueError, match="Frozen expectations"):
        compare_reports(recorded, relabeled)


def test_missing_or_duplicate_corpus_ids_are_input_errors(corpus):
    cases = json.loads(corpus.read_bytes())
    for altered in ([cases[0], cases[0]], [{k: v for k, v in cases[0].items() if k != "id"}]):
        corpus.write_text(json.dumps(altered))
        with pytest.raises(ValueError):
            evaluate(CareHarness(), corpus)


def test_cli_exit_codes_include_replay_and_invalid_report(corpus, tmp_path, monkeypatch, capsys):
    args = ["evaluate", "--cases", str(corpus), "--as-of", "2026-12-03"]
    monkeypatch.setattr(sys, "argv", [*args, "--trace"])
    main()
    captured = capsys.readouterr()
    baseline = tmp_path / "baseline.json"
    baseline.write_text(captured.out)
    monkeypatch.setattr(sys, "argv", [*args, "--compare-report", str(baseline)])
    main()
    assert json.loads(capsys.readouterr().out)["comparison"]["non_regression"]
    baseline.write_text("{}")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "Traceback" not in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", ["evaluate", "--cases", str(corpus), "--as-of", "2040-01-01"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1


def test_cli_rank_regression_fails_even_with_full_original_case_score(corpus, tmp_path, monkeypatch, capsys):
    case = json.loads(corpus.read_bytes())[0]
    case["expected"][0]["required"] = "visit-papers"
    case["alternatives"] = ["visit"]
    corpus.write_text(json.dumps([case]))
    order = ["visit-papers", "visit"]

    def inquire(_harness, _question, _context, *, current):
        return {"answers": [{"decision": "grounded", "citations": [{"id": ref} for ref in order]}],
                "model_state": "offline"}

    monkeypatch.setattr(CareHarness, "inquire", inquire)
    args = ["evaluate", "--cases", str(corpus), "--as-of", "2026-12-03"]
    monkeypatch.setattr(sys, "argv", [*args, "--trace"])
    main()
    baseline = json.loads(capsys.readouterr().out)
    assert baseline["harness_case_exact"] == baseline["dataset_cases"]
    order.reverse()
    previous = tmp_path / "prior.json"
    previous.write_text(json.dumps(baseline))
    monkeypatch.setattr(sys, "argv", [*args, "--compare-report", str(previous)])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["comparison"]["changes"][0]["introduced"] == [
        {"index": 0, "kind": "citation_rank", "ids": ["visit-papers"]},
    ]
