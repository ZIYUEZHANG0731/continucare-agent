"""Reconcile refused ordinary reports once after the original work window."""

import argparse
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

import run_cli_capacity as experiment


def rows_for(db, case, request_id):
    return db.execute("SELECT id, by_patient FROM followup_checkins WHERE visit_id=? AND request_id=?",
                      (case.id, request_id)).fetchall()


async def read_receipt(client, path, headers, selector):
    status = None
    try:
        response = await client.post(path, headers=headers, json=selector)
        status = response.status_code
        value = response.json() if status == 200 else {}
        if not isinstance(value, dict):
            raise ValueError("Expected a receipt object")
        return status, value, None
    except (ValueError, httpx.TransportError) as issue:
        return status, {}, type(issue).__name__


async def recover(peak, archive, directory, fixture, original):
    ledger = {row["report"]: row for row in json.loads((directory / "report-ledger.json").read_text())}
    by_op = original["first_attempt_classification"]["by_operation"]["submit_report"]
    # The first pass rejects any mixed 503 classification before selecting cases.
    if set(by_op["classified_503"]) != {"uvicorn_concurrency"}:
        return {"eligible": 0, "reason": "No isolated outer 503 population for submit_report", "cases": []}
    path = directory / "ward.sqlite"
    checked, actions = [], []
    confirmed_ids = {}
    (directory / "service.log").rename(directory / "first-pass-service.log")
    async with experiment.cli(archive, directory) as origin, httpx.AsyncClient(
        base_url=origin, trust_env=False, timeout=12, limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
    ) as client:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as sql:
            for group in fixture:
                for work in group:
                    for key, visit in (("report", work.near), ("routine", work.routine)):
                        identity = f"R{work.round_number + 1}L{work.lane.key:02d}-{key}"
                        first_pass = ledger[identity]
                        attempts = first_pass["attempts"]
                        if not attempts or attempts[0].get("failure") != "submit_report:503:unexpected":
                            continue
                        if first_pass["lookup_state"] != "unknown" or first_pass["durable_rows"] != 0:
                            continue
                        request_id = work.keys[key]
                        checked.append(identity)
                        headers = {"Cookie": f"continucare_pilot={visit.patient.token}", "Origin": origin,
                                   "X-Continu-Actor": visit.patient.id}
                        selector = {"request_id": request_id, "action": "lookup"}
                        receipt_path = visit.api + "/checkin-receipt"
                        status, initial, lookup_error = await read_receipt(client, receipt_path, headers, selector)
                        if status != 200 or initial != {"state": "unknown"} or rows_for(sql, visit, request_id):
                            actions.append({"report": identity, "attempted": False, "precheck_status": status,
                                            "precheck_state": initial.get("state"), "precheck_error": lookup_error})
                            continue
                        delay = 0.10 + ((work.lane.key * 17 + work.round_number * 7) % 80) / 1000
                        await asyncio.sleep(delay)
                        command = {"revision": "1", "trend": "same", "body": peak.REPORT, "request_id": request_id}
                        saved_status, saved_id, error = None, None, None
                        try:
                            saved = await client.post(visit.api + "/checkins", headers=headers, json=command)
                            saved_status = saved.status_code
                            if saved_status == 201:
                                saved_id = saved.json()["id"]
                        except (KeyError, ValueError, httpx.TransportError) as issue:
                            error = type(issue).__name__
                        status, result, lookup_error = await read_receipt(client, receipt_path, headers, selector)
                        confirmed_ids[identity] = result.get("id")
                        actions.append({"report": identity, "attempted": True, "backoff_ms": round(delay * 1000),
                                        "first_status": 503, "precheck_state": "unknown", "resend_status": saved_status,
                                        "resend_error": error, "receipt_status": status, "receipt_error": lookup_error,
                                        "receipt_state": result.get("state"),
                                        "resend_receipt_matches": bool(saved_id and saved_id == result.get("id"))})
    desired = {item["report"]: item for item in actions}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as sql:
        for group in fixture:
            for work in group:
                for key, visit in (("report", work.near), ("routine", work.routine)):
                    identity = f"R{work.round_number + 1}L{work.lane.key:02d}-{key}"
                    if identity in desired:
                        rows = rows_for(sql, visit, work.keys[key])
                        desired[identity]["durable_rows"] = len(rows)
                        desired[identity]["durable_matches_receipt"] = rows == [(confirmed_ids.get(identity), visit.patient.id)]
        integrity = [value[0] for value in sql.execute("PRAGMA integrity_check")]
        foreign_keys = len(sql.execute("PRAGMA foreign_key_check").fetchall())
    fully_reconciled = sum(row.get("resend_receipt_matches", False) and row["durable_matches_receipt"]
                           for row in actions)
    return {"eligible": len(checked), "resend_attempts": sum(row["attempted"] for row in actions),
            "fully_reconciled": fully_reconciled, "sqlite_integrity": integrity, "foreign_key_errors": foreign_keys,
            "cases": actions}


async def main_run(args):
    first_measurement = experiment.measure

    async def measured(peak, base, archive, directory, fixture, pool_size):
        result = await first_measurement(peak, base, archive, directory, fixture, pool_size)
        recovered = await recover(peak, archive, directory, fixture, result)
        experiment.write_json(directory / "report-recovery.json", recovered)
        return {**result, "separate_recovery": {name: value for name, value in recovered.items() if name != "cases"}}

    args.roles = [120]
    args.pool_check = False
    with patch.object(experiment, "measure", measured):
        await experiment.compare(args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker-harness", type=Path, default=experiment.HERE.parent / "worker-capacity")
    asyncio.run(main_run(parser.parse_args()))


if __name__ == "__main__":
    main()
