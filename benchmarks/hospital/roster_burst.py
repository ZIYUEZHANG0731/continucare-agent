"""Replay a synthetic role burst against the local pilot CLI over loopback HTTP."""

import argparse
import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
from uuid import uuid4

import httpx

from continucare_v2.pilot_store import PilotStore, local_day
from continucare_v2.store import WorkflowError

COOKIE = "continucare_pilot"
FULL = {"doctor": 120, "nurse": 120, "terminal": 12, "patient": 3000}
SMOKE = {"doctor": 2, "nurse": 2, "terminal": 2, "patient": 6}
CLINICIANS = ("doctor", "nurse")
INSTRUCTION, PROVENANCE = "合成随访安排", "合成签署"


def seed(store, counts):
    groups = {role: [] for role in counts}
    assignments, visits, setup = defaultdict(dict), {}, {}
    for role in (*CLINICIANS, "terminal"):
        for index in range(counts[role]):
            label = f"合成 {role} {index:04d}"
            account, code = store.issue_staff(label, role)
            groups[role].append((account, code, label))
            if role in CLINICIANS:
                setup[account] = store.login(code)
    appointment = (local_day() + timedelta(days=3)).isoformat()
    cases = {}
    for index in range(counts["patient"]):
        doctor, nurse = (groups[role][index % counts[role]][0] for role in CLINICIANS)
        label = f"合成病例 {index:04d}"
        visit = store.publish(setup[doctor], {
            "kind": "check-appointment", "label": label, "instruction": INSTRUCTION,
            "provenance": PROVENANCE, "contact": "010-55550123", "appointment": appointment,
        }, uuid4().hex, nurse=nurse)["id"]
        cases[visit] = (store.release_invitation(setup[nurse], visit, 1, uuid4().hex), label)
        assignments[doctor][visit] = assignments[nurse][visit] = label
        visits[visit] = (doctor, nurse)
    with store.tx() as db:
        for account, visit in db.execute("SELECT patient_id, id FROM visits"):
            code, label = cases[visit]
            groups["patient"].append((account, code, label))
            assignments[account][visit] = label
    for cookie in setup.values():
        store.logout(cookie)
    groups["patient"].sort(key=lambda identity: identity[2])
    return groups, assignments, visits


@contextmanager
def server(database, *pilot_options):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-B", "-m", "continucare_v2", "--pilot", "--pilot-bounded-http",
         "--db", str(database), "--port", str(port), *pilot_options],
        cwd=Path(__file__).resolve().parents[2], env={"PATH": os.defpath, "TMPDIR": str(database.parent)},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("server exited before readiness")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except ConnectionRefusedError:
                sleep(0.05)
        else:
            raise TimeoutError("server readiness")
        yield f"http://127.0.0.1:{port}"
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def opened_visits(store):
    with store.tx() as db:
        return {row[0] for row in db.execute("SELECT visit_id FROM visit_staffing WHERE patient_opened_at IS NOT NULL")}


