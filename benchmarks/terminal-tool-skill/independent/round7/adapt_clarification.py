"""Verify clinician reply provenance and adapt frozen reclassification output."""

import argparse
import json
from pathlib import Path

from round7_http import digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initial", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--elicited", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    initial = json.loads(args.initial.read_bytes())
    spoken = json.loads(args.input.read_bytes())
    actual = json.loads(args.predictions.read_bytes())
    if actual["input"] != spoken or actual["frozen"] != initial["frozen"]:
        raise ValueError("Reclassification provenance differs from the frozen encoder or input")
    if actual["arms"].keys() != initial["arms"].keys():
        raise ValueError("Reclassification arm names differ")
    spoken_by_id = {row["id"]: row["reply"] for row in spoken}
    if len(spoken_by_id) != len(spoken):
        raise ValueError("Duplicate clinician reply ID")
    elicited = {}
    for line in args.elicited.read_text().splitlines():
        row = json.loads(line)
        if row["id"] in spoken_by_id:
            elicited[row["arm"], row["id"]] = row["reply"]["utterance"]
    adapted = {}
    for arm, cases in actual["arms"].items():
        if cases.keys() != spoken_by_id.keys() or any(
            elicited.get((arm, identity)) != reply for identity, reply in spoken_by_id.items()
        ):
            raise ValueError(f"Reclassification input exceeds the elicited reply for {arm}")
        adapted[arm] = {"cases": [
            {"id": identity, "predicted": proposal} for identity, proposal in cases.items()
        ]}
    metadata = {key: digest(path.read_bytes()) for key, path in {
        "initial": args.initial, "clinician_input": args.input, "frozen_predictions": args.predictions,
        "elicited": args.elicited,
    }.items()}
    args.output.write_text(json.dumps({"source_sha256": metadata, "arms": adapted}, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
