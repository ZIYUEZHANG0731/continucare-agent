"""Rebuild the data-only handoff tool policy from released traces and synthetic business actions."""

import argparse
import hashlib
import json
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from continucare_v2.pilot_cadence import SHANGHAI, FollowupCadence, stamp
from continucare_v2.pilot_handoff_register import read_handoff_register
from continucare_v2.pilot_shift import read_shift_window
from continucare_v2.pilot_store import PilotStore

ROOT = Path(__file__).resolve().parents[3]
HISTORY = ROOT / "benchmarks/terminal-tool-skill/intent/exposure-control"
DIGESTS = {
    "http/report.json": "4009c7e1d2394f16289192d789b1c39f1afe73f125785fc21e969b424225994b",
    "current-hospital/evidence.json": "de006b9307e67aa8521a499b32c1699308f10504f0fce7816b3cef661827b48d",
}
RELEASE = ROOT / "continucare_v2/data/ward_handoff_skill.json"
FACTS = {"events": "transfers", "handoff_candidates": "candidates"}
TOOLS = {"window": "shift_window"}


def historical_observations():
    records = {}
    for path, digest in DIGESTS.items():
        data = (HISTORY / path).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"historical evidence changed: {path}")
        records[path] = json.loads(data)
    evidence = records["current-hospital/evidence.json"]["window_handoff_time"]
    if not evidence["event_at_is_cutoff"] or evidence["event_at_is_original_handoff"]:
        raise ValueError("released operational event no longer demonstrates a distinct clock")
    rows = []
    for case in records["http/report.json"]["arms"]["oracle"]["cases"].values():
        if case["family"] != "shift" or not case["exact_intent_fields"]:
            continue
        operations = case["http_operations"]
        if len(operations) != 1 or operations[0]["operation"] not in TOOLS:
            continue
        for field, outcome in case["facts"].items():
            if field in FACTS:
                rows.append({"intent": FACTS[field], "tool": TOOLS[operations[0]["operation"]],
                             "result": outcome, "observed_kinds": case["bounded_reader_details"]
                             .get(field, {}).get("kinds", [])})
    return rows


def probe(workspace: Path):
    """Use two business transfers and a separate outstanding contact as independent witnesses."""
    day = datetime(2027, 2, 3, 8, tzinfo=SHANGHAI)
    now = day

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    with ExitStack() as stack:
        for module in ("pilot_cadence", "pilot_store"):
            stack.enter_context(patch(f"continucare_v2.{module}.datetime", Clock))
        for module in ("pilot_store", "pilot_shift"):
            stack.enter_context(patch(f"continucare_v2.{module}.utc_now", lambda: stamp(now)))
        store = PilotStore(workspace / "synthetic.sqlite")
        cadence = FollowupCadence(store)

        def staff(role, name):
            account, code = store.issue_staff("合成" + name, role)
            return account, store.login(code)

        _, desk = staff("terminal", "问答终端")
        _, doctor = staff("doctor", "签发医生")
        outgoing, _ = staff("nurse", "日班")
        incoming, _ = staff("nurse", "接班")
        unavailable, _ = staff("nurse", "待转交")
        date_text = day.date().isoformat()
        plans = []
        for index, owner in enumerate((outgoing, unavailable, outgoing)):
            fields = {"label": f"合成交班核对{index}", "kind": "check-appointment", "instruction": "合成安排",
                      "provenance": "合成签发", "contact": "合成服务台", "appointment": (day + timedelta(days=4)).date().isoformat()}
            visit = store.publish(doctor, fields, uuid4().hex, nurse=owner)["id"]
            if visit is None:
                raise ValueError("synthetic plan did not return a case identifier")
            plans.append(visit)
            cadence.sign(doctor, visit, {"revision": "1", "schedule": "0", "enabled": "1", "starts": date_text,
                                        "ends": date_text, "prompt": "09:00", "reminder": "12:00", "cutoff": "17:00",
                                        "threshold": "2", "repeat": "daily"})
        now = now.replace(hour=17)
        cadence.tick()
        target, candidate, _distractor = plans
        request = uuid4().hex
        for minute, recipient, receipt in ((11, incoming, request), (43, outgoing, uuid4().hex)):
            now = now.replace(minute=minute)
            row = next(v for v in store.terminal_status(desk)["visits"] if v["id"] == target)
            store.terminal_reassign(desk, target, "nurse", recipient, row["nurse_basis"], receipt)
        store.terminal_revoke(desk, unavailable)
        start, end = date_text + "T16:55", date_text + "T17:25"
        window = read_shift_window(store, desk, start, end, namespace="")
        register = read_handoff_register(store, desk, "", start=start, end=end)
        expected = {(target, request, outgoing, incoming, stamp(now.replace(minute=11)))}
        expected_candidates = {candidate}

        def measure(rows):
            receipts = {(row.get("visit_id"), row.get("request_id"), row.get("previous_owner"),
                         row.get("new_owner"), row.get("assigned_at")) for row in rows if row.get("request_id")}
            eligible = {row["id"] for row in rows if row.get("nurse_available") is False
                        and row.get("eligible_successor") is True}
            return {"transfers": receipts == expected, "candidates": eligible == expected_candidates}

        if not all(any(event["kind"] == "open_contact" for event in case["events"]) for case in window["cases"]):
            raise ValueError("operational contact contrast was not reproduced")
        if {case["id"] for case in window["cases"]} != set(plans):
            raise ValueError("probe needs a transferred, an eligible and a distractor case")
        return {"shift_window": measure(window["cases"]), "handoff_register": measure(register["entries"])}


def derive(history, observations):
    previous = {row["intent"]: row["tool"] for row in history}
    selected = {}
    scores = {}
    for fact in FACTS.values():
        if fact not in previous:
            raise ValueError(f"no earlier tool dispatch observed for {fact}")
        scores[fact] = {}
        for tool, measured in observations.items():
            # Passing the live distinguishing probe is mandatory. A historical false answer disqualifies
            # this particular tool/fact pairing; a correct pairing breaks ties between verified readers.
            outcomes = [r["result"] for r in history if r["intent"] == fact and r["tool"] == tool]
            scores[fact][tool] = int(measured[fact]) + outcomes.count("correct") if measured[fact] and (
                "unwarranted_answer" not in outcomes) else 0
        winners = [tool for tool, score in scores[fact].items() if score == max(scores[fact].values()) and score]
        if len(winners) != 1:
            raise ValueError(f"missing or ambiguous distinguishable source for {fact}")
        selected[fact] = winners[0]
    return {"version": "ward-handoff/1", "legacy": previous, "learned": selected,
            "evidence_sha256": DIGESTS, "historical_observations": history,
            "candidate_probes": observations, "selection_scores": scores}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify the released artifact byte for byte")
    parser.add_argument("--output", type=Path, default=RELEASE)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continucare-synthetic-ward-") as directory:
        artifact = derive(historical_observations(), probe(Path(directory)))
    encoded = json.dumps(artifact, ensure_ascii=False, indent=2) + "\n"
    if args.check:
        if args.output.read_text(encoding="utf-8") != encoded:
            raise SystemExit("released tool policy differs from this derivation")
    else:
        args.output.write_text(encoded, encoding="utf-8")
    print(json.dumps({"verified": args.check, "legacy": artifact["legacy"], "learned": artifact["learned"]}))


if __name__ == "__main__":
    main()
