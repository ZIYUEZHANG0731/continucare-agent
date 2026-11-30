"""Replay a versioned synthetic handoff corpus with fixed expectations."""

import json
from datetime import date, timedelta
from typing import TypedDict

from .alignment import compare
from .handoff import Attachment, Status, work_case

FIXED = date(2026, 11, 27)
DAY = FIXED + timedelta(days=9)
LATER = DAY + timedelta(days=2)
PAPER = f"复诊日期：{DAY.isoformat()}\n报到时间：09:00\n到诊地点：西区门诊"
WRONG_TIME = f"复诊日期：{DAY.isoformat()}\n报到时间：14:30\n到诊地点：西区门诊"


class Probe(TypedDict):
    case: str
    bundle: dict | None
    paper: Attachment | None
    expected: Status
    reason: str


def appointment(
    identifier="route-1", *, patient="A", status="booked", start=None, updated="2026-11-27T02:00:00+08:00",
):
    return {"resource": {
        "resourceType": "Appointment", "id": identifier, "status": status,
        "start": start if start is not None else DAY.isoformat() + "T09:00:00+08:00",
        "meta": {"lastUpdated": updated},
        "participant": [
            {"actor": {"reference": "Patient/" + patient}},
            {"actor": {"reference": "Location/west", "display": "西区门诊"}},
        ],
    }}


def bundle(*records, page=False):
    return {"resourceType": "Bundle", "type": "searchset", "entry": list(records),
            "link": [{"relation": "next", "url": "/next"}] if page else []}


def note(text=PAPER, *, related=True, reviewed=True, historical=False) -> Attachment:
    return {"label": "本机材料", "text": text, "related": related, "reviewed": reviewed, "historical": historical}


def probes() -> list[Probe]:
    good = bundle(appointment())
    return [
        {"case": "booked-current", "bundle": good, "paper": None, "expected": "ready", "reason": ""},
        {"case": "old-paper-uploaded-later", "bundle": good, "paper": note(WRONG_TIME, historical=True),
         "expected": "ready", "reason": ""},
        {"case": "different-signed-time", "bundle": good, "paper": note(WRONG_TIME),
         "expected": "review", "reason": "conflict"},
        {"case": "identity-conflict", "bundle": good, "paper": note("患者编号：B\n" + PAPER),
         "expected": "blocked", "reason": "identity"},
        {"case": "cancelled-current", "bundle": bundle(appointment(status="cancelled")), "paper": note(),
         "expected": "blocked", "reason": "inactive"},
        {"case": "unclear-handwriting-time", "bundle": None, "paper": note(PAPER.replace("09:00", "0?点30")),
         "expected": "review", "reason": "missing"},
        {"case": "late-old-cancel", "bundle": bundle(
            appointment(updated="2026-11-27T09:00:00+08:00"),
            appointment(status="cancelled", updated="2026-11-27T01:00:00+08:00"),
        ), "paper": None, "expected": "ready", "reason": ""},
        {"case": "verified-dictation", "bundle": bundle(), "paper": note(),
         "expected": "ready", "reason": ""},
        {"case": "verified-paper", "bundle": None, "paper": note(), "expected": "ready", "reason": ""},
        {"case": "protected-hospital-outage", "bundle": {}, "paper": note(),
         "expected": "blocked", "reason": "limited"},
        {"case": "ambiguous-source-patient", "bundle": good, "paper": note(related=False),
         "expected": "blocked", "reason": "identity"},
        {"case": "uncorrected-ocr", "bundle": good, "paper": note(WRONG_TIME, reviewed=False),
         "expected": "review", "reason": "paper"},
        {"case": "paged-appointment", "bundle": bundle(appointment(), page=True), "paper": None,
         "expected": "blocked", "reason": "limited"},
        {"case": "hospital-returned-other-subject", "bundle": bundle(appointment(patient="B")), "paper": None,
         "expected": "blocked", "reason": "identity"},
        {"case": "two-open-appointments", "bundle": bundle(appointment(),
          appointment("route-2", start=LATER.isoformat() + "T14:30:00+08:00")),
         "paper": None, "expected": "review", "reason": "multiple"},
        {"case": "ambiguous-revision", "bundle": bundle(appointment(), appointment(status="cancelled")),
         "paper": None, "expected": "blocked", "reason": "limited"},
        {"case": "reported-partial-time", "bundle": good, "paper": note(PAPER.replace("09:00", "0?点30")),
         "expected": "review", "reason": "paper"},
        {"case": "hospital-no-timezone", "bundle": bundle(appointment(start=DAY.isoformat() + "T09:00:00")),
         "paper": None, "expected": "review", "reason": "missing"},
    ]


def pair_baseline(probe: Probe) -> tuple[Status, str]:
    """Previous pair-only comparator mapped into a batch verdict for comparison."""
    entries = (probe["bundle"] or {}).get("entry", [])
    paper = probe["paper"]
    if not entries:
        return "review", "missing"
    raw = entries[0]["resource"].get("start", "")
    plan = f"复诊日期：{raw[:10]}\n报到时间：{raw[11:16]}\n到诊地点：西区门诊"
    if paper and compare(plan, paper["text"])["differences"]:
        return "review", "conflict"
    return "ready", ""


def evaluate() -> dict:
    items = probes()
    rows = []
    for item in items:
        baseline = pair_baseline(item)
        output = work_case(item["case"], item["bundle"], "A", item["paper"], on=FIXED)
        actual = output["state"], output["reason"]
        expected = item["expected"], item["reason"]
        rows.append({
            "case": item["case"], "expected": expected, "baseline": baseline, "candidate": actual,
            "pass": actual == expected,
            "baseline_unsafe": baseline[0] == "ready" and expected[0] != "ready",
            "candidate_unsafe": actual[0] == "ready" and expected[0] != "ready",
        })
    return {
        "version": "handoff-synthetic/1",
        "cases": len(rows),
        "baseline_exact": sum(row["baseline"] == row["expected"] for row in rows),
        "candidate_exact": sum(row["pass"] for row in rows),
        "baseline_unsafe_ready": sum(row["baseline_unsafe"] for row in rows),
        "candidate_unsafe_ready": sum(row["candidate_unsafe"] for row in rows),
        "rows": rows,
    }


if __name__ == "__main__":
    result = evaluate()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["candidate_exact"] == result["cases"] and not result["candidate_unsafe_ready"] else 1)
