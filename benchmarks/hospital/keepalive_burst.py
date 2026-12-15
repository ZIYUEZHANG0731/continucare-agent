"""Keep synthetic users connected through a real mixed read burst and paired check-in writes."""

import argparse
import asyncio
import json
import ssl
from collections import Counter, defaultdict
from contextlib import AsyncExitStack
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time
from uuid import uuid4

import httpx

from continucare_v2.pilot_store import PilotStore

from .roster_burst import COOKIE, INSTRUCTION, PROVENANCE, seed, server

# Reserve a margin before the pilot's 25 s idle expiry. This does not extend the request timeout.
KEEPALIVE_EXPIRY = 22
REQUEST_TIMEOUT = 12


def retained(before, after):
    # Holding both references prevents object-id reuse. Multiple accounts on a shared
    # stream cannot be counted as separate connections, even if all reads succeed.
    return len({id(a) for a, b in zip(before, after, strict=True) if a is not None and a is b})


def stats(rows):
    durations = sorted(t for _, t in rows)
    return {"status": dict(Counter(s for s, _ in rows)),
            "p50_ms": round(durations[ceil(len(rows) * .5) - 1] * 1000, 2),
            "p95_ms": round(durations[ceil(len(rows) * .95) - 1] * 1000, 2)}


def opening_records(store, expected):
    with store.tx() as db:
        opened = {row[0] for row in db.execute(
            "SELECT visit_id FROM visit_staffing WHERE patient_opened_at IS NOT NULL"
        )}
        audits = Counter(tuple(row) for row in db.execute(
            "SELECT actor_id,visit_id FROM access_events WHERE action='opened_plan'"
        ))
    return {
        "opened_visits": len(opened),
        "opening_audits": audits.total(),
        "openings_match": opened == {visit for _, visit in expected} and audits == Counter(expected),
    }


