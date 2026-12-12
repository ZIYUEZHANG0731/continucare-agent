"""Replay two synthetic cases per specialty through the local pilot HTTP application."""

import argparse
import json
import re
import sys
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from continucare_v2.patient_education_bench import _serve
from continucare_v2.pilot_cadence import SHANGHAI, stamp
from continucare_v2.pilot_store import PilotStore

CATEGORIES = {"orthopedics": "RAD", "cardiology": "EC", "endocrinology": "LAB",
              "respiratory": "PF", "nephrology": "LAB"}
INTAKE = ("reason", "changes", "daily", "questions", "paper_title", "paper_text")
FIELDS = {"id", "specialty", *INTAKE, "memory", "report", "reply"}
COVERAGE = ("paper_provenance", "consented_memory", "consent_denied")
DOCTOR = "合成随访医生"
NOW = datetime(2026, 12, 3, 10, tzinfo=SHANGHAI)
DAY = NOW.date().isoformat()
PLAN = {"kind": "check-appointment", "appointment": DAY, "instruction": "核对合成复诊安排。",
        "contact": "合成护理台", "provenance": "合成纸面预约"}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def load_cases(path):
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or row.keys() != FIELDS or not all(isinstance(v, str) for v in row.values())
        or not re.fullmatch("[a-zA-Z0-9]+", row["id"]) for row in rows
    ):
        raise ValueError
    if (len({row["id"] for row in rows}) != len(rows)
            or Counter(row["specialty"] for row in rows) != dict.fromkeys(CATEGORIES, 2)):
        raise ValueError
    for code in CATEGORIES:
        cases = [row for row in rows if row["specialty"] == code]
        if not (any(row["memory"].strip() for row in cases)
                and any(row["paper_title"].strip() and row["paper_text"].strip() for row in cases)):
            raise ValueError
    return rows


def request(client, path, **fields):
    response = client.post(path, json=fields) if fields else client.get(path)
    return response.raise_for_status().json()


def check(ok):
    if not ok:
        raise ValueError


def client(origin):
    return httpx.Client(base_url=origin, headers={"Origin": origin}, trust_env=False)


@contextmanager
def team():
    with (TemporaryDirectory() as folder, patch("continucare_v2.pilot_cadence.datetime", Clock),
          patch("continucare_v2.pilot_store.datetime", Clock),
          patch("continucare_v2.pilot_store.utc_now", lambda: stamp(NOW))):
        store = PilotStore(Path(folder) / "synthetic.sqlite")
        with (_serve(store.path) as origin, client(origin) as doctor, client(origin) as nurse,
              client(origin) as terminal):
            for session, label, role in ((doctor, DOCTOR, "doctor"), (nurse, "合成随访护士", "nurse"),
                                         (terminal, "合成终端", "terminal")):
                _, code = store.issue_staff(label, role)
                request(session, "/api/login", code=code)
            yield origin, doctor, nurse, terminal, request(nurse, "/api/visits")["actor"]["id"]


def publish(doctor, nurse_id):
    visit = request(doctor, "/api/visits", label="合成患者", nurse=nurse_id, request_id=uuid4().hex, **PLAN)
    return "/api/visits/" + visit["id"]


def command(client, path, operation, state, **fields):
    if operation in ("start", "sign"):
        fields["assignment"] = request(client, path)["reply_draft_scope"]
    request(client, path + "/previsit/" + operation, revision=str(state["revision"]), version=str(state["version"]),
            round=state["round"], request_id=uuid4().hex, **fields)


def start(doctor, path, specialty):
    state = request(doctor, path + "/previsit")
    check(state["can_start"] and specialty in {p["code"] for p in state["profiles"]})
    command(doctor, path, "start", state, specialty=specialty, confirmed="1")


def invite(nurse, patient, path):
    invitation = request(nurse, path + "/deliver", revision="1", request_id=uuid4().hex)
    request(patient, "/api/invite", code=invitation["access_code"])


