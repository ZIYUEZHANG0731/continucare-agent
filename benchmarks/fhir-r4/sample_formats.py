"""Count attachment formats and resource types in an independently generated synthetic FHIR export."""

import argparse
import json
from collections import Counter
from pathlib import Path


def summarize(directory):
    resources = Counter()
    document_types = Counter()
    attachment_types = Counter()
    bundles = sorted(directory.glob("*.json"))
    patient_bundles = 0
    for path in bundles:
        entries = json.loads(path.read_text(encoding="utf-8"))["entry"]
        patients = 0
        for entry in entries:
            resource = entry["resource"]
            kind = resource["resourceType"]
            resources[kind] += 1
            if kind == "Patient":
                patients += 1
            if kind == "DocumentReference":
                document_types.update(item["code"] for item in resource["type"]["coding"])
                attachment_types.update(item["attachment"]["contentType"] for item in resource["content"])
        patient_bundles += int(patients > 0)
    if not patient_bundles:
        raise ValueError("No synthetic patient bundles found in the export directory.")
    return {
        "files": len(bundles), "patient_bundles": patient_bundles,
        "documents": resources["DocumentReference"], "appointments": resources["Appointment"],
        "questionnaires": resources["QuestionnaireResponse"],
        "mime_types": dict(attachment_types), "code_counts": dict(document_types),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Synthea output/fhir directory")
    print(json.dumps(summarize(parser.parse_args().directory), sort_keys=True))
