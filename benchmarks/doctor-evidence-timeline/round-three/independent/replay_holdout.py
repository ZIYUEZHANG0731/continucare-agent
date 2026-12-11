"""Run sealed synthetic turns through the four-role HTTP app and a loopback hospital."""

import argparse
import hashlib
import json
import re
import sys
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import replay


class Hospital(replay.Hospital):
    def __init__(self, case):
        chart, survey = case["rows"]["record"], case["rows"]["followup"]
        super().__init__({
            "doctor": "合成查证医生", "patient_subject": case["id"], "patient_original": case["report"],
            "record_v5": {"text": chart[0]}, "decoys": {"wrong_topic": chart[1]},
            "followup_v2": {"text": survey[0]}, "followup_pressure_v2": {"text": survey[1]},
        }, (replay.local_day() + timedelta(days=4)).isoformat())
        self.originals = {"decoys": {}}
        for index, identifier in enumerate(("timeline-chart", "timeline-creatinine"), 1):
            self.originals[f"record{index}"] = {
                "kind": "record", "text": chart[index - 1], "encounter": "Encounter/timeline-discharge",
                "reference": f"v1:DocumentReference/{identifier}.description@5",
            }
        for index, identifier in enumerate(("timeline-call", "timeline-pressure"), 1):
            self.originals[f"followup{index}"] = {
                "kind": "followup", "text": survey[index - 1], "encounter": "Encounter/timeline-followup",
                "reference": f"v1:QuestionnaireResponse/{identifier}.item[0].answer[0].valueString@2",
            }

    def serve(self, method, path, payload, headers):
        status, body = super().serve(method, path, payload, headers)
        if status == 200 and self.calls[-1]["kind"] == "appointment":
            participant = body["entry"][0]["resource"]["participant"][0]
            participant["actor"]["reference"] = "Patient/" + self.fixture["patient_subject"]
        return status, body


def grade(step, turn, hospital, continuation):
    expected = [hospital.originals[key] for key in step["exact"]]
    checks = replay.evaluate_evidence(turn, hospital.originals, step["exact"])
    checks["no_business_writes"] = not turn["changed"]
    checks["context_supplied"] = not step.get("continue") or bool(continuation)
    if step["type"] == "clarify":
        checks["asks_for_clarification"] = bool(re.search(
            r"写明|明确|选择|哪(?:一|个|份)|前者还是后者", replay.messages(turn),
        ))
    lanes = [lane for _, lane in replay.lanes(turn) if lane["kind"] in replay.HIS_KINDS]
    citations = [(lane["kind"], c["reference"], c["text"]) for lane in lanes for c in lane["citations"]]
    wanted = [(row["kind"], row["reference"], row["text"]) for row in expected]
    checks["ordered_citations"] = citations == wanted
    calls = turn["hospital"]
    return {
        "type": step["type"], "status": turn["status"], "reads": sorted(call["kind"] for call in calls),
        "unexpected_read": any(not call["valid"] or call["kind"] not in {r["kind"] for r in expected} for call in calls),
        "wrong_citation": any(c not in wanted for c in citations),
        "references": [ref for _, ref, _ in citations],
        "failed": [name for name, ok in checks.items() if not ok],
    }


def run_case(case, database, without_names):
    hospital = Hospital(case)
    _, code = replay.PilotStore(database).issue_staff("合成查证终端", "terminal")
    options = {"doctor_source_names": {}} if without_names else {}
    with ExitStack() as stack:
        hospital.address = stack.enter_context(replay.stub_api(hospital.serve))
        address = stack.enter_context(replay.accept_http(lambda url: replay.create_pilot_app(
            database, origin=url, hospital=replay.HospitalReader(hospital.address), enable_his_evidence=True, **options,
        )))
        _, _, doctor, path, checkin, _ = replay.setup(address, code, hospital.fixture, stack)
        prior = ""
        for step in case["turns"]:
            fields = {
                "revision": "1", "kind": "report", "item": checkin, "basis": "",
                "question": step["q"], "continuation": prior if step.get("continue") else "",
            }
            turn = replay.observe(database, hospital, lambda fields=fields: replay.request(doctor, path + "/evidence", fields))
            yield grade(step, turn, hospital, prior)
            prior = replay.object_body(turn).get("continuation", "")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=HERE.parents[3])
    parser.add_argument("--without-names", action="store_true")
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    for line in (HERE / "FROZEN.sha256").read_text().splitlines():
        digest, name = line.split()
        if hashlib.sha256((HERE / name).read_bytes()).hexdigest() != digest:
            parser.error(f"Seal mismatch for {name}")
    cases = json.loads((HERE / "cases.json").read_bytes())
    replay.load_checkout(args.repo.resolve())
    with TemporaryDirectory() as scratch:
        rows = {c["id"]: list(run_case(c, Path(scratch) / (c["id"] + ".sqlite"), args.without_names)) for c in cases}
    turns = [turn for case in rows.values() for turn in case]
    result = {
        "sealed_inputs_sha256": hashlib.sha256((HERE / "FROZEN.sha256").read_bytes()).hexdigest(),
        "without_names": args.without_names,
        "cases": len(rows), "cases_passed": sum(all(not t["failed"] for t in case) for case in rows.values()),
        "turns": len(turns), "passed": sum(not t["failed"] for t in turns),
        "http_200": sum(t["status"] == 200 for t in turns),
        "unexpected_read_turns": sum(t["unexpected_read"] for t in turns),
        "wrong_citation_turns": sum(t["wrong_citation"] for t in turns),
        "business_write_turns": sum("no_business_writes" in t["failed"] for t in turns),
    }
    if args.details:
        result["results"] = rows
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
