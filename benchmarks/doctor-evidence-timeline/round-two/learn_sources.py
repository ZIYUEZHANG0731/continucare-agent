"""Fit document names from verified synthetic corrections through the doctor HTTP endpoint."""

import argparse
import json
import os
import sys
from collections import defaultdict
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE.parent))
import replay

replay.load_checkout(ROOT)
from continucare_v2.doctor_source_learning import CANONICAL, RELEASE, source_slot

SOURCES = {name: kind for kind, name in CANONICAL.items()}
DEFAULT_SUITE = HERE / "source-corrections.json"


class SourceHospital(replay.Hospital):
    """Return two independently versioned original records for each synthetic metric."""

    def __init__(self, fixture, metrics, readings):
        super().__init__(fixture, (replay.local_day() + timedelta(days=3)).isoformat())
        self.rows = {"record": [], "followup": []}
        self.expected = {}
        for index, metric in enumerate(sorted(metrics)):
            pair = readings.get(metric)
            if (not isinstance(pair, dict) or set(pair) != set(self.rows)
                    or not all(isinstance(v, str) and v.strip() for v in pair.values())
                    or pair["record"] == pair["followup"]):
                raise ValueError("Supply distinct synthetic source readings for each metric")
            for kind in self.rows:
                identifier = f"lookup-{kind}-{index}"
                text = f"合成{CANONICAL[kind]}：{metric} {pair[kind]}。"
                subject = fixture["patient_subject"]
                if kind == "record":
                    row = replay.doc(text, subject=subject, identifier=identifier, version="7")
                    ref = f"v1:DocumentReference/{identifier}.description@7"
                else:
                    row = replay.followup(text, subject=subject, identifier=identifier)
                    ref = f"v1:QuestionnaireResponse/{identifier}.item[0].answer[0].valueString@2"
                self.rows[kind].append(row)
                self.expected[(metric.casefold(), kind)] = (text, ref)

    def serve(self, method, path, payload, headers):
        status, body = super().serve(method, path, payload, headers)
        kind = self.calls[-1]["kind"]
        return (200, replay.bundle(*self.rows[kind])) if status == 200 and kind in self.rows else (status, body)


def run_entry(database, routes, cases, readings, *, rules=None):
    fixture = json.loads(replay.PROTOCOL.read_text())["fixtures"]
    hospital = SourceHospital(fixture, {metric for _, metric, _ in cases}, readings)
    _, code = replay.PilotStore(database).issue_staff("合成来源核对员", "terminal")
    with ExitStack() as stack:
        hospital.address = stack.enter_context(replay.stub_api(hospital.serve))
        address = stack.enter_context(replay.accept_http(lambda url: replay.create_pilot_app(
            database, origin=url, hospital=replay.HospitalReader(hospital.address),
            enable_his_evidence=True, doctor_source_names=routes, doctor_source_rules=rules,
        )))
        _, _, doctor, path, item, _ = replay.setup(address, code, fixture, stack)
        rows = []
        for question, metric, expected in cases:
            turn = replay.observe(database, hospital, lambda question=question: replay.request(doctor, path + "/evidence", {
                "revision": "1", "item": item, "kind": "report", "basis": "", "question": question,
            }))
            reads = [call["kind"] for call in turn["hospital"]]
            lanes = [lane for _, lane in replay.lanes(turn) if lane["kind"] in hospital.rows]
            quotes = [(c["text"], c["reference"]) for lane in lanes for c in lane["citations"]]
            clean = turn["status"] == 200 and not turn["changed"] and all(
                call["valid"] and call["http"] == 200 for call in turn["hospital"])
            kinds = [expected] if expected else []
            exact = (reads == kinds and [lane["kind"] for lane in lanes] == kinds
                     and quotes == ([hospital.expected[metric.casefold(), expected]] if expected else []))
            rows.append({"reads": reads, "references": [ref for _, ref in quotes], "clean": clean, "pass": clean and exact})
        return rows


