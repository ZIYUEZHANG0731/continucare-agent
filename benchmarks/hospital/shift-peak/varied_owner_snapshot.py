"""Exercise response sizes when each hospital-bound case has a different eligible roster."""

import argparse
import json
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import peak
from snapshot_wire import size_report

from continucare_v2.discharge import hospital_namespace
from continucare_v2.pilot_store import PilotStore, local_day

HOSPITAL = "http://127.0.0.1:19881/fhir"


def snapshot(root, shared):
    database = root / f"varied-{shared}.sqlite"
    store = PilotStore(database)
    doctor = peak.actor(store, "doctor", "合成固定签发医师")
    nurse = peak.actor(store, "nurse", "合成当前护士")
    terminal = peak.actor(store, "terminal", "合成观察终端")
    roster = [peak.actor(store, "nurse" if index % 2 else "doctor", "合成院内医护" + str(index))
              for index in range(60)]
    namespace = hospital_namespace(HOSPITAL)
    appointment = (local_day() + timedelta(days=5)).isoformat()
    rng = Random(20261203)
    for index in range(480):
        subject = "SYNTHETIC-SUBJECT-" + str(index)
        authority = None
        if index >= shared:
            authority = {"namespace": namespace, "subject": subject, "fingerprint": sha256(subject.encode()).hexdigest(),
                         "slot": {"day": appointment, "time": "09:40", "place": "合成门诊"},
                         "reference": "SYN-APP-" + str(index), "pinned": True}
            for participant in (doctor, nurse, *rng.sample(roster, k=5)):
                store.set_hospital_scope(participant.id, namespace, subject, "合成患者" + str(index))
        store.publish(doctor.token, {"kind": "check-appointment", "appointment": appointment,
                                    "label": "合成随访", "instruction": "合成安排。", "provenance": "合成签署",
                                    "contact": "合成科室"}, uuid4().hex, authority, nurse=nurse.id)
    with peak.server(database) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        response = client.get(peak.TERMINAL, headers={
            "Cookie": f"continucare_pilot={terminal.token}", "X-Continu-Actor": terminal.id, "Accept-Encoding": "identity",
        })
        response.raise_for_status()
        return {"locally_shared": shared, **size_report(response)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continucare-varied-lists-") as root:
        output = [snapshot(Path(root), shared) for shared in (0, 180)]
    args.output.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
