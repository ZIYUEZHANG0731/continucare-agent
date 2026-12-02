"""Exercise the frozen tie-break through the authenticated clinician evidence POST and a local synthetic HIS."""

import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Lock
from urllib.parse import parse_qs, urlsplit

import pytest
from frozen import new_policy as frozen_policy
from static_policy import new_policy as static_policy
from test_clinical_rag import FOLLOWUP_QUOTE, HOSPITAL_QUOTE, bundle, doc, followup
from test_followup_cadence import cadence as cadence  # noqa: PLC0414
from test_followup_cadence import team_on_controlled_clock as team_on_controlled_clock  # noqa: PLC0414
from test_followup_team import team as team  # noqa: PLC0414
from test_patient_discharge import send
from test_pilot_evidence import LOCAL_QUOTE, sources
from test_pilot_evidence import evidence_case as evidence_case  # noqa: PLC0414
from test_pilot_evidence import evidence_hospital as evidence_hospital  # noqa: PLC0414

from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_evidence_planning import EvidencePlanning

KINDS = ("record", "followup")
SCOPE = "synthetic-clinic"
QUOTES = {"record": HOSPITAL_QUOTE, "followup": FOLLOWUP_QUOTE}


class TieReviewer:
    def __init__(self, policy):
        self.policy = policy
        self.before_return = None

    def complete_json(self, _prompt, offered, *, timeout):
        assert timeout > 0 and set(offered) == {"sources", "suggested", "tool_budget", "candidates"}
        assert offered["tool_budget"] == 1
        assert all(set(row) == {"kind", "state", "requirements"} for row in offered["sources"])
        first = offered["suggested"]
        requirements = {row["kind"]: row["requirements"] for row in offered["sources"]}
        equal = [kind for kind in offered["candidates"] if kind != first and requirements[kind] == requirements[first]]
        choice = self.policy.choose(SCOPE, (first, *equal))
        if self.before_return:
            self.before_return()
        return {"retry": choice}


class HospitalEpisode:
    def __init__(self, working, script, on_read=None):
        self.script = script
        self.working = working
        self.calls = Counter()
        self.lock = Lock()
        self.on_read = on_read

    def __call__(self, method, path, payload, _headers):
        url = urlsplit(path)
        assert method == "GET" and payload is None and parse_qs(url.query)["patient"] == ["Patient/TEST-A"]
        kind = {"DocumentReference": "record", "QuestionnaireResponse": "followup"}[url.path.rsplit("/", 1)[1]]
        with self.lock:
            index = self.calls[kind]
            self.calls[kind] += 1
        if self.on_read:
            self.on_read(kind)
        result = self.script[kind][index]
        if result == "cited":
            return self.working[kind]
        if result == "unrelated":
            text = "合成交接：下次到访时请核对登记地点。"
            item = doc(text, subject="TEST-A") if kind == "record" else followup(text, subject="TEST-A")
            return 200, bundle(item)
        if result == "empty":
            return 200, {"resourceType": "Bundle", "type": "searchset", "entry": []}
        assert result == "offline"
        return 503, {}


def verified_lanes(response):
    assert response.is_success and response.headers["cache-control"] == "no-store"
    lane = sources(response.json())
    assert lane["patient"]["citations"][0]["text"] == LOCAL_QUOTE and lane["knowledge"]["citations"]
    for kind in KINDS:
        for cite in lane[kind]["citations"]:
            assert cite["reference"].startswith("v1:") and cite["text"] == QUOTES[kind]
    return lane


