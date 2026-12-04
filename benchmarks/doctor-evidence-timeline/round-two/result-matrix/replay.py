"""Run the sealed result matrix using the existing authenticated Chromium judge."""

import argparse
import hashlib
import json
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent


def verify(path, expected):
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != expected:
        raise ValueError(f"Seal mismatch for {path.name}: {actual}")
    return actual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", required=True, help="Exact frozen application revision.")
    parser.add_argument("--output", required=True, type=Path)
    options = parser.parse_args()
    manifest = HERE / "SHA256SUMS"
    hashes = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        expected, name = line.split(maxsplit=1)
        hashes[name] = verify(HERE / name, expected)
    if set(hashes) != {"protocol.json", "replay.py"}:
        raise ValueError("Incomplete matrix seal")

    protocol = json.loads((HERE / "protocol.json").read_text(encoding="utf-8"))
    harness = HERE.parent / "independent" / "replay.py"
    verify(harness, protocol["harness_sha256"])
    run_case = run_path(str(harness))["replay_case"]
    browser_tools = run_case.__globals__
    original_form = browser_tools["followup"]
    original_reference = browser_tools["citation_reference"]
    original_grade = browser_tools["findings"]
    templates = {row["id"]: row["form_items"] for case in protocol["cases"] for row in case["questionnaires"]
                 if "form_items" in row}

    def questionnaire(text, **fields):
        form = original_form(text, **fields)
        if items := templates.get(fields["identifier"]):
            form["resource"]["item"] = items
        return form

    def reference(kind, row):
        if field := row.get("citation_field"):
            return f"v1:QuestionnaireResponse/{row['id']}.{field}@{row['version']}"
        return original_reference(kind, row)

    def grade(step, evidence, fixtures, stale):
        checks = original_grade(step, evidence, fixtures, stale)
        if extra := step.get("excluded_text"):
            checks["no_excluded_field_visible"] = all(value not in evidence["visible_result"] for value in extra)
        return checks

    browser_tools.update(followup=questionnaire, citation_reference=reference, findings=grade)
    with (
        TemporaryDirectory(prefix="doctor-result-matrix-") as temp,
        sync_playwright() as playwright,
        playwright.chromium.launch() as chromium,
    ):
        cases = [run_case(chromium, protocol, case, Path(temp) / f"{case['id']}.sqlite") for case in protocol["cases"]]
        steps = [step for case in cases for step in case["steps"]]
        report = {
            "build": options.build,
            "protocol_sha256": hashes["protocol.json"],
            "harness_sha256": protocol["harness_sha256"],
            "chromium": chromium.version,
            "passed": sum(step["passed"] for step in steps),
            "total": len(steps),
            "cases": cases,
        }
    options.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{report['passed']}/{report['total']}")


if __name__ == "__main__":
    main()
