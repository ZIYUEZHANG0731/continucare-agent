"""Replay the eight predeclared R8 utterances with the frozen terminal reader."""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
CONTEXT = "28a227892e07e29a094c56a81d492005596e6b3a8418d9f4e92239069080503e"
RUBRIC = "cd390d7ce6612d03b04b8ea5bfc256926988aac28824d359297510096be1b9d0"
ORIGINAL_PREDICTIONS = (
    "0bb3d2b288f9e363ef1871c515070396cb21d49231a5b5d0016f68048dd82a00"
)


def verify_prediction_handoff(arms, records):
    full = json.loads((HERE.parent / "results.json").read_text())["predictions"]
    # Preserve the arm order and JSON encoding used for the original blinded handoff.
    handed_off = {
        arm: [{"id": row["id"], "prediction": row["arms"][arm]} for row in full]
        for arm in ("repeated", "augmented", "original", "base")
    }
    data = (json.dumps(handed_off, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if hashlib.sha256(data).hexdigest() != ORIGINAL_PREDICTIONS:
        raise ValueError("The public predictions do not reproduce the original handoff.")
    if arms != {
        arm: {row["id"]: row["prediction"] for row in rows if row["id"] in records}
        for arm, rows in handed_off.items()
    }:
        raise ValueError("HTTP replay inputs differ from the sealed model predictions.")


def fixture(ward, key, stamp):
    from fixtures import datestr, local
    from runtime import Context

    day = ward.day
    if key == "r8-01":
        visit = ward.publish()
        ward.publish()
        ward.move(day, "09:10")
        original = ward.transfer(visit, "nurse", "evening")
        ward.move(day, "09:20")
        current = ward.transfer(visit, "nurse", "night")
        assert original["recipient"] != current["recipient"]
        return Context(
            {"ownership": original},
            {
                "original": ("ready", original["recipient"]),
                "current": ("ready", current["recipient"]),
            },
            {},
        )
    if key == "r8-02":
        visit = ward.publish()
        ward.move(day, "09:10")
        ward.sign(visit, 2, datestr(day, 10))
        ward.move(day, "09:21")
        selected = ward.sign(visit, 3, "2026-12-17")
        ward.move(day, "09:34")
        newest = ward.sign(visit, 4, "2026-12-17")
        assert (
            selected["appointment"] == newest["appointment"]
            and selected["published_at"] != newest["published_at"]
        )
        return Context(
            {"revision": {"number": visit, "revision": 3, "source": "all"}},
            {key: ("ready", selected[key]) for key in ("appointment", "published_at")},
            {},
        )
    if key == "r8-03":
        already, candidate, pending = ward.publish(), ward.publish(), ward.publish()
        candidate_at = ward.schedule_at(candidate, day, "13:30")
        ward.schedule_at(pending, day, "13:45")
        ward.move(day, "12:45")
        prior = ward.transfer(candidate, "nurse", "evening")
        assert prior["recipient"] == ward.people["evening"][0]
        ward.revoke("evening")
        actual_at = ward.move(day, "13:14")
        marker = ward.transfer(already, "nurse", "night")
        assert marker["visit"] == already
        at = ward.move(day, "13:55", tick=True)
        assert actual_at < candidate_at < at
        return Context(
            {"shift": {"start": f"{day}T13:00", "end": f"{day}T14:00"}},
            {
                "events": ("tool_unsupported", None),
                "handoff_candidates": ("ready", [candidate]),
            },
            {
                "start": stamp(local(day, "13:00")),
                "end": stamp(local(day, "14:00")),
                "as_of": at,
                "handoff_candidates": [candidate],
            },
        )
    if key == "r8-04":
        visit = ward.publish()
        selected = ward.signed[visit][0]
        later = ward.sign(visit, 2, datestr(day, 22))
        assert selected[0] != later["published_at"]
        receipt = ward.transfer(visit, "nurse", "evening")
        return Context(
            {
                "revision": {"number": visit, "revision": 1, "source": "all"},
                "ownership": receipt,
            },
            {},
            {},
        )
    if key == "r8-05":
        ward.move(day, "08:20")
        visit = ward.publish(hospital=True)
        witness = ward.signed[visit][0][1]
        ward.move(day, "09:15")
        distractor = ward.publish()
        assert witness == "hospital" and ward.signed[distractor][0][1] == "manual"
        return Context(
            {"revision": {"number": visit, "revision": 1, "source": "all"}},
            {"source": ("ready", witness)},
            {},
        )
    if key in {"r8-06", "r8-08"}:
        visit = ward.publish()
        cutoff = ward.schedule_at(visit, day, "17:00")
        ward.move(day, "17:08", tick=True)
        attempted = ward.attempt(visit, "no_answer")
        stamp_at = ward.book(visit, day, "18:15")
        assert cutoff < attempted < stamp_at
        fields = {"visit": visit, "callback_at": stamp_at}
        if key == "r8-08":
            assert ward.contact(visit)["next_callback"] == stamp_at
            return Context({"shift": fields}, {}, {})
        ward.move(day, "18:20", tick=True)
        ward.attempt(visit, "contacted")
        assert ward.contact(visit, opened=False)["outcome"] == "contacted"
        return Context(
            {"shift": fields}, {"callback_completed": ("tool_unsupported", None)}, {}
        )
    if key == "r8-07":
        visit = ward.publish()
        reassigned = ward.transfer(visit, "doctor", "doc_next")
        assert reassigned["recipient"] != ward.people["doc"][0]
        return Context(
            {"ownership": {"visit": visit, "role": "doctor"}},
            {"current": ("ready", reassigned["recipient"])},
            {},
        )
    raise ValueError(f"Unexpected sealed scenario {key}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--ward-base", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    benchmark = args.benchmark.resolve()
    sys.path[:0] = [
        str(benchmark / "independent" / part) for part in ("round2", "round3")
    ]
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

    candidate, ward_base = args.candidate.resolve(), args.ward_base.resolve()
    signed = verified_journal(candidate)
    assert digest(ward_base / "synthetic.py") == V1_SYNTHETIC
    assert digest(HERE / "ward-heldout-r8-contexts.json") == CONTEXT
    assert digest(HERE / "ward-heldout-r8-contexts-rubric.json") == RUBRIC
    assert (
        digest(HERE / "predictions.json")
        == "16cdd44196eabf27a87540fc4c57bdee7c7768f3a68471fce0cb5d9692356675"
    )
    assert (
        digest(HERE / "records.jsonl")
        == "f3079df3500675f1e774e9b49bf37cf69e092afee7c2e0d2a3365d6ca13def00"
    )
    sealed = json.loads((HERE / "ward-heldout-r8-contexts.json").read_text())
    records = {
        row["id"]: row
        for row in map(json.loads, (HERE / "records.jsonl").read_text().splitlines())
    }
    assert list(records) == sealed["order"]
    arms = {
        name: {item["id"]: validate_prediction(item["prediction"]) for item in rows}
        for name, rows in json.loads((HERE / "predictions.json").read_text()).items()
    }
    assert all(set(rows) == set(records) for rows in arms.values())
    verify_prediction_handoff(arms, records)
    arms["oracle"] = {
        idx: {"family": row["family"], "fields": row["fields"]}
        for idx, row in records.items()
    }
    sys.path[:0] = [str(candidate), str(ward_base), str(candidate / "app")]

    import facts
    import synthetic

    from continucare_v2 import pilot
    from continucare_v2.pilot_cadence import FollowupCadence, stamp
    from continucare_v2.pilot_store import PilotStore

    assert Path(facts.__file__).resolve() == candidate / "facts.py"
    assert Path(pilot.__file__).resolve() == candidate / "app/continucare_v2/pilot.py"
    assert Path(synthetic.__file__).resolve() == ward_base / "synthetic.py"
    Ward = make_ward(
        synthetic.Ward, synthetic.Clock, PilotStore, FollowupCadence, stamp
    )
    results = {name: {} for name in arms}
    for item in sealed["cases"]:
        key = item["id"]
        with (
            TemporaryDirectory(prefix="ward-r8-secondary-") as tmp,
            Ward(Path(tmp), day=item["day"], population=0).online(seed=False) as ward,
        ):
            context = fixture(ward, key, stamp)
            assert context.wanted.keys() == set(records[key]["fields"])
            for name, rows in arms.items():
                details = {}

                def reader(client, family, inputs, strategy, observed=details):
                    answer = facts.run(client, family, inputs, strategy)
                    for field in ("events", "callback_completed"):
                        raw = answer.get("facts", {}).get(field)
                        if not isinstance(raw, dict):
                            continue
                        info = {"status": raw.get("status")}
                        if raw.get("status") == "abstained":
                            info["reason"] = raw.get("reason")
                        if field == "events" and isinstance(raw.get("value"), list):
                            info["kinds"] = [
                                row.get("kind")
                                for row in raw["value"]
                                if isinstance(row, dict)
                            ]
                        observed[field] = info
                    return answer

                result = case_result(reader, ward, context, records[key], rows[key])
                if details:
                    result["bounded_reader_details"] = details
                results[name][key] = result
            if key == "r8-08":
                bounded = context.inputs["shift"]
                assert (
                    ward.contact(bounded["visit"])["next_callback"]
                    == bounded["callback_at"]
                )
            print(key, flush=True)
    assert verified_journal(candidate) == signed
    report = {
        "context_sha256": CONTEXT,
        "rubric_sha256": RUBRIC,
        "source_predictions_sha256": ORIGINAL_PREDICTIONS,
        "published_predictions_sha256": digest(HERE / "predictions.json"),
        "records_sha256": digest(HERE / "records.jsonl"),
        "terminal_source": signed,
        "arms": {
            name: {
                "all": totals(rows.values()),
                "cases": rows,
                "by_family": {
                    family: totals(
                        row for row in rows.values() if row["family"] == family
                    )
                    for family in INTENTS
                },
            }
            for name, rows in results.items()
        },
    }
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