@pytest.mark.parametrize("arm", ("static", "frozen"))
def test_real_doctor_evidence_post(arm, request, monkeypatch):
    policy = static_policy() if arm == "static" else frozen_policy()
    reviewer = TieReviewer(policy)
    execution = EvidencePlanning(reviewer=reviewer)

    def configured_app(*args, **kwargs):
        return create_pilot_app(*args, **kwargs, evidence_planning=execution)

    monkeypatch.setattr("test_followup_team.create_pilot_app", configured_app)
    team_state, fields, working, *_ = request.getfixturevalue("evidence_case")
    patient, nurse, doctor, terminal, path, _, provision, hospital = team_state
    route = path + "/evidence"
    results = {}

    def read(script, on_read=None):
        game = HospitalEpisode(working, script, on_read)
        hospital["clinical"] = game
        return game

    def ask(game, expected_retry=None):
        lane = verified_lanes(send(doctor, route, fields))
        expected = Counter(KINDS)
        if expected_retry:
            expected[expected_retry] += 1
        assert game.calls == expected
        if expected_retry:
            policy.observe(SCOPE, expected_retry, bool(lane[expected_retry]["citations"]))
        return lane

    denied = read({})
    _, unassigned = provision("doctor", "合成非负责医生")
    with unassigned:
        for account, expected in ((patient, 403), (nurse, 403), (terminal, 403), (unassigned, 404)):
            assert send(account, route, fields).status_code == expected
    assert not denied.calls
    results["unassigned_or_wrong_role"] = {"denied": 4, "hospital_reads": 0}

    # Each observed label comes from one actual repair and its returned citations, never from the other source.
    for _ in range(8):
        game = read({"record": ("offline", "empty"), "followup": ("cited",)})
        assert ask(game, "record")["record"]["state"] == "empty"
        game = read({"record": ("cited",), "followup": ("offline", "cited")})
        assert ask(game, "followup")["followup"]["state"] == "available"
    results["history"] = {"requests": 16, "hospital_reads": 48, "observed_single_source_repairs": 16}

    retried = "record" if arm == "static" else "followup"
    for name, outcomes in (("same_mix", ("empty", "cited")), ("reversed_mix", ("cited", "empty")),
                           ("both_connected_but_unrelated", ("unrelated", "unrelated"))):
        game = read({k: ("offline", result) for k, result in zip(KINDS, outcomes, strict=True)})
        lane = ask(game, retried)
        cited = [k for k in KINDS if lane[k]["citations"]]
        assert cited == ([retried] if outcomes[KINDS.index(retried)] == "cited" else [])
        assert lane[retried]["state"] == ("available" if cited else "empty")
        results[name] = {"reads": dict(game.calls), "retried": retried, "cited": cited}

    with ExitStack() as holds:
        while execution._source_slots.acquire(blocking=False):
            holds.callback(execution._source_slots.release)
        game = read({})
        lane = verified_lanes(send(doctor, route, fields))
        assert not game.calls and all(lane[k]["state"] == "busy" and not lane[k]["citations"] for k in KINDS)
    results["full_capacity"] = {"hospital_reads": 0, "busy_sources": 2}

    with ExitStack() as holds:
        def fill_during_review():
            while execution._source_slots.acquire(blocking=False):
                holds.callback(execution._source_slots.release)

        reviewer.before_return = fill_during_review
        game = read({k: ("offline",) for k in KINDS})
        lane = verified_lanes(send(doctor, route, fields))
        assert game.calls == Counter(KINDS) and not any(lane[k]["citations"] for k in KINDS)
    reviewer.before_return = None
    results["capacity_lost_during_review"] = {"hospital_reads": 2, "repairs_dispatched": 0}

    # The plan deadline elapses while the dispatch is outstanding. The late response cannot add a citation.
    started, finish, finished = Event(), Event(), Event()

    def delay_record(kind):
        if kind == "record":
            started.set()
            assert finish.wait(5)
            finished.set()

    game = read({k: ("cited",) for k in KINDS}, delay_record)
    with monkeypatch.context() as local, ThreadPoolExecutor(1) as pool:
        local.setattr("continucare_v2.pilot_evidence.PLAN_SECONDS", .75)
        pending = pool.submit(send, doctor, route, fields)
        try:
            assert started.wait(2)
            lane = verified_lanes(pending.result(timeout=3))
            assert not lane["record"]["citations"] and lane["record"]["state"] == "offline"
            assert lane["followup"]["citations"] and game.calls == Counter(KINDS)
        finally:
            finish.set()
        assert finished.wait(2)
    results["timed_out_read"] = {"reads": dict(game.calls), "cited": ["followup"]}

    # Revoke the signed-in doctor after the first two failures and before the repair is dispatched.
    doctor_id = doctor.get("/api/visits").json()["actor"]["id"]
    deciding, proceed = Event(), Event()

    def wait_for_revocation():
        deciding.set()
        assert proceed.wait(3)

    reviewer.before_return = wait_for_revocation
    game = read({k: ("offline", "cited") for k in KINDS})
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(send, doctor, route, fields)
        try:
            assert deciding.wait(2)
            assert send(terminal, "/api/terminal/revoke", {"account": doctor_id}).is_success
        finally:
            proceed.set()
        rejected = pending.result(timeout=3)
    assert rejected.status_code == 401 and "sources" not in rejected.json()
    assert send(doctor, route, fields).status_code == 401 and game.calls == Counter(KINDS)
    results["revoked_at_decision"] = {"status": 401, "reads": dict(game.calls), "repairs": 0}
    if directory := os.environ.get("CONTINUCARE_OUTCOME_OUTPUT"):
        with (Path(directory) / (arm + ".json")).open("x", encoding="utf-8") as dest:
            dest.write(json.dumps(results, sort_keys=True, indent=2) + "\n")