async def replay(origin, store, counts, settings, report, groups, assignments, visits):
    report["stage"] = "login"
    sessions, issued = {}, set()
    async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=10) as client:
        for role, people in groups.items():
            for account, code, label in people:
                report["login_attempts"][role] += 1
                response = await client.post("/api/invite" if role == "patient" else "/api/login",
                                             json={"code": code}, headers={"Origin": origin})
                client.cookies.clear()
                report["login_statuses"][response.status_code] += 1
                if response.status_code == 200 and response.json() == {"signed_in": True, "account": account}:
                    cookie = response.cookies.get(COOKIE)
                    if cookie and cookie not in issued:
                        sessions[account] = (role, label, cookie)
                        issued.add(cookie)
                        report["verified_logins"][role] += 1
    with store.tx() as db:
        active = dict(db.execute("SELECT account_id, count(*) FROM account_sessions WHERE expires > ? GROUP BY account_id",
                                 (int(time()),)))
    report.update(active_accounts=len(active), active_session_rows=sum(active.values()),
                  sessions_match_exactly=active == dict.fromkeys(sessions, 1), pre_burst_opened=len(opened_visits(store)))
    if report["verified_logins"] != counts or not report["sessions_match_exactly"]:
        raise ValueError("login verification")

    roster = {(account, label, role, 0) for role in CLINICIANS for account, _, label in groups[role]}
    owners = sorted(account for account, *_ in roster)
    open_count, deny_count = (2, 2) if settings.smoke else (48, 12)
    patients = groups["patient"]
    opens = [(account, "patient_open", next(iter(assignments[account]))) for account, _, _ in patients[:open_count]]
    probe = opens[0][2]
    requests = [(account, "overview", None) for role in CLINICIANS for account, _, _ in groups[role][:24]]
    requests += [(account, "terminal", None) for account, _, _ in groups["terminal"]]
    requests.extend(opens)
    requests += [(account, "patient_foreign", probe) for account, _, _ in patients[open_count:open_count + deny_count]]
    report["scheduled"] = Counter(kind for _, kind, _ in requests)
    report["distinct_burst_accounts"] = len({account for account, _, _ in requests})

    def matches(account, kind, visit, body):
        role, label, _ = sessions[account]
        if kind == "patient_open":
            return (body["id"], body["label"], body["revision"], body["appointment_status"],
                    body["instruction"], body["provenance"]) == (visit, label, 1, "staff", INSTRUCTION, PROVENANCE)
        rows = body["visits"]
        if kind == "overview":
            expected = assignments[account]
            return (body["actor"] == {"id": account, "label": label, "role": role} and len(rows) == len(expected)
                    and {row["id"]: row["label"] for row in rows} == expected)
        staff = body["staff"]
        shared = "shared_owner_ids" not in body if settings.legacy else body["shared_owner_ids"] == owners
        return (shared and len(staff) == len(roster)
                and {(row["id"], row["label"], row["role"], row["revoked"]) for row in staff} == roster
                and len(rows) == len(visits) and {row["id"]: (row["doctor_id"], row["nurse_id"]) for row in rows} == visits
                and all(row["eligible_owner_ids"] == (owners if settings.legacy else None)
                        and not {"label", "instruction", "provenance", "contact"} & row.keys() for row in rows))

    report["stage"] = "burst"
    limits = httpx.Limits(max_connections=len(requests), max_keepalive_connections=0)
    async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=12, limits=limits) as client:
        async def request(account, kind, visit):
            headers = {"Cookie": f"{COOKIE}={sessions[account][2]}", "X-Continu-Actor": account}
            path = "/api/visits"
            if kind == "terminal":
                path = "/api/terminal"
                if not settings.legacy:
                    headers["X-Continu-Roster"] = "shared"
            elif visit:
                path += f"/{visit}"
                headers["X-Continu-View"] = "patient-opening"
            report["attempted"][kind] += 1
            try:
                response = await client.get(path, headers=headers)
                report["burst_statuses"][kind][response.status_code] += 1
                if kind == "terminal" and response.status_code == 200:
                    report["terminal_body_bytes"] += len(response.content)
                passed = (response.status_code == 404 if kind == "patient_foreign" else
                          response.status_code == 200 and matches(account, kind, visit, response.json()))
                report["passed" if passed else "failed"][kind] += 1
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                report["request_errors"][type(error).__name__] += 1
                report["failed"][kind] += 1

        started = monotonic()
        await asyncio.gather(*(request(*item) for item in requests))
        report["burst_seconds"] = round(monotonic() - started, 3)
    return {visit for _, _, visit in opens}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="Run the small synthetic fixture.")
    parser.add_argument("--legacy", action="store_true", help="Request expanded owner IDs on each terminal row.")
    settings = parser.parse_args()
    counts = SMOKE if settings.smoke else FULL
    scheduled = ({"overview": 4, "terminal": 2, "patient_open": 2, "patient_foreign": 2} if settings.smoke else
                 {"overview": 48, "terminal": 12, "patient_open": 48, "patient_foreign": 12})
    report = {"mode": "legacy" if settings.legacy else "shared", "stage": "seed", "targets": counts,
              "terminal_body_bytes": 0, "burst_statuses": {kind: Counter() for kind in scheduled}}
    for key in ("login_attempts", "verified_logins", "login_statuses", "attempted", "passed", "failed", "request_errors"):
        report[key] = Counter()
    try:
        with TemporaryDirectory(prefix="continucare-roster-") as folder:
            database = Path(folder) / "pilot.sqlite"
            store = PilotStore(database)
            groups, assignments, visits = seed(store, counts)
            report["stage"] = "start server"
            with server(database) as origin:
                expected = asyncio.run(replay(origin, store, counts, settings, report, groups, assignments, visits))
            report["stage"] = "durable verification"
            stored = opened_visits(store)
            report.update(durable_opened=len(stored), missing_opened=len(expected - stored),
                          unexpected_opened=len(stored - expected), stage="complete")
        report["temp_data_removed"] = not Path(folder).exists()
    except (httpx.HTTPError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, ValueError,
            WorkflowError) as error:
        report["error"] = type(error).__name__
    report["all_checks_passed"] = (
        report["stage"] == "complete" and report.get("temp_data_removed", False)
        and report["login_attempts"] == report["verified_logins"] == counts
        and report["active_accounts"] == report["active_session_rows"] == sum(counts.values())
        and report["pre_burst_opened"] == report["missing_opened"] == report["unexpected_opened"] == 0
        and report["durable_opened"] == scheduled["patient_open"]
        and report["attempted"] == report["passed"] == report["scheduled"] == scheduled
        and report["distinct_burst_accounts"] == sum(scheduled.values())
        and not report["failed"] and not report["request_errors"]
    )
    print(json.dumps(report, indent=2))
    return 0 if report["all_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
