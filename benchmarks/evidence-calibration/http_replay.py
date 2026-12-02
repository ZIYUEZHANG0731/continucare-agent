"""Replay synthetic source outages through the established doctor evidence POST fixture."""
import json
import os
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

import pytest
from calibration import KINDS, PROTOCOL, StrictMemory, WilsonMemory, generate, projected
from test_followup_cadence import cadence as cadence  # noqa: PLC0414 — shared pytest fixture
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414 — shared pytest fixture
from test_followup_team import team as team  # noqa: PLC0414 — shared pytest fixture
from test_patient_discharge import send
from test_pilot_evidence import evidence_case as evidence_case  # noqa: PLC0414 — shared pytest fixture
from test_pilot_evidence import evidence_hospital as evidence_hospital  # noqa: PLC0414 — shared pytest fixture
from test_pilot_evidence import sources

from continucare_v2.pilot_evidence import PilotEvidence
from continucare_v2.pilot_evidence_planning import EvidencePlanning

OUTPUT = Path(os.environ["CALIBRATION_EVIDENCE_DIR"])
PARAMS = json.loads(Path(os.environ["CALIBRATION_TRAINING"]).read_bytes())["selected"]
SPLIT = os.environ.get("CALIBRATION_HTTP_SPLIT", "final")


class OfflineReviewer(EvidencePlanning):
    """Use the existing reviewer port; the normal planner controls authority, reads and budget."""
    def __init__(self, memory):
        super().__init__(reviewer=self)
        self.memory = memory
        self.preference = None

    def complete_json(self, _prompt, offered, *, timeout):
        needs = {row["requirements"] for row in offered["sources"] if row["kind"] in offered["candidates"]}
        if len(needs) == 1 and set(offered["candidates"]) == set(KINDS):
            self.preference = self.memory.preferred()
        return {"retry": self.preference or offered["suggested"]}

    async def repair(self, plan, reads, read, verify, deadline):
        forced = [kind for kind in plan.required if reads[kind]["state"] == "offline"]
        self.preference = None
        receipts = await super().repair(plan, reads, read, verify, deadline)
        for receipt in receipts:
            parts = receipt.split(":")
            if len(parts) != 3 or parts[0] != "repair" or parts[1] not in KINDS:
                continue
            _, kind, state = parts
            if forced == [kind] and time.monotonic() < deadline:
                self.memory.observe(kind, state)
            elif kind == self.preference and state != "live":
                self.memory.discard(kind)
        return receipts


def hospital_for(event, working, calls):
    lock = Lock()

    def local_hospital(method, path, payload, _headers):
        parsed = urlsplit(path)
        query = parse_qs(parsed.query)
        assert method == "GET" and payload is None and query["patient"] == ["Patient/TEST-A"]
        index = int(parsed.path.endswith("/QuestionnaireResponse"))
        kind = KINDS[index]
        assert parsed.path.endswith(("/QuestionnaireResponse", "/DocumentReference"))
        with lock:
            calls[kind] += 1
            serial = calls[kind]
        outcome = event.initial[index] if serial == 1 else event.potential[index]
        if outcome == "offline":
            return 503, {}
        if outcome == "empty":
            return 200, {"resourceType": "Bundle", "type": "searchset", "total": 0, "entry": []}
        assert outcome in ("live", "cited")
        return working[kind]

    return local_hospital


@pytest.mark.parametrize("policy", ["fixed", "strict", "wilson"])
@pytest.mark.parametrize("mirrored", [False, True], ids=["original", "mirror"])
@pytest.mark.parametrize("family", PROTOCOL["families"])
def test_generated_episode_through_doctor_endpoint(family, mirrored, policy, request, monkeypatch):
    def make_memory():
        if policy == "fixed":
            return None
        if policy == "strict":
            return StrictMemory(time.monotonic)
        return WilsonMemory(PARAMS, time.monotonic)

    profile = EvidencePlanning() if policy == "fixed" else OfflineReviewer(make_memory())

    def service(*args, **kwargs):
        return PilotEvidence(*args, **{**kwargs, "planning": profile})

    monkeypatch.setattr("continucare_v2.pilot.PilotEvidence", service)
    case = request.getfixturevalue("evidence_case")
    team_state, fields, working, *_ = case
    _, _, doctor, _, path, *_, source = team_state
    shadow = make_memory()
    counter = Counter()
    phases = generate(SPLIT, 0, family)
    for phase, events in zip(("history", "evaluation"), phases, strict=True):
        for event_id, raw in enumerate(events):
            event = raw.oriented(mirrored)
            target, surfaces, _ = projected(event, shadow)
            calls = Counter()
            source["clinical"] = hospital_for(event, working, calls)
            with ExitStack() as stack:
                for index, status in enumerate(event.initial):
                    if status == "busy":
                        semaphore = profile._slots_by_source[KINDS[index]]
                        while semaphore.acquire(blocking=False):
                            stack.callback(semaphore.release)
                response = send(doctor, path + "/evidence", fields)
            assert response.is_success, (phase, event_id, response.status_code)
            lane = sources(response.json())
            assert lane["patient"]["citations"] and lane["knowledge"]["citations"]
            counter["requests"] += 1
            expected_calls = Counter({k: int(event.initial[i] != "busy") + int(target == i) for i,k in enumerate(KINDS)})
            assert calls == expected_calls, (phase, event_id, event.initial, calls, expected_calls)
            assert sum(calls.values()) <= 3 and max(calls.values(), default=0) <= 2
            counter["reads"] += sum(calls.values())
            counter["repairs"] += int(target is not None)
            for i,k in enumerate(KINDS):
                assert lane[k]["state"] == ("available" if surfaces[i] == "cited" else surfaces[i])
                assert bool(lane[k]["citations"]) == (surfaces[i] == "cited")
            if phase == "evaluation" and event.initial == ("offline", "offline"):
                counter["duals"] += 1
                counter["cited"] += int(any(lane[k]["citations"] for k in KINDS))
                counter["empty"] += int(any(lane[k]["state"] == "empty" for k in KINDS))
    record = {"split": SPLIT, "family": family, "mirror": mirrored, "policy": policy, "episode_index": 0, **counter}
    output = OUTPUT / f"{family}-{int(mirrored)}-{policy}.json"
    with output.open("x", encoding="utf-8") as dest:
        json.dump(record, dest, sort_keys=True)
        dest.write("\n")