def replay(case, result, doctor, nurse, patient, nurse_id):
    specialty = case["specialty"]
    path = publish(doctor, nurse_id)
    form = path + "/previsit"
    result["stage"] = "start"
    start(doctor, path, specialty)
    invite(nurse, patient, path)
    opened = request(patient, form)
    profile = opened["profile"]
    check(opened["specialty"] == profile["code"] == specialty and profile["version"] == 1
          and profile["category"] == CATEGORIES[specialty] and opened["previous"] is None)

    result["stage"] = "save"
    command(patient, path, "save", opened, reason=case["reason"])
    saved = request(patient, form)
    check(saved["stage"] == "draft" and saved["intake"]["reason"] == case["reason"]
          and not request(doctor, form)["intake"])

    result["stage"] = "submit"
    fields = {name: case[name] for name in INTAKE}
    fields["remember"] = "1" if case["memory"] else ""
    report = {"kind": "none"}
    if case["paper_text"]:
        fields["paper_date"] = DAY
        report = {"kind": "paper", "title": case["paper_title"], "text": case["paper_text"], "date": DAY}
    command(patient, path, "submit", saved, **fields)
    reviewed = request(doctor, form)
    check(reviewed["stage"] == "submitted" and reviewed["can_sign"] and reviewed["specialty"] == specialty
          and all(reviewed["intake"][name] == value for name, value in fields.items()))

    result["stage"] = "sign"
    sign = {"note": "已核对合成复诊记录。", "source": report["kind"], "confirmed": "1"}
    if not case["memory"]:
        try:
            command(doctor, path, "sign", reviewed, carry="合成医生拟保留的事项。", **sign)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:
                raise
        else:
            raise ValueError("Nonempty carry was accepted without patient consent.")
        result["consent_denied"] = True
    command(doctor, path, "sign", reviewed, carry=case["memory"], **sign)
    signed = request(patient, form)["signed"]
    check(signed["author"] == DOCTOR and signed["specialty"] == specialty and signed["report"] == report
          and signed["intake_version"] == reviewed["version"] and signed["carry"] == case["memory"])
    result["paper_provenance"] = report["kind"] == "paper"

    result["stage"] = "schedule"
    request(doctor, path + "/cadence", revision="1", schedule="0", enabled="1", starts=DAY, ends=DAY,
            prompt="09:00", reminder="12:00", cutoff="17:00", threshold="2", repeat="daily")
    schedule = request(patient, path + "/cadence")["schedule"]
    check(schedule["active"] and request(patient, form)["followup"]["id"] == schedule["id"])

    result["stage"] = "report"
    checkins = path + "/checkins"
    entry = request(patient, path + "/cadence/report", revision="1", schedule=str(schedule["id"]),
                    day=DAY, trend="same", body=case["report"], request_id=uuid4().hex)["id"]
    inbox = request(nurse, checkins)
    item = inbox["entries"][0]
    check(item["id"] == entry and item["body"] == case["report"]
          and request(patient, path + "/cadence")["today"]["report_id"] == entry)

    result["stage"] = "refer"
    request(nurse, checkins + "/refer", checkin=entry, assignment=inbox["reply_draft_scope"])
    pending = request(doctor, checkins)["entries"][0]
    receipt = checkins + "/patient-signed-reply/" + entry
    check(pending["id"] == entry and pending["referred_at"] and pending["body"] == case["report"]
          and patient.get(receipt).status_code == 404)

    result["stage"] = "reply"
    request(doctor, checkins + "/reply", checkin=entry, body=case["reply"])
    answer = request(patient, receipt)
    check(answer["checkin"] == entry and answer["source"] == case["report"] and answer["author"] == DOCTOR
          and answer["body"] == case["reply"] and answer["amendment"] is None)

    result["stage"] = "memory"
    plan = {**PLAN, "appointment": (NOW.date() + timedelta(days=4)).isoformat()}
    request(doctor, path + "/revise", revision="1", was_withdrawn="0", **plan)
    start(doctor, path, specialty)
    upcoming = request(patient, form)
    previous = upcoming["previous"]
    check(upcoming["round"] != opened["round"] and upcoming["specialty"] == specialty and not upcoming["intake"])
    if case["memory"]:
        check(previous["round"] == opened["round"] and previous["specialty"] == specialty
              and previous["text"] == case["memory"])
        result["consented_memory"] = True
    else:
        check(previous is None)


def run(case):
    result = {"id": case["id"], "specialty": case["specialty"], "stage": "setup"}
    try:
        with team() as (origin, doctor, nurse, _, nurse_id), client(origin) as patient:
            replay(case, result, doctor, nurse, patient, nurse_id)
    except httpx.HTTPStatusError as exc:
        return dict(result, status="failed", error=f"http_{exc.response.status_code}")
    except (httpx.RequestError, KeyError, IndexError, TypeError, ValueError, RuntimeError) as exc:
        return dict(result, status="failed", error=type(exc).__name__)
    return dict(result, status="passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        cases = load_cases(args.cases)
    except (OSError, ValueError):
        parser.error("Expected two synthetic cases per specialty with unique IDs, including consent and paper provenance.")
    results = [run(case) for case in cases]
    passed = sum(item["status"] == "passed" for item in results)
    coverage = {name: sum(bool(item.get(name)) for item in results) for name in COVERAGE}
    by_specialty = {code: {name: sum(bool(item.get(name)) for item in results if item["specialty"] == code)
                           for name in COVERAGE} for code in CATEGORIES}
    report = {"total": len(results), "passed": passed, "failed": len(results) - passed, "coverage": coverage,
              "coverage_by_specialty": by_specialty, "results": results}
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return int(passed != len(results))


if __name__ == "__main__":
    raise SystemExit(main())
