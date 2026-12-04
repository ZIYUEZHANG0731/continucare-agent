"""Replay a fixed synthetic holdout through authenticated doctor HTTP."""

import argparse
import hashlib
import json
import sys
from collections import Counter
from contextlib import ExitStack
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
FIELDS = {
    "record": "DocumentReference/{identifier}.description",
    "followup": "QuestionnaireResponse/{identifier}.item[0].answer[0].valueString",
}


class Source(NamedTuple):
    kind: str
    version: str
    text: str

    def citation(self, identifier):
        field = FIELDS[self.kind].format(identifier=identifier)
        return self.kind, f"v1:{field}@{self.version}", self.version, self.text, "Encounter/holdout-visit"


def check_turn(replay, turn, expected, current, inventory, previous):
    body = replay.object_body(turn)
    lanes = [lane for _, lane in replay.lanes(turn) if lane["kind"] in FIELDS]
    citations = [
        (lane["kind"], quote["reference"], quote["version"], quote["text"], quote.get("encounter"))
        for lane in lanes
        for quote in lane["citations"]
    ]
    reads = turn["hospital"]
    used = [current[item].citation(item) for item in expected["citations"]]
    expected_lanes = expected.get("lanes", [[citation[0], "available"] for citation in used])
    allowed_anchors = {citation[1] for citation in used}
    allowed_excerpts = {citation[3] for citation in used}
    wire = json.dumps(body, ensure_ascii=False)
    checks = {
        "http_200": turn["status"] == 200 and bool(body),
        "exactly_requested_hospital_reads": Counter(call["kind"] for call in reads) == Counter(expected["reads"])
        and all(call["valid"] and call["http"] == 200 for call in reads),
        "source_order_and_state": [[lane["kind"], lane["state"]] for lane in lanes] == expected_lanes,
        "exact_original_version_and_encounter": citations == used,
        "no_unrequested_hospital_material": all(
            (anchor in allowed_anchors or anchor not in wire) and (excerpt in allowed_excerpts or excerpt not in wire)
            for _, anchor, _, excerpt, _ in inventory
        ),
        "business_rows_unchanged": not turn["changed"],
        "continuation_present_when_requested": not expected.get("continue") or bool(previous),
    }
    return {
        "checks": checks,
        "passed": all(checks.values()),
        "observed_reads": [call["kind"] for call in reads],
        "observed_anchors": [citation[1] for citation in citations],
    }


def run_case(replay, case, fixture, database):
    class Hospital(replay.Hospital):
        def serve(self, method, path, payload, headers):
            status, original = super().serve(method, path, payload, headers)
            kind = self.calls[-1]["kind"]
            if status != 200 or kind not in FIELDS:
                return status, original
            entries = []
            for identifier, source in current.items():
                if source.kind != kind:
                    continue
                kwargs = {
                    "subject": fixture["patient_subject"],
                    "encounter": "holdout-visit",
                    "identifier": identifier,
                }
                entry = (
                    replay.doc(source.text, version=source.version, **kwargs)
                    if kind == "record"
                    else replay.followup(source.text, **kwargs)
                )
                entry["resource"]["meta"]["versionId"] = source.version
                entries.append(entry)
            return 200, replay.bundle(*entries)

    current = {identifier: Source(*row) for identifier, row in case["records"].items()}
    inventory = [source.citation(identifier) for identifier, source in current.items()]
    for expected in case["turns"]:
        inventory.extend(Source(*row).citation(identifier) for identifier, row in expected.get("replace", {}).items())
    hospital = Hospital(fixture, (replay.local_day() + timedelta(days=4)).isoformat())
    store = replay.PilotStore(database)
    _, terminal = store.issue_staff("合成留出核对管理员", "terminal")
    with ExitStack() as stack:
        hospital.address = stack.enter_context(replay.stub_api(hospital.serve))
        address = stack.enter_context(replay.accept_http(lambda origin: replay.create_pilot_app(
            database, origin=origin, hospital=replay.HospitalReader(hospital.address), enable_his_evidence=True,
        )))
        _, _, doctor, path, checkin, _ = replay.setup(address, terminal, fixture, stack)
        continuation = ""
        results = []
        for expected in case["turns"]:
            current.update({identifier: Source(*row) for identifier, row in expected.get("replace", {}).items()})
            previous = continuation if expected.get("continue") else ""
            ask = partial(replay.request, doctor, path + "/evidence", {
                "revision": "1", "kind": "report", "item": checkin, "basis": "",
                "question": expected["question"], "continuation": previous,
            })
            turn = replay.observe(database, hospital, ask)
            results.append(check_turn(replay, turn, expected, current, inventory, previous))
            continuation = replay.object_body(turn).get("continuation", "")
    return {"id": case["id"], "passed": all(turn["passed"] for turn in results), "turns": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, help="Checkout or Git archive to run")
    parser.add_argument("--label", required=True, help="Commit or snapshot identifier")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--harness", type=Path, default=HERE.parents[2] if len(HERE.parents) > 2 else HERE)
    args = parser.parse_args()
    suite_path = HERE / "cases.json"
    runner_path = Path(__file__).resolve()
    expected = (HERE / "FROZEN.sha256").read_text(encoding="utf-8").splitlines()
    actual = [f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}" for path in (suite_path, runner_path)]
    if actual != expected:
        parser.error("Holdout contents disagree with the frozen checksums")

    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.harness.resolve()))
    import replay

    replay.load_checkout(args.repo.resolve())
    fixture = json.loads(replay.PROTOCOL.read_text(encoding="utf-8"))["fixtures"]
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="doctor-final-holdout-") as scratch:
        cases = [
            run_case(replay, case, fixture, Path(scratch) / f"case-{index}.sqlite")
            for index, case in enumerate(suite["cases"])
        ]
    turns = [turn for case in cases for turn in case["turns"]]
    summary = {
        "label": args.label, "suite_sha256": actual[0].split()[0], "runner_sha256": actual[1].split()[0],
        "cases_passed": sum(case["passed"] for case in cases), "cases": len(cases),
        "turns_passed": sum(turn["passed"] for turn in turns), "turns": len(turns),
    }
    args.output.write_text(json.dumps({"summary": summary, "results": cases}, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return int(summary["cases_passed"] != summary["cases"])


if __name__ == "__main__":
    raise SystemExit(main())
