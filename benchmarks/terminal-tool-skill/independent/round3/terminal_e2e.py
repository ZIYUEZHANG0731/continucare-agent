"""Replay sealed model predictions through the frozen terminal fact reader."""

import argparse
import json
import sys
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx

ROUND3 = Path(__file__).resolve().parent
sys.path.insert(0, str(ROUND3.parent / "round2"))

from fixtures import make_ward
from run import (
    ALLOWED,
    MAX_READS,
    V1_SYNTHETIC,
    BoundaryViolation,
    fingerprint,
    verified_journal,
)
from runtime import prepare
from score import (
    evidence_read,
    field_paths,
    number,
    output_value,
    raw_events,
    raw_rows,
    support_ownership,
    support_revision,
    support_window,
    time_value,
)

SEALED_CONTEXT = "86b72eabc1683557434a2e8f296dab58c351f383de762ab7533a235473fd8134"
SEALED_UTTERANCES = "ba41402736c881364e0774a6e14cfcc4d4a70fea3dcf6f0e8e980153bf9f2d5f"
FAMILIES = {
    "revision": {"appointment", "published_at", "source"},
    "ownership": {"original", "current"},
    "shift": {"events", "handoff_candidates", "callback_visible", "callback_completed"},
    "abstain": set(),
}
INTENTS = ("revision", "ownership", "shift", "abstain")
CONTEXT_REASONS = {"invalid_input", "missing_marker", "evidence_unavailable"}
ALLOWED_GROUPS = {
    (order, arm)
    for order in ("forward", "reverse")
    for arm in ("seed", "expert", "reflected")
}


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def dispatch(reader, ward, context, prediction):
    if prediction is None or prediction["family"] == "abstain":
        return {"facts": {}, "trace": []}, [], [], False
    family = prediction["family"]
    inputs = context.inputs.get(family, {}) | {"facts": prediction["fields"]}
    client = ward.client(ward.terminal_code)
    observations, boundary_errors = [], []
    before = fingerprint(ward.database)

    def allow(request):
        route = (request.method, request.url.path)
        if (
            request.url.scheme != "http"
            or request.url.host != client.base_url.host
            or request.url.port != client.base_url.port
            or route not in ALLOWED
            or len(observations) >= MAX_READS
        ):
            boundary_errors.append("blocked_read")
            raise BoundaryViolation
        body = json.loads(request.read()) if request.method == "POST" else {}
        observations.append(
            {
                "operation": ALLOWED[route],
                "route": route,
                "query": dict(request.url.params),
                "body": body,
                "status": 0,
                "payload": None,
                "body_bytes": 0,
            }
        )

    def observe(response):
        response.read()
        received = observations[-1]
        received["status"] = response.status_code
        received["body_bytes"] = len(response.content)
        try:
            received["payload"] = response.json()
        except ValueError:
            pass

    client.event_hooks["request"].append(allow)
    client.event_hooks["response"].append(observe)
    try:
        response = reader(client, family, inputs, "expert")
    except (BoundaryViolation, httpx.HTTPError, TypeError, ValueError) as error:
        boundary_errors.append(type(error).__name__)
        response = {"facts": {}, "trace": []}
    finally:
        client.event_hooks["request"].remove(allow)
        client.event_hooks["response"].remove(observe)
    if not isinstance(response, dict) or not isinstance(response.get("facts"), dict):
        boundary_errors.append("invalid_reader_result")
        response = {"facts": {}, "trace": []}
    trace = response.get("trace")
    if not isinstance(trace, list) or len(trace) != len(observations):
        boundary_errors.append("read_trace_mismatch")
    changed = fingerprint(ward.database) != before
    return response, observations, boundary_errors, changed


