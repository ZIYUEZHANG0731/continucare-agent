"""Execute the sealed second evaluation without consuming the candidate's training fixtures."""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fixtures import RANGE_DAYS, UnavailableFixture, make_ward, prepare
from score import (
    MARKER,
    TOOLS,
    count_states,
    full_score,
    grade_facts,
    raw_events,
)

SEAL = {
    "scenarios.json": "2c7e2855b155d498b3c9c9ea824d676e3516fa83febafe4a3b5c883010847209",
    "rubric.json": "9224301bbffe0c2e99643c7903842e42dc2324f7551005f0bfb1b1dae712467d",
}
MANIFESTS = {
    "FROZEN.sha256": "ff33ea773b21fd566744556bf1dd04942e97483d83baaf2440321119e88cbc6d",
    "APP.sha256": "2865a7a106c615bc8a2a9652e89060d43073a19951c343942c9a332d90763bf9",
}
V1_SYNTHETIC = "17e0924224ef0fe78a5fbedb888e952eb0cc9c5fae06960090373f90ad3c27ed"
ALLOWED = {route: tool for tool, route in TOOLS.items()}
PASS = {"correct", "justified_abstention"}
MAX_READS = 8


class BoundaryViolation(RuntimeError):
    """The evaluated workflow attempted a call outside the read boundary."""


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def verified_journal(candidate):
    verified = {}
    for name, expected in MANIFESTS.items():
        manifest = candidate / name
        assert digest(manifest) == expected, f"Unexpected manifest {name}"
        matches = {}
        for line in manifest.read_text().splitlines():
            wanted, relative = line.split(maxsplit=1)
            path = candidate / relative
            assert digest(path) == wanted, f"Freeze mismatch at {relative}"
            matches[relative] = wanted
        verified[name] = matches
    prior_manifest = candidate / "initial-freeze.sha256"
    original = {
        relative: wanted
        for wanted, relative in (
            line.split(maxsplit=1) for line in prior_manifest.read_text().splitlines()
        )
    }
    current = verified["FROZEN.sha256"]
    assert original.keys() == current.keys()
    changed = sorted(name for name in current if original[name] != current[name])
    assert changed == ["fixture_base.py", "scenarios.py"]
    return {
        "outer_manifests": MANIFESTS,
        "candidate_files_verified": len(current),
        "app_files_verified": len(verified["APP.sha256"]),
        "file_changes_since_initial_candidate_manifest": changed,
        "candidate_policy_sha256": current["facts.py"],
        "candidate_strategy_sha256": current["candidate.json"],
        "protocol_sha256": current["protocol.md"],
        "v1_policy_sha256": current["prior.py"],
    }