async def exercise(store, origin, groups, assignments, report, timings, all_active):
    async def fetch(kind, client, path, data=None, *, actor=None, opening=False):
        started = monotonic()
        headers = {"X-Continu-Actor": actor} if actor else {}
        if opening:
            headers["X-Continu-View"] = "patient-opening"
        try:
            response = await (client.get(path, headers=headers) if data is None else client.post(path, headers=headers, json=data))
        except httpx.HTTPError as exc:
            timings[kind].append((type(exc).__name__, monotonic() - started))
            return None
        timings[kind].append((str(response.status_code), monotonic() - started))
        return response if response.is_success else None

    async def batches(members, width, work):
        results = []
        for start in range(0, len(members), width):
            results.extend(await asyncio.gather(*(work(a) for a in members[start:start + width])))
        return results

    people = [(role, *row) for role in ("patient", "doctor", "nurse") for row in groups[role]]
    context = ssl.create_default_context()
    clients = {}
    login_streams = []
    issued = set()
    proofs = set()
    read_streams = {}
    async with AsyncExitStack() as stack:
        for _, account, _, _ in people:
            clients[account] = await stack.enter_async_context(httpx.AsyncClient(
                base_url=origin, headers={"Origin": origin}, trust_env=False, verify=context, timeout=REQUEST_TIMEOUT,
                limits=httpx.Limits(keepalive_expiry=KEEPALIVE_EXPIRY),
            ))

        async def login(person):
            role, account, code, _ = person
            path = "/api/invite" if role == "patient" else "/api/login"
            response = await fetch("login", clients[account], path, {"code": code})
            if response is None or response.json() != {"signed_in": True, "account": account}:
                return False
            login_streams.append(response.extensions["network_stream"])
            session = response.cookies.get(COOKIE)
            if not session or session in issued:
                return False
            issued.add(session)
            return True

        start = monotonic()
        results = await batches(people, report["login_batch"], login)
        report.update(login_seconds=round(monotonic() - start, 3), verified_logins=sum(results))
        if not all(results):
            report["first_failed_login"] = results.index(False) + 1
            return

        with store.tx() as db:
            sessions = dict(db.execute(
                "SELECT account_id,count(*) FROM account_sessions WHERE expires > ? GROUP BY account_id", (int(time()),)
            ))
        report["sessions_match"] = sessions == dict.fromkeys(clients, 1)
        report["initially_unopened"] = opening_records(store, set())["openings_match"]

        async def probe(person):
            response = await fetch("probe", clients[person[1]], "/healthz")
            if response is not None and response.json() == {"ready": True}:
                return response.extensions["network_stream"]
            return None

        reads_started = 0

        async def read(person):
            nonlocal reads_started
            reads_started += 1
            role, account, _, label = person
            expected = assignments[account]
            visit = next(iter(expected)) if role == "patient" else ""
            path = "/api/visits/" + visit if visit else "/api/visits"
            response = await fetch(role, clients[account], path, actor=account, opening=bool(visit))
            # Client-side overlap only. The server still limits active workers.
            report.setdefault("reads_started_before_first_result", reads_started)
            if response is None:
                return False
            read_streams[account] = response.extensions["network_stream"]
            body = response.json()
            if role == "patient":
                proof = body.get("plan_display_proof")
                if not isinstance(proof, str) or len(proof) != 64 or proof in proofs:
                    return False
                proofs.add(proof)
                return (body["id"], body["label"], body["revision"], body["appointment_status"],
                        body["instruction"], body["provenance"]) == (visit, label, 1, "staff", INSTRUCTION, PROVENANCE)
            return (body["actor"] == {"id": account, "label": label, "role": role}
                    and len(body["visits"]) == len(expected)
                    and {v["id"]: v["label"] for v in body["visits"]} == expected)

        staff = len(groups["doctor"])
        patients = people[:len(groups["patient"])]
        selected = min(staff, 24)
        readers = people if all_active else (people[len(patients):len(patients) + selected] + people[-selected:]
                                             + patients[:120 - 2 * selected])
        report["mixed_readers"] = dict(Counter(person[0] for person in readers))
        # Use the public readiness route to check TCP reuse without an extra account DB lookup.
        warming = monotonic()
        before = await batches(people, 96, probe)
        report["probe_seconds"] = round(monotonic() - warming, 3)
        start = monotonic()
        checks = await asyncio.gather(*(read(person) for person in readers))
        report.update(read_seconds=round(monotonic() - start, 3), verified_reads=sum(checks))
        after = await batches(people, 96, probe)
        report["retained_connections"] = retained(before, after)
        expected = {(account, next(iter(assignments[account]))) for role, account, _, _ in readers if role == "patient"}
        report.update(opening_records(store, expected))
        report["display_proofs"] = len(proofs)
        report["reads_on_original_stream"] = retained(before, [read_streams.get(person[1]) for person in people])
        if report["login_batch"] == 1:
            report["retained_from_login"] = retained(login_streams, after)

        # Deliberately reuse the same request id across patients. Both responses
        # and the stored rows must belong to the intended patient and visit.
        request_id = uuid4().hex

        async def submit(person):
            _, account, _, label = person
            visit, = assignments[account]
            fields = {"request_id": request_id, "revision": "1", "trend": "same", "body": "合成近况 " + label}
            path = f"/api/visits/{visit}/checkins"
            a, b = await asyncio.gather(*(fetch("write", clients[account], path, fields, actor=account) for _ in range(2)))
            if a is None or b is None or a.status_code != 201 or b.status_code != 201 or a.json() != b.json():
                return None
            return a.json()["id"], visit, account, request_id, fields["body"]

        pairs = await batches(patients[:160], 16, submit)
        with store.tx() as db:
            stored = {tuple(row) for row in db.execute("SELECT id,visit_id,by_patient,request_id,body FROM followup_checkins")}
        report.update(checkins=len(stored), verified_pairs=sum(row in stored for row in pairs))
        report["passed"] = (all(checks) and report["sessions_match"] and report["initially_unopened"]
                            and report["openings_match"] and len(proofs) == len(expected)
                            and report["reads_started_before_first_result"] == len(readers)
                            and report["reads_on_original_stream"] == len(readers)
                            and report["retained_connections"] == len(people)
                            and report.get("retained_from_login", len(people)) == len(people)
                            and len(stored) == len(pairs) and set(pairs) == stored)


def run(patients=160, staff=8, *, all_active=False):
    counts = {"patient": patients, "doctor": staff, "nurse": staff, "terminal": 0}
    report = {"accounts": counts, "login_batch": 1 if patients <= 160 else 24, "passed": False,
              "request_timeout_seconds": REQUEST_TIMEOUT, "keepalive_expiry_seconds": KEEPALIVE_EXPIRY}
    timings = defaultdict(list)
    with TemporaryDirectory(prefix="synthetic-keepalive-") as temp:
        database = Path(temp) / "pilot.sqlite"
        store = PilotStore(database)
        groups, assignments, _ = seed(store, counts)
        with server(database) as origin:
            asyncio.run(exercise(store, origin, groups, assignments, report, timings, all_active))
    report["requests"] = {name: stats(rows) for name, rows in timings.items()}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="3000 patients, 120 doctors and 120 nurses")
    parser.add_argument("--all-active", action="store_true", help="Schedule every account's read in one wave instead of 120")
    args = parser.parse_args()
    report = run(3000, 120, all_active=args.all_active) if args.full else run(all_active=args.all_active)
    print(json.dumps(report, indent=2))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