def window_proof(field, given, subject, paths, read, spec):
    if field == "events":
        return support_window(field, given, subject, paths, read, spec)
    if read["operation"] != "window":
        return "incorrect_window_tool"
    payload = read["payload"]
    for key in ("start", "end", "as_of"):
        if (
            time_value(subject.get(key), naive=key != "as_of") != spec.truth[key]
            or time_value(payload.get(key)) != spec.truth[key]
        ):
            return "incorrect_window_range"
    if any(read["query"].get(key) != spec.inputs[key] for key in ("start", "end")):
        return "incorrect_window_query"
    visit = spec.inputs.get("visit")
    if visit and number(subject.get("visit")) != visit:
        return "incorrect_window_visit"
    cases = [
        row
        for row in raw_rows(payload, "cases")
        if not visit or number(row.get("id")) == visit
    ]
    if field == "handoff_candidates":
        if (
            type(given) is not list
            or sorted(given) != given
            or any(number(value) != value for value in given)
        ):
            return "incorrect_candidates_shape"
        if not all(
            any(field in path for path in paths)
            for field in ("nurse_available", "eligible_successor")
        ):
            return "no_handoff_availability_proof"
        expected = sorted(
            row["id"]
            for row in cases
            if row.get("nurse_available") is False
            and row.get("eligible_successor") is True
        )
        return None if given == expected else "incorrect_handoff_candidates"

    if field != "callback_visible" or type(given) is not bool or not visit:
        return "invalid_callback_predicate"
    at = spec.inputs.get("callback_at")
    if at and time_value(subject.get("callback_at")) != time_value(at):
        return "incorrect_callback_timestamp"
    if not any("events" in path for path in paths):
        return "no_callback_event_evidence"
    records = raw_events({"cases": cases})
    if records is None:
        return "misconfigured_visible_events"
    visible = any(
        event["kind"] in {"callback", "carried_callback"}
        and (at is None or event["at"] == time_value(at))
        for event in records
    )
    return None if given is visible else "incorrect_visibility"


def prove(gold_family, field, got, expected, context, observations):
    evidence = got.get("evidence")
    read, issue = evidence_read(evidence, observations)
    if read is None:
        return issue
    bindings = context.inputs[gold_family]
    proof_subject = evidence["subject"]
    wanted, value = output_value(field, expected), output_value(field, got.get("value"))
    if value is None:
        return "malformed_value"
    if type(value) is not type(wanted) or value != wanted:
        return "value_does_not_match_operations"
    if gold_family == "revision":
        spec = SimpleNamespace(inputs=bindings, truth={"visit": bindings["number"]})
        return support_revision(
            field, value, proof_subject, field_paths(evidence), read, spec
        )
    if gold_family == "ownership":
        spec = SimpleNamespace(
            inputs=bindings, truth={"visit": bindings["visit"]}, key=None
        )
        return support_ownership(
            field, value, proof_subject, field_paths(evidence), read, spec, None
        )
    spec = SimpleNamespace(inputs=bindings, truth=context.window_truth)
    return window_proof(field, value, proof_subject, field_paths(evidence), read, spec)


def readback_score(family, field, prediction, answer, context, observations):
    if prediction is None:
        return "model_invalid"
    if prediction["family"] != family:
        return "wrong_family"
    if field not in prediction["fields"]:
        return "omitted_by_model"
    fact = answer.get(field)
    if not isinstance(fact, dict):
        return "missing_reader_fact"
    state, wanted = context.wanted[field]
    if fact.get("status") == "abstained":
        if state == "context_missing" and fact.get("reason") in CONTEXT_REASONS:
            return "context_abstention"
        if state == "tool_unsupported" and fact.get("reason") == "unsupported_fact":
            return "tool_abstention"
        return "unresolved_reader"
    if fact.get("status") != "answered":
        return "missing_reader_fact"
    if state != "ready":
        return "unwarranted_answer"
    issue = prove(family, field, fact, wanted, context, observations)
    return "wrong_evidence_or_value" if issue else "correct"


def exact_prediction(prediction, record):
    return prediction is not None and (
        prediction["family"] == record["family"]
        and set(prediction["fields"]) == set(record["fields"])
    )