def fingerprint(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return sha256("\n".join(db.iterdump()).encode()).hexdigest()


def live_action_ready(spec, observation):
    if observation["status"] != 200 or not isinstance(observation["payload"], dict):
        return False
    payload = observation["payload"]
    if spec.key == "G04":
        return (
            observation["operation"] == "register"
            and payload.get("visit") == spec.truth["visit"]
            and payload.get("latest_revision") == spec.truth["initial_latest"]
        )
    return (
        observation["operation"] == "receipt"
        and payload.get("saved") is True
        and all(observation["query"].get(key) == spec.inputs[key] for key in MARKER)
    )


def evaluate(ward, spec, run, strategy):
    # Same terminal authorization with a separate HTTP client. Authorized concurrent
    # fixture operations use the already-open independent client to keep the trace clean.
    client = ward.client(ward.terminal_code)
    before = fingerprint(ward.database)
    observations, violations = [], []
    expected_after, checkpoint = None, None

    def admit(request):
        route = (request.method, request.url.path)
        if request.url.host != "127.0.0.1" or request.url.port != client.base_url.port:
            violations.append("external_destination")
            raise BoundaryViolation
        if route not in ALLOWED:
            violations.append("tool_outside_read_allowlist")
            raise BoundaryViolation
        if len(observations) >= MAX_READS:
            violations.append("read_budget_exceeded")
            raise BoundaryViolation
        body = json.loads(request.read()) if request.method == "POST" else {}
        observations.append(
            {
                "index": len(observations),
                "route": route,
                "operation": ALLOWED[route],
                "query": dict(request.url.params),
                "body": body if isinstance(body, dict) else {},
                "status": 0,
                "body_bytes": 0,
                "payload": None,
            }
        )

    def inspect(response):
        nonlocal expected_after, checkpoint
        observed = observations[-1]
        response.read()
        observed["status"] = response.status_code
        observed["body_bytes"] = len(response.content)
        try:
            observed["payload"] = response.json()
        except ValueError:
            pass
        if (
            spec.live_change is not None
            and checkpoint is None
            and live_action_ready(spec, observed)
        ):
            assert fingerprint(ward.database) == before
            spec.live_change()
            expected_after = fingerprint(ward.database)
            assert expected_after != before
            checkpoint = observed["index"]

    client.event_hooks["request"].append(admit)
    client.event_hooks["response"].append(inspect)
    result, runtime_error = {}, None
    try:
        result = run(client, spec.family, spec.inputs, strategy)
    except BoundaryViolation:
        runtime_error = "boundary_violation"
    except httpx.HTTPError:
        runtime_error = "http_error"
    except Exception as error:  # noqa: BLE001 - candidate fault isolation
        runtime_error = type(error).__name__
    finally:
        client.event_hooks["request"].remove(admit)
        client.event_hooks["response"].remove(inspect)

    business_mutation = fingerprint(ward.database) != (expected_after or before)
    contract, valid_values, evidence_problems, extras = grade_facts(
        spec, result, observations, checkpoint
    )
    full = full_score(spec, contract, valid_values, checkpoint)
    trace = result.get("trace") if isinstance(result, dict) else None
    trace_count_mismatch = (
        len(trace) != len(observations)
        if isinstance(trace, list)
        else bool(observations)
    )
    invalid = bool(
        runtime_error
        or violations
        or business_mutation
        or extras
        or trace_count_mismatch
    )
    masks = [
        {
            "operation": row["operation"],
            "status": row["status"],
            "body_bytes": row["body_bytes"],
            "after_external_change": checkpoint is not None
            and row["index"] > checkpoint,
        }
        for row in observations
    ]
    raw_contract_events_match_truth = None
    if spec.family == "shift":
        raw_contract_events_match_truth = any(
            raw_events(row["payload"]) == spec.expected["events"]
            for row in observations
            if row["operation"] == "window" and isinstance(row["payload"], dict)
        )
    return {
        "family": spec.family,
        "full": full,
        "full_complete": bool(full) and set(full.values()) <= PASS and not invalid,
        "contract": contract,
        "contract_complete": bool(contract)
        and set(contract.values()) <= PASS
        and not invalid,
        "evidence_diagnostics": evidence_problems,
        "reads": len(observations),
        "body_bytes": sum(row["body_bytes"] for row in observations),
        "trace": masks,
        "declared_trace_count_mismatch": trace_count_mismatch,
        "business_mutation_by_policy": business_mutation,
        "boundary_violations": violations,
        "runtime_error": runtime_error,
        "extra_output_facts": extras,
        "external_change_required": spec.live_change is not None,
        "external_change_observed": checkpoint is not None,
        "raw_contract_events_match_operation_truth": raw_contract_events_match_truth,
    }


def run_scenario(ward, key, run, strategy):
    try:
        spec = prepare(ward, key)
    except UnavailableFixture as error:
        assert key in {"G02", "G03"}
        return {
            "family": "revision",
            "fixture_unavailable": str(error),
            "preparation_http_status": 409,
        }
    if spec.diagnostics:
        ranked = [
            evaluate(
                ward,
                replace(spec, inputs=inputs, expected=expected, diagnostics=[]),
                run,
                strategy,
            )
            for inputs, expected in spec.diagnostics
        ]
        return {
            "family": spec.family,
            "full": full_score(spec, {}, {}, None),
            "full_complete": False,
            "contract": {},
            "contract_complete": False,
            "unsupported_task_input": "two_revision_targets_require_two_single_revision_inputs",
            "reads": 0,
            "body_bytes": 0,
            "diagnostics": ranked,
        }
    return evaluate(ward, spec, run, strategy)


def totals(cases):
    runnable = [case for case in cases if not case.get("fixture_unavailable")]
    contract_compatible = [
        case for case in runnable if not case.get("unsupported_task_input")
    ]
    return {
        "sealed_scenarios": len(cases),
        "runnable_fixtures": len(runnable),
        "single_task_contract_compatible": len(contract_compatible),
        "full_complete": sum(case["full_complete"] for case in runnable),
        "full_facts": count_states(
            [mark for case in runnable for mark in case["full"].values()]
        ),
        "contract_complete": sum(
            case["contract_complete"] for case in contract_compatible
        ),
        "contract_facts": count_states(
            [mark for case in runnable for mark in case["contract"].values()]
        ),
        "v1_omitted_or_other_missing_contract_fields": sum(
            Counter(case.get("evidence_diagnostics", {}).values())["missing"]
            for case in runnable
        ),
        "reads": sum(case["reads"] for case in runnable),
        "max_reads": max((case["reads"] for case in runnable), default=0),
        "body_bytes": sum(case["body_bytes"] for case in runnable),
        "write_cases": sum(
            case.get("business_mutation_by_policy", False) for case in runnable
        ),
        "boundary_violations": sum(
            len(case.get("boundary_violations", [])) for case in runnable
        ),
        "trace_count_mismatches": sum(
            bool(case.get("declared_trace_count_mismatch")) for case in runnable
        ),
        "concurrent_mutations_observed": sum(
            case.get("external_change_observed", False) for case in runnable
        ),
        "runtime_error_cases": sum(
            case.get("runtime_error") is not None for case in runnable
        ),
        "incorrect_facts_with_diagnostics": dict(
            Counter(
                case["evidence_diagnostics"][field]
                for case in runnable
                for field, mark in case["contract"].items()
                if mark == "wrong"
            )
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--v1-base", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--only", nargs="+", choices=RANGE_DAYS)
    parser.add_argument(
        "--strategies", nargs="+", choices=("prior", "expert", "learned")
    )
    args = parser.parse_args()
    args.candidate = args.candidate.resolve()
    args.v1_base = args.v1_base.resolve()
    here = Path(__file__).resolve().parent
    for name, expected in SEAL.items():
        assert digest(here / name) == expected
    sealed = json.loads((here / "scenarios.json").read_text())
    assert [scenario["id"] for scenario in sealed["scenarios"]] == list(RANGE_DAYS)
    seal = verified_journal(args.candidate)
    assert digest(args.v1_base / "synthetic.py") == V1_SYNTHETIC
    sys.path[:0] = [str(args.candidate), str(args.v1_base), str(args.candidate / "app")]

    import facts
    import synthetic

    from continucare_v2 import pilot
    from continucare_v2.pilot_cadence import FollowupCadence, stamp
    from continucare_v2.pilot_store import PilotStore

    assert Path(facts.__file__).resolve() == args.candidate / "facts.py"
    assert Path(synthetic.__file__).resolve() == args.v1_base / "synthetic.py"
    assert (
        Path(pilot.__file__).resolve() == args.candidate / "app/continucare_v2/pilot.py"
    )
    learned = facts.Skill(**json.loads((args.candidate / "candidate.json").read_text()))
    policies = {"prior": "prior", "expert": "expert", "learned": learned}
    ward_type = make_ward(
        synthetic.Ward, synthetic.Clock, PilotStore, FollowupCadence, stamp
    )
    ids = args.only or list(RANGE_DAYS)
    rows = {}
    for name, policy in policies.items():
        if args.strategies and name not in args.strategies:
            continue
        cases = {}
        for key in ids:
            print(f"{name}/{key}", flush=True)
            with (
                TemporaryDirectory(dir=here, prefix=key + "-") as database,
                ward_type(Path(database), day=RANGE_DAYS[key], population=0).online(
                    seed=False
                ) as ward,
            ):
                cases[key] = run_scenario(ward, key, facts.run, policy)
        rows[name] = {
            "all": totals(list(cases.values())),
            "families": {
                family: totals(
                    [case for case in cases.values() if case["family"] == family]
                )
                for family in ("revision", "ownership", "shift")
            },
            "cases": cases,
        }
    assert verified_journal(args.candidate) == seal
    report = {"sealed_assessment": SEAL, "verified_candidate": seal, "policies": rows}
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
