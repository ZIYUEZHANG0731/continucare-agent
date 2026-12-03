"""Time and verify the authenticated register reader on an isolated synthetic SQLite database."""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from continucare_v2.pilot_handoff_register import read_handoff_register
from continucare_v2.pilot_store import PilotStore

SHANGHAI = ZoneInfo("Asia/Shanghai")
START = datetime(2026, 10, 1, tzinfo=UTC)
CASES = 120


def seed(store, total):
    operator, access = store.issue_staff("合成登记终端", "terminal")
    doctor, code = store.issue_staff("合成医生", "doctor")
    publisher = store.login(code)
    nurses = [store.issue_staff(f"合成护士{x}", "nurse")[0] for x in ("甲", "乙")]
    cases = []
    for i in range(CASES):
        visit = store.publish(publisher, {
            "kind": "check-appointment", "label": f"合成随访{i:03}", "instruction": "合成安排",
            "contact": "010-55550123", "provenance": "合成演练", "appointment": (START + timedelta(days=60)).date().isoformat(),
        }, f"{i + 1:032x}", nurse=nurses[0])["id"]
        cases.append(visit)
    oracle = []
    with store.tx(write=True) as db:
        for i, visit in enumerate(cases):
            db.execute("""INSERT INTO followup_cadences VALUES (?,?,1,?,?,'2026-10-01','2026-11-30',
                          '09:00','12:00','17:00',2,1)""", (i + 1, visit, doctor, START.isoformat()))
            db.execute("""INSERT INTO followup_cadence_tasks VALUES (?,?,?,'contact','2026-10-01','合成',?,NULL,NULL)""",
                       (f"task-{i}", i + 1, visit, START.isoformat()))
        for i in range(total):
            case = i % CASES
            visit = cases[case]
            round_ = i // CASES
            sequence = i + 1
            previous, following = nurses[round_ % 2], nurses[1 - round_ % 2]
            at = START + timedelta(minutes=2 * i)
            stamp = at.isoformat(timespec="milliseconds")
            db.execute("""INSERT INTO followup_staff_transfers VALUES (?,?,?,'nurse',?,?,?,?)""",
                       (sequence, f"{sequence:032x}", visit, operator, previous, following, f"1:{sequence - CASES if round_ else 0}"))
            if i < 30:
                source = "callback_handoff" if i % 3 == 0 else "unknown"
            else:
                source = "transfer"
                db.execute("INSERT INTO followup_handoff_signatures VALUES (?,?,?,?,?)",
                           (sequence, stamp, "合成登记终端", "合成护士" + "甲乙"[round_ % 2], "合成护士" + "乙甲"[round_ % 2]))
            if source == "callback_handoff" or (source == "transfer" and i % 4 == 0):
                db.execute("INSERT INTO followup_callback_handoffs VALUES (?,?,?)", (sequence, f"task-{case}", stamp))
            oracle.append((sequence, visit, at if source != "unknown" else None, source))
        for i, visit in enumerate(cases):
            changes = (total - i + CASES - 1) // CASES
            db.execute("UPDATE visit_staffing SET nurse_id=? WHERE visit_id=?", (nurses[changes % 2], visit))
    return store.login(access), cases, oracle


def query_plans(store, desk, arguments):
    plans = []
    traced = []
    connect = store.connect

    def trace_connection(**kwargs):
        db = connect(**kwargs)
        db.set_trace_callback(lambda sql: traced.append(sql) if 'FROM followup_staff_transfers t' in sql else None)
        return db

    with patch.object(store, "connect", trace_connection):
        read_handoff_register(store, desk, "", **arguments)
    with store.tx() as db:
        for sql in traced:
            plans.append([r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql)])
    return plans


def measure(store, desk, query, expected, unknown, repeats):
    before = None
    timings = []
    plans = []
    pages = 0
    for pos in range(0, len(expected), 10):
        arguments = {**query, "before": before}
        start = perf_counter()
        result = read_handoff_register(store, desk, "", **arguments)
        if pages < 2:
            samples = [(perf_counter() - start) * 1000]
            for _ in range(repeats - 1):
                start = perf_counter()
                result = read_handoff_register(store, desk, "", **arguments)
                samples.append((perf_counter() - start) * 1000)
            timings.append(round(median(samples), 2))
            if pages == 0:
                plans = query_plans(store, desk, arguments)
        page = expected[pos:pos + 10]
        assert [(row["sequence"], row["request_id"], row["time_source"]) for row in result["entries"]] == [
            (sequence, f"{sequence:032x}", source) for sequence, _, _, source in page
        ]
        assert result["unknown_time_count"] == unknown
        before = result["next_before"]
        assert before == (page[-1][0] if pos + 10 < len(expected) else None)
        pages += 1
    assert pages >= 2
    return {"entries": len(expected), "pages": pages, "unknown_time_count": unknown,
            "p50_ms_first_second": timings, "first_page_query_plans": plans}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, choices=range(10000, 30001), default=24000, metavar="10000..30000")
    parser.add_argument("--repeats", type=int, default=9)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    with TemporaryDirectory() as folder:
        store = PilotStore(Path(folder) / "synthetic.sqlite")
        with patch("continucare_v2.pilot_store.utc_now", return_value=START.isoformat(timespec="milliseconds")), \
                patch("continucare_v2.pilot_store.local_day", return_value=START.date()):
            desk, cases, oracle = seed(store, args.rows)
        first = START + timedelta(minutes=2 * (args.rows // 4))
        last = first + timedelta(hours=1)
        window = {"start": first.astimezone(SHANGHAI).strftime("%Y-%m-%dT%H:%M"),
                  "end": last.astimezone(SHANGHAI).strftime("%Y-%m-%dT%H:%M")}
        case = [row for row in reversed(oracle) if row[1] == cases[1]]
        timed = [row for row in reversed(oracle) if row[2] and first <= row[2] < last]
        print(json.dumps({"sqlite": sqlite3.sqlite_version, "rows": args.rows, "cases": len(cases),
                          "days": ((oracle[-1][2] - START).days + 1), "repeats": args.repeats,
                          "provenance": dict(Counter(row[3] for row in oracle)), "beijing_window": window,
                          "case": measure(store, desk, {"visit": cases[1]}, case,
                                          sum(row[2] is None for row in case), args.repeats),
                          "window": measure(store, desk, window, timed, sum(row[2] is None for row in oracle), args.repeats)},
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