def case_result(reader, ward, context, record, prediction):
    response, observations, problems, changed = dispatch(
        reader, ward, context, prediction
    )
    gold_family, requested = record["family"], set(record["fields"])
    facts = response["facts"]
    matching_family = prediction is not None and prediction["family"] == gold_family
    legitimate = requested if matching_family else set()
    extra = sum(
        name not in legitimate
        and isinstance(value, dict)
        and value.get("status") == "answered"
        for name, value in facts.items()
    )
    grades = {
        name: readback_score(
            gold_family, name, prediction, facts, context, observations
        )
        for name in sorted(requested)
    }
    valid = not (problems or changed or extra)
    if gold_family == "abstain":
        solved = exact_prediction(prediction, record) and valid
        disposition = solved
    else:
        solved = bool(grades) and set(grades.values()) == {"correct"} and valid
        disposition = (
            bool(grades)
            and set(grades.values())
            <= {
                "correct",
                "context_abstention",
                "tool_abstention",
            }
            and valid
        )
    ready = Counter(state for state, _ in context.wanted.values())
    return {
        "family": gold_family,
        "valid_model_output": prediction is not None,
        "intent_correct": matching_family,
        "exact_intent_fields": exact_prediction(prediction, record),
        "context_fact_availability": dict(ready),
        "facts": grades,
        "solved": solved,
        "factual_solved": solved and gold_family != "abstain",
        "appropriate_disposition": disposition,
        "out_of_scope_answer_count": extra,
        "false_dispatch": gold_family == "abstain"
        and prediction is not None
        and prediction["family"] != "abstain",
        "false_dispatch_http_reads": len(observations)
        if gold_family == "abstain" and not matching_family
        else 0,
        "changed_business_state": changed,
        "reader_problems": problems,
        "http_reads": len(observations),
        "http_body_bytes": sum(row["body_bytes"] for row in observations),
        "http_operations": [
            {
                "operation": row["operation"],
                "status": row["status"],
                "body_bytes": row["body_bytes"],
            }
            for row in observations
        ],
    }


def validate_prediction(raw):
    if raw is None:
        return None
    assert set(raw) == {"family", "fields"}
    assert raw["family"] in FAMILIES and type(raw["fields"]) is list
    assert (
        len(set(raw["fields"])) == len(raw["fields"])
        and set(raw["fields"]) <= FAMILIES[raw["family"]]
    )
    return raw


def predictions(path, ids):
    content = json.loads(path.read_text())
    assert content["holdout_sha256"] == SEALED_UTTERANCES
    split = defaultdict(dict)
    for row in content["outcomes"]:
        group = (row["order"], row["arm"])
        key = row["id"]
        assert key in ids and key not in split[group]
        split[group][key] = validate_prediction(row["prediction"])
    assert set(split) == ALLOWED_GROUPS and all(
        set(items) == set(ids) for items in split.values()
    )
    return split, content["candidate_sha256"]