def fit_and_test(suite, scratch):
    pairs, transfer = suite["corrections"], suite["transfer"]
    # Keep the published comparisons in every later run, including a custom feedback suite.
    frozen_controls = json.loads(DEFAULT_SUITE.read_text())["controls"]
    controls = list(dict.fromkeys(tuple(row) for row in [*frozen_controls, *suite["controls"]]))
    original, confirmed, documents = [], [], []
    for question, correction in pairs:
        initial, fixed = source_slot(question), source_slot(correction)
        if (not initial or not fixed or fixed[0] not in SOURCES or initial[0] in SOURCES or initial[1] != fixed[1]
                or question.replace(initial[0], fixed[0], 1) != correction):
            raise ValueError("A correction must change only the document name in a single metric lookup")
        alias, topic = initial
        kind = SOURCES[fixed[0]]
        original.append((question, topic, kind))
        confirmed.append((correction, topic, kind))
        documents.append(alias)

    cases = [*original, *transfer, *controls]
    baseline = run_entry(scratch / "baseline.sqlite", {}, [*cases, *confirmed], suite["readings"])
    before, corrected = baseline[:len(cases)], baseline[len(cases):]
    support = defaultdict(set)
    names = {}
    for alias, (_, topic, kind), old, new in zip(documents, original, before[:len(original)], corrected, strict=True):
        if old["reads"]:
            raise ValueError("Preserve an existing hospital route; review conflicting reads separately")
        if old["pass"] or not old["clean"] or not new["pass"]:
            raise ValueError("Training requires an observed miss and a verified correction through the doctor endpoint")
        if names.setdefault(alias, kind) != kind:
            raise ValueError("Conflicting source corrections")
        support[alias].add(topic)
    if not names or any(len(metrics) < 2 for metrics in support.values()):
        raise ValueError("Each name needs two different corrected metrics")
    unseen = set()
    for question, metric, source in transfer:
        slot = source_slot(question)
        if not slot or slot[0] not in names or names[slot[0]] != source or slot[1] != metric or metric in support[slot[0]]:
            raise ValueError("A transfer check must use a new metric and the corrected document")
        unseen.add(slot[0])
    if unseen != set(names) or not controls:
        raise ValueError("Missing transfer or control checks")

    after = run_entry(scratch / "candidate.sqlite", names, cases, suite["readings"])
    old_transfer = before[len(original):len(original) + len(transfer)]
    accepted = all(row["pass"] for row in after) and all(not row["pass"] for row in old_transfer)
    sections = {}
    offset = 0
    for label, group in (("corrections", original), ("transfer", transfer), ("controls", controls)):
        end = offset + len(group)
        sections[label] = {"before": before[offset:end], "after": after[offset:end]}
        offset = end
    return {"version": 1, "names": names}, {"accepted": accepted, "confirmed": corrected, "sections": sections}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--output", type=Path, help="Write the complete candidate only after all entry checks pass")
    args = parser.parse_args()
    inputs = {args.suite.resolve(), DEFAULT_SUITE.resolve(), replay.PROTOCOL.resolve()}
    if args.report.resolve() in inputs | {RELEASE.resolve()}:
        parser.error("The report would overwrite a source asset or input suite")
    if args.output and args.output.resolve() in inputs | {args.report.resolve()}:
        parser.error("Use separate paths for candidate, report and inputs")
    if args.report.exists():
        try:
            existing = json.loads(args.report.read_text())
        except (ValueError, UnicodeDecodeError):
            existing = None
        if not isinstance(existing, dict) or type(existing.get("accepted")) is not bool:
            parser.error("The report path already contains a different kind of file")
    try:
        with TemporaryDirectory() as directory:
            document, report = fit_and_test(json.loads(args.suite.read_text()), Path(directory))
    except ValueError as exc:
        args.report.write_text(json.dumps({"accepted": False, "reason": str(exc)}, ensure_ascii=False) + "\n")
        parser.exit(1, f"{exc}\n")
    if args.output and args.output.exists():
        previous = json.loads(args.output.read_text())["names"]
        if any(document["names"].get(name) != source for name, source in previous.items()):
            report.update(accepted=False, reason="The candidate would discard a previously reviewed source name")
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if not report["accepted"]:
        return 1
    if args.output:
        with NamedTemporaryFile(mode="w", dir=args.output.parent, delete=False, encoding="utf-8") as output:
            json.dump(document, output, ensure_ascii=False, sort_keys=True, indent=2)
            output.write("\n")
        os.replace(output.name, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
