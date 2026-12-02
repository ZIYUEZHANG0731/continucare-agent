"""Recheck sixth-round model output in independently declared real terminal states."""

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / name) for name in ("round2", "round3", "round5")]

import runtime5
from fixtures import datestr, event, event_key
from terminal_e2e import (
    INTENTS,
    V1_SYNTHETIC,
    case_result,
    digest,
    make_ward,
    totals,
    validate_prediction,
    verified_journal,
)

CONTEXT_SHA = "d98a6ca6f815b9fe41839ed964b4170fe72baf65c49d277b5550439b863f3a69"
REDACTED_SHA256 = {
    "base": "fa3f81ac78680bb15eeec8ead5b2b0a5969353be680d6ab8c482f9fccd36a7db",
    "original": "785a51150951f367c7ad3823290af27b0609ecc6e8caebe943c9b780981dfb10",
    "augmented": "c492b2fa195ab3c55321863eb7b73e2bd631dc754e599041b214c1e77b4eb325",
}
HELDOUT_SHA = "eccb893960c0c00705960ff93599a0751167d74b49047f231a907137e10502e5"
ORIGINAL_SHIFT = runtime5.shift


def shift(ward, vignette):
    setup = vignette["setup"]
    if setup not in {"overnight_bookings", "family_candidates", "two_night_events"}:
        return ORIGINAL_SHIFT(ward, vignette)
    times = vignette["operations"]
    day = ward.day
    if setup == "overnight_bookings":
        yesterday = datestr(day, -1)
        ward.move(yesterday, "08:00")
        pairs = [(ward.publish(), time) for time in times["times"]]
        for visit, _ in pairs:
            ward.schedule_at(visit, yesterday, "17:00")
        ward.move(yesterday, "17:10", tick=True)
        rows = []
        for visit, time in pairs:
            last = ward.attempt(visit, "no_answer")
            booking = ward.book(visit, day, time)
            rows.append(
                event(
                    visit,
                    "callback",
                    booking,
                    True,
                    contact_status="not_reached",
                    last_attempt=last,
                )
            )
        return None, {
            "events": sorted(rows, key=event_key),
            "as_of": ward.move(day, times["observe"]),
        }
    first, second = ward.publish(), ward.publish()
    if setup == "family_candidates":
        for visit, time in zip((first, second), times["cutoffs"], strict=True):
            ward.schedule_at(visit, day, time)
        ward.transfer(first, "nurse", "shift")
        ward.revoke("shift")
        return None, {
            "handoff_candidates": [first],
            "as_of": ward.move(day, times["observe"], tick=True),
        }
    ward.schedule_at(first, day, "17:00")
    cutoff = ward.schedule_at(second, day, times["cutoff"])
    ward.transfer(second, "nurse", "shift")
    ward.revoke("shift")
    ward.move(day, "17:10", tick=True)
    attempted = ward.attempt(first, "no_answer")
    booking = ward.book(first, day, times["booking"])
    rows = [
        event(
            first,
            "carried_callback",
            booking,
            True,
            contact_status="not_reached",
            last_attempt=attempted,
        ),
        event(
            second,
            "open_contact",
            cutoff,
            True,
            contact_status="new",
            next_callback=None,
        ),
    ]
    return None, {
        "events": sorted(rows, key=event_key),
        "handoff_candidates": [second],
        "as_of": ward.move(day, times["observe"], tick=True),
    }


def model_outputs(predict_dir, records):
    snapshots = {}
    groups = {}
    for arm in ("base", "original", "augmented"):
        source = predict_dir / (arm + ".json")
        snapshots[arm] = digest(source)
        assert snapshots[arm] == REDACTED_SHA256[arm]
        report = json.loads(source.read_text())
        assert report["split_sha256"] == HELDOUT_SHA
        rows = report["outcomes"]
        assert (
            len(rows) == len(records) and {row["id"] for row in rows} == records.keys()
        )
        groups[arm] = {row["id"]: validate_prediction(row["actual"]) for row in rows}
    return groups, snapshots


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--ward-base", required=True, type=Path)
    parser.add_argument("--prediction-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    candidate, ward_base = args.candidate.resolve(), args.ward_base.resolve()
    sealed = verified_journal(candidate)
    assert digest(ward_base / "synthetic.py") == V1_SYNTHETIC
    assert (
        digest(HERE / "utterances.jsonl") == HELDOUT_SHA
        and digest(HERE / "contexts.json") == CONTEXT_SHA
    )
    parsed = json.loads((HERE / "contexts.json").read_text())
    records = {
        row["id"]: row
        for row in map(json.loads, (HERE / "utterances.jsonl").read_text().splitlines())
    }
    assert list(records) == [row["id"] for row in parsed["vignettes"]]
    models, prediction_hashes = model_outputs(args.prediction_dir, records)
    models["oracle"] = {
        k: {"family": r["family"], "fields": r["fields"]} for k, r in records.items()
    }
    sys.path[:0] = [str(candidate), str(ward_base), str(candidate / "app")]
    import facts
    import synthetic

    from continucare_v2 import pilot
    from continucare_v2.pilot_cadence import FollowupCadence, stamp
    from continucare_v2.pilot_store import PilotStore

    assert Path(facts.__file__).resolve() == candidate / "facts.py"
    assert Path(pilot.__file__).resolve() == candidate / "app/continucare_v2/pilot.py"
    Ward = make_ward(
        synthetic.Ward, synthetic.Clock, PilotStore, FollowupCadence, stamp
    )
    results = {arm: {} for arm in models}
    with patch.object(runtime5, "shift", shift):
        for scenario in parsed["vignettes"]:
            key = scenario["id"]
            print(key, flush=True)
            record = records[key]
            assert set(record["fields"]) == set(scenario["expected"])
            with (
                TemporaryDirectory(
                    dir=args.output.resolve().parent, prefix="json-boundary-"
                ) as temp,
                Ward(Path(temp), day=scenario["day"], population=0).online(
                    seed=False
                ) as ward,
            ):
                context = runtime5.prepare(ward, scenario, stamp)
                for arm, choices in models.items():
                    results[arm][key] = case_result(
                        facts.run, ward, context, record, choices[key]
                    )
    assert verified_journal(candidate) == sealed
    assert all(
        digest(args.prediction_dir / (arm + ".json")) == h
        for arm, h in prediction_hashes.items()
    )
    report = {
        "context_sha256": CONTEXT_SHA,
        "utterance_sha256": HELDOUT_SHA,
        "context_provenance": parsed["provenance"],
        "prediction_sha256": prediction_hashes,
        "terminal_source": sealed,
        "arms": {
            arm: {
                "all": totals(cases.values()),
                "by_family": {
                    family: totals(
                        row for row in cases.values() if row["family"] == family
                    )
                    for family in INTENTS
                },
                "cases": cases,
            }
            for arm, cases in results.items()
        },
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