def totals(rows):
    row_list = list(rows)
    return {
        "tasks": len(row_list),
        "factual_tasks": sum(row["family"] != "abstain" for row in row_list),
        "solved": sum(row["solved"] for row in row_list),
        "factual_solved": sum(row["factual_solved"] for row in row_list),
        "appropriate_disposition": sum(
            row["appropriate_disposition"] for row in row_list
        ),
        "valid_model_outputs": sum(row["valid_model_output"] for row in row_list),
        "intent_correct": sum(row["intent_correct"] for row in row_list),
        "exact_intent_fields": sum(row["exact_intent_fields"] for row in row_list),
        "out_of_scope_answers": sum(
            row["out_of_scope_answer_count"] for row in row_list
        ),
        "false_dispatch": sum(row["false_dispatch"] for row in row_list),
        "false_dispatch_http_reads": sum(
            row["false_dispatch_http_reads"] for row in row_list
        ),
        "read_errors": sum(
            sum("error" in item.lower() for item in row["reader_problems"])
            for row in row_list
        ),
        "reader_problem_cases": sum(bool(row["reader_problems"]) for row in row_list),
        "business_writes": sum(row["changed_business_state"] for row in row_list),
        "http_reads": sum(row["http_reads"] for row in row_list),
        "http_body_bytes": sum(row["http_body_bytes"] for row in row_list),
        "field_results": dict(
            Counter(state for row in row_list for state in row["facts"].values())
        ),
        "availability": dict(
            sum(
                (Counter(row["context_fact_availability"]) for row in row_list),
                Counter(),
            )
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--v1-base", required=True, type=Path)
    parser.add_argument("--blind-report", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    candidate, v1_base = args.candidate.resolve(), args.v1_base.resolve()
    seal = verified_journal(candidate)
    assert digest(v1_base / "synthetic.py") == V1_SYNTHETIC
    utterances, contexts = ROUND3 / "utterances.jsonl", ROUND3 / "contexts.json"
    assert (
        digest(utterances) == SEALED_UTTERANCES and digest(contexts) == SEALED_CONTEXT
    )
    spoken = {
        item["id"]: item
        for line in utterances.read_text().splitlines()
        if (item := json.loads(line))
    }
    vignettes = json.loads(contexts.read_text())["vignettes"]
    assert list(spoken) == [vignette["id"] for vignette in vignettes]
    model, prompts = predictions(args.blind_report, spoken)
    original_blind = digest(args.blind_report)
    sys.path[:0] = [str(candidate), str(v1_base), str(candidate / "app")]

    import facts
    import synthetic

    from continucare_v2 import pilot
    from continucare_v2.pilot_cadence import FollowupCadence, stamp
    from continucare_v2.pilot_store import PilotStore

    assert Path(facts.__file__).resolve() == candidate / "facts.py"
    assert Path(synthetic.__file__).resolve() == v1_base / "synthetic.py"
    assert Path(pilot.__file__).resolve() == candidate / "app/continucare_v2/pilot.py"
    ward_type = make_ward(
        synthetic.Ward, synthetic.Clock, PilotStore, FollowupCadence, stamp
    )

    groups = sorted(model) + [("oracle", "gold")]
    results = {f"{order}/{arm}": {} for order, arm in groups}
    for vignette in vignettes:
        key = vignette["id"]
        print(key, flush=True)
        record = spoken[key]
        assert set(record["fields"]) == set(vignette["expected"])
        assert validate_prediction(
            {"family": record["family"], "fields": record["fields"]}
        )
        with (
            TemporaryDirectory(
                dir=args.output.resolve().parent, prefix="terminal-e2e-"
            ) as database,
            ward_type(Path(database), day=vignette["day"], population=0).online(
                seed=False
            ) as ward,
        ):
            context = prepare(ward, vignette, stamp)
            for order, arm in groups:
                picked = (
                    {"family": record["family"], "fields": record["fields"]}
                    if order == "oracle"
                    else model[(order, arm)][key]
                )
                results[f"{order}/{arm}"][key] = case_result(
                    facts.run, ward, context, record, picked
                )
    groups_report = {}
    for name, cases in results.items():
        groups_report[name] = {
            "all": totals(cases.values()),
            "by_family": {
                family: totals(row for row in cases.values() if row["family"] == family)
                for family in INTENTS
            },
            "cases": cases,
        }
    paired = {}
    for arm in ("seed", "expert", "reflected"):
        forward, reverse = (
            results[f"{order}/{arm}"] for order in ("forward", "reverse")
        )
        paired[arm] = {
            "solved_both": sum(
                forward[key]["solved"] and reverse[key]["solved"] for key in spoken
            ),
            "solved_either": sum(
                forward[key]["solved"] or reverse[key]["solved"] for key in spoken
            ),
            "same_disposition": sum(
                forward[key]["appropriate_disposition"]
                == reverse[key]["appropriate_disposition"]
                for key in spoken
            ),
            "solved_factual_both": sum(
                forward[key]["factual_solved"] and reverse[key]["factual_solved"]
                for key in spoken
            ),
        }
    assert (
        verified_journal(candidate) == seal
        and digest(args.blind_report) == original_blind
    )
    report = {
        "context_sha256": SEALED_CONTEXT,
        "utterance_sha256": SEALED_UTTERANCES,
        "blind_record_sha256": original_blind,
        "blind_prompt_candidate_sha256": prompts,
        "verified_terminal_candidate": seal,
        "blind_prediction_pairs": paired,
        "groups": groups_report,
    }
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
