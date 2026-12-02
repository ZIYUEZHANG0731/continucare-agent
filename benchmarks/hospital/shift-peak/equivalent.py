"""Compare terminal rows with local plans, bounded grants and revoked staff."""

import argparse
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from continucare_v2.pilot_store import PilotStore, local_day


def scenario(path):
    store = PilotStore(path)

    def staff(label, role):
        owner, credential = store.issue_staff("合成" + label, role)
        return owner, store.login(credential)

    doctor, doctor_token = staff("负责医生", "doctor")
    nurse, _ = staff("负责护士", "nurse")
    allowed, _ = staff("院内授权", "nurse")
    other, _ = staff("仅本地授权", "nurse")
    revoked, _ = staff("已停用", "doctor")
    _, terminal = staff("终端", "terminal")
    namespace = "synthetic-only"
    subject = "SYNTH-A"
    for person in (doctor, nurse, allowed, revoked):
        store.set_hospital_scope(person, namespace, subject, "合成预约")
    day = (local_day() + timedelta(days=7)).isoformat()
    fields = {"kind": "check-appointment", "label": "合成随访", "instruction": "合成说明",
              "provenance": "合成签发", "contact": "合成科室", "appointment": day}
    manual = store.publish(doctor_token, fields, uuid4().hex, nurse=nurse)["id"]
    authority = {"namespace": namespace, "subject": subject, "fingerprint": "synthetic-only",
                 "reference": "Appointment/SYNTH", "slot": {"day": day, "time": "09:00", "place": "合成门诊"}}
    bound = store.publish(doctor_token, fields, uuid4().hex, authority, nurse=nurse)["id"]
    store.revoke(revoked)
    return terminal, namespace, {manual: sorted((doctor, nurse, allowed, other)), bound: sorted((doctor, nurse, allowed))}


def read(root, database, token, namespace):
    script = """
import json
import sys
from pathlib import Path
from continucare_v2.pilot_store import PilotStore

db, terminal, namespace = json.load(sys.stdin)
result = PilotStore(Path(db)).terminal_status(terminal, namespace)
result.pop('as_of')
print(json.dumps(result, ensure_ascii=False))
"""
    response = subprocess.run(
        [sys.executable, "-c", script], env={**os.environ, "PYTHONPATH": str(root)},
        input=json.dumps([str(database), token, namespace]), check=True, text=True, capture_output=True,
    )
    return json.loads(response.stdout)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continucare-terminal-equivalence-") as directory:
        db = Path(directory) / "synthetic.sqlite"
        token, namespace, expected = scenario(db)
        baseline = read(args.baseline.resolve(), db, token, namespace)
        candidate = read(args.candidate.resolve(), db, token, namespace)
    assert baseline == candidate
    assert {item["id"]: item["eligible_owner_ids"] for item in candidate["visits"]} == expected
    print("Normalised terminal payloads match, with exact scoped and revoked eligibility (2 synthetic cases).")


if __name__ == "__main__":
    main()
