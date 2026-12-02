"""Replay callback register semantics and measure SQL on disposable synthetic SQLite."""

import argparse
import json
import math
import random
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch
from uuid import uuid4

from continucare_v2 import pilot
from continucare_v2 import pilot_callback_register as register
from continucare_v2.pilot_cadence import FollowupCadence, stamp
from continucare_v2.pilot_store import PilotStore

ROOT = Path(__file__).resolve().parent
APP = ROOT / "app"
sys.path[:0] = [str(APP / "benchmarks/terminal-tool-skill" / rel) for rel in ("frozen/v2", "independent/round2")]
from fixture_base import Clock, Ward
from fixtures import make_ward

BASE = Path(register.__file__).read_text()
INLINE = BASE.replace("WITH scoped AS (", "WITH scoped AS NOT MATERIALIZED (")
POINT = BASE.replace(
    "LEFT JOIN scoped replacement ON replacement.id=later.replacement_id AND replacement.task_id=b.task_id",
    """LEFT JOIN followup_cadence_callbacks replacement ON replacement.rowid=(
                    SELECT sequence FROM scoped WHERE id=later.replacement_id AND task_id=b.task_id
                )""",
).replace(
    "LEFT JOIN scoped previous ON previous.id=earlier.original_id AND previous.task_id=b.task_id",
    """LEFT JOIN followup_cadence_callbacks previous ON previous.rowid=(
                    SELECT sequence FROM scoped WHERE id=earlier.original_id AND task_id=b.task_id
                )""",
)
POINT_HINTED = POINT.replace("WITH scoped AS (", "WITH scoped AS NOT MATERIALIZED (")
SOURCE = "0841af09fb4321488e80dd9d01bac437bf6a9099"
DAY = "2026-12-09"
NEXT_DAY = "2026-12-10"
PATH = "/api/team/callback-register"
InheritedWard = make_ward(Ward, Clock, PilotStore, FollowupCadence, stamp)


class ReplayWard(InheritedWard):
    def book_request(self, visit, day, time):
        task = self.contact(visit)
        return {"task": task["id"], "time": day + "T" + time, "request_id": uuid4().hex, "basis": task["basis"]}

    def book_with_id(self, visit, day, time):
        payload = self.book_request(visit, day, time)
        result = self.api("day", f"/api/visits/{visit}/cadence/callback", payload)
        assert result["saved"] and self.contact(visit)["active_booking"] == payload["request_id"]
        return payload["request_id"]

    def create_semantic_cases(self):
        self.manual = self.publish()
        self.hospital = self.publish(hospital=True)
        for visit in (self.manual, self.hospital):
            self.schedule_at(visit, DAY, "13:00")
        self.move(DAY, "13:20", tick=True)
        for visit in (self.manual, self.hospital):
            self.attempt(visit, "no_answer")
        ids = [self.book_with_id(self.manual, DAY, f"17:{minute:02d}") for minute in range(13)]
        after = self.book_with_id(self.manual, NEXT_DAY, "00:01")
        task = self.contact(self.manual)
        result = self.api("day", f"/api/visits/{self.manual}/cadence/action", {
            "task": task["id"], "outcome": "contacted", "request_id": uuid4().hex, "basis": task["basis"],
            "message": "", "completed_booking": after,
        })
        assert result["saved"]
        self.live_bookings = ids, after, self.book_with_id(self.hospital, DAY, "18:05")

    def read(self, actor, visit, day=DAY, before=""):
        return self.people[actor][1].get(PATH, params={"visit": visit, "day": day, "before": before})


def function(text):
    scope = vars(register).copy()
    # Source is the digest-checked Git archive plus fixed local substitutions.
    exec(compile(text, "<isolated-callback-query>", "exec"), scope)  # noqa: S102
    return scope["read_callback_register"]


def sql(text):
    found = re.search(r'f"""(WITH scoped AS.+?)""", params', text, flags=re.DOTALL)
    assert found
    return found[1].replace("{BOOKING_SCOPE}", register.BOOKING_SCOPE).replace("{SAME_SUBJECT}", register.SAME_SUBJECT)


def synthetic_id(case, day, booking=0):
    return f"{case + 1000:08x}{day:08x}{booking:08x}" + "1" * 8


def timeseries(ward, visits, analyze):
    """Purpose-built SQL fixture skips unrelated clinical and login writes."""
    first_day = date.fromisoformat(DAY)
    doctor, nurse = ward.people["doc"][0], ward.people["day"][0]
    db = PilotStore(ward.database)
    samples = {}
    callbacks = 0
    with db.tx(write=True) as conn:
        namespace = conn.execute("SELECT namespace FROM hospital_plan_sources WHERE visit_id=?", (ward.hospital,)).fetchone()[0]
        for i in range(visits + 2):
            pattern = i % 4 if i < visits else i - visits
            # Valid fixed-length IDs with distinct short prefixes.
            visit, patient = f"{i + 1000:012x}" + "7" * 20, f"{i + 1000:012x}" + "8" * 20
            conn.execute("INSERT INTO accounts VALUES (?,?,?, ?,NULL)", (patient, "合成病例", "patient", patient))
            conn.execute("INSERT INTO visits VALUES (?,?,?,?,?,?,2,0,?,?,?)",
                         (visit, "合成随访", doctor, doctor, patient, "合成门诊", "2025-12-01T00:00:00.000+00:00", visit, visit))
            conn.execute("INSERT INTO visit_staffing(visit_id,nurse_id) VALUES (?,?)", (visit, nurse))
            conn.executemany("INSERT INTO plans VALUES (?,?,?,?,?,?,?)", ((visit, rev, "合成", "合成", "check-appointment", DAY,
                                                                          "2025-12-01T00:00:00.000+00:00") for rev in (1, 2)))
            if pattern:
                for rev in (1, 2):
                    subject = "new" if pattern == 2 and rev == 2 else "same"
                    conn.execute("INSERT INTO hospital_plan_sources VALUES (?,?,?,?,?)", (visit, rev, namespace, subject, "{}"))
            tasks, each = (366, 12) if i == visits else (1, 1400) if i == visits + 1 else (4, 4)
            conn.execute("""INSERT INTO followup_cadences
                         (visit_id,revision,doctor_id,signed_at,starts,ends,prompt,reminder,cutoff,threshold,enabled)
                         VALUES (?,2,?,'x',?,?,'08:00','09:00','11:00',2,0)""", (visit, doctor, DAY, DAY))
            cadence = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            for j in range(tasks):
                day = first_day - timedelta(days=j)
                task = f"{i + 1000:08x}{j:08x}" + "9" * 16
                conn.execute("""INSERT INTO followup_cadence_tasks VALUES
                              (?,?,?, 'contact', ?, 'synthetic', 'x', 'x', 'contacted')""", (task, cadence, visit, day.isoformat()))
                bookings = []
                for k in range(each):
                    booking = synthetic_id(i, j, k)
                    hour, minute = (23, 59) if k % 4 == 0 else (16, 15)
                    slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=register.SHANGHAI)
                    if k % 4 == 0:
                        slot += timedelta(minutes=2)
                    bookings.append((booking, task, nurse, "2025-12-01T00:00:00.000+00:00",
                                     slot.astimezone(UTC).isoformat(timespec="milliseconds")))
                conn.executemany("INSERT INTO followup_cadence_callbacks VALUES (?,?,?,?,?)", bookings)
                callbacks += len(bookings)
                conn.executemany("INSERT INTO followup_callback_booking_plans VALUES (?,?,?)",
                                 ((booking, visit, (1 if k % 3 == 0 else 2)) for k, (booking, *_) in enumerate(bookings) if k % 7 != 0))
                conn.executemany("INSERT INTO followup_callback_booking_replacements VALUES (?,?)",
                                 ((a[0], b[0]) for k, (a, b) in enumerate(pairwise(bookings)) if k % 4 == 0))
                if not j and (i < 12 or i >= visits):
                    last = bookings[-1][0]
                    action = f"{i + 1000:012x}" + "2" * 20
                    conn.execute("INSERT INTO followup_cadence_actions VALUES (?,?,?,?,?, '')",
                                 (action, task, nurse, "contacted", bookings[-1][-1]))
                    conn.execute("INSERT INTO followup_callback_booking_completions VALUES (?,?)", (last, action))
            if i < 12 or i >= visits:
                samples[i] = visit
        # Integrity fixtures put foreign or unproven neighbors outside the projected scope.
        conn.executemany("INSERT INTO followup_callback_booking_replacements VALUES (?,?)", [
            (synthetic_id(0, 0, 1), synthetic_id(0, 1, 2)),
            (synthetic_id(2, 0, 2), synthetic_id(2, 0, 3)),
            (synthetic_id(0, 0, 2), synthetic_id(1, 0, 3)),
        ])
        if analyze:
            conn.execute("ANALYZE")
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    return samples, callbacks


def params(visit, day, before=""):
    start = datetime.combine(date.fromisoformat(day), datetime.min.time(), register.SHANGHAI)
    return {"visit": visit, "start": start.astimezone(UTC).isoformat(timespec="milliseconds"),
            "end": (start + timedelta(days=1)).astimezone(UTC).isoformat(timespec="milliseconds"),
            "before": before, "limit": 11}


def row_query(conn, query, fields):
    return [tuple(row) for row in conn.execute(query, fields)]


def http_cases(ward):
    ids, after, hospital = ward.live_bookings
    cases = [
        ("same_day_first", "terminal", ward.manual, DAY, "", 200),
        ("same_day_second", "terminal", ward.manual, DAY, ids[-10], 200),
        ("next_day", "terminal", ward.manual, NEXT_DAY, "", 200),
        ("wrong_day_cursor", "terminal", ward.manual, DAY, after, 200),
        ("wrong_case_cursor", "terminal", ward.manual, DAY, hospital, 200),
        ("assigned_nurse", "day", ward.manual, DAY, "", 200),
        ("other_nurse", "evening", ward.manual, DAY, "", 404),
        ("hospital_terminal", "terminal", ward.hospital, DAY, "", 200),
        ("hospital_assigned", "day", ward.hospital, DAY, "", 200),
        ("hospital_denied", "evening", ward.hospital, DAY, "", 404),
        ("invalid_day", "terminal", ward.manual, "2026-02-31", "", 400),
    ]
    return cases


def real_contract(ward, versions):
    cases = http_cases(ward)

    def replay(arms):
        results = {}
        for mode, implementation in arms.items():
            with patch.object(pilot, "read_callback_register", implementation):
                answers = {}
                for key, actor, visit, day, before, status in cases:
                    reply = ward.read(actor, visit, day, before)
                    assert reply.status_code == status, (key, reply.status_code)
                    answers[key] = reply.json()
                results[mode] = answers
        for result in results.values():
            assert result == results["base"]
        return results["base"]

    new = replay(versions)
    ids, after, hospital = ward.live_bookings
    first, second, next_day = (new[key] for key in ("same_day_first", "same_day_second", "next_day"))
    assert [row["id"] for row in first["entries"]] == ids[:2:-1] and first["next_before"] == ids[-10]
    assert [row["id"] for row in second["entries"]] == ids[2::-1] and second["next_before"] is None
    assert first["entries"][0]["replaced_by"] == after
    assert next_day["entries"][0]["replaces"] == ids[-1] and next_day["entries"][0]["completed_at"]
    assert new["wrong_day_cursor"]["entries"] == new["wrong_case_cursor"]["entries"] == []
    assert new["hospital_terminal"]["entries"][0]["id"] == hospital

    # Reopen a minimal copy of the old schema through the real store migration.
    store = PilotStore(ward.database)
    with store.tx(write=True) as db:
        db.execute("ALTER TABLE followup_callback_booking_plans RENAME TO synthetic_saved_plans")
        db.execute("ALTER TABLE followup_callback_booking_completions RENAME TO synthetic_saved_completions")
    try:
        PilotStore(ward.database)
        old = replay(versions)
        assert len(old["same_day_first"]["entries"]) == 10
        assert old["next_day"]["entries"][0]["completed_at"] is None
        assert old["hospital_terminal"]["entries"] == old["hospital_assigned"]["entries"] == []
    finally:
        with store.tx(write=True) as db:
            for table in ("plans", "completions"):
                db.execute(f"DROP TABLE followup_callback_booking_{table}")
                db.execute(f"ALTER TABLE synthetic_saved_{table} RENAME TO followup_callback_booking_{table}")
    ward.transfer(ward.manual, "nurse", "evening")
    for implementation in versions.values():
        with patch.object(pilot, "read_callback_register", implementation):
            assert ward.read("day", ward.manual).status_code == 404
            assert ward.read("evening", ward.manual).json() == first
    return {"live_and_old_schema_each": len(cases), "tested": [row[0] for row in cases],
            "after_reassignment": {"former_nurse": 404, "current_nurse": 200}}


def samples_for(conn, visits):
    source = sql(BASE)
    tasks = {
        "common_hit": [params(visits[i], DAY) for i in range(12)],
        "common_no_result": [params(visits[i], "2026-05-02") for i in range(12)],
    }
    for kind, visit in zip(("long_multiday", "crowded_one_day"), list(visits.values())[-2:]):
        rows = row_query(conn, source, params(visit, DAY))
        assert len(rows) == 11
        tasks[kind + "_first"] = [params(visit, DAY)]
        tasks[kind + "_second"] = [params(visit, DAY, rows[9][0])]
        tasks[kind + "_none"] = [params(visit, "2022-01-01")]
    return tasks


def stats(values):
    values = sorted(values)
    return {"n": len(values), "p50_ms": round(median(values) / 1e6, 4),
            "p95_ms": round(values[math.ceil(len(values) * 0.95) - 1] / 1e6, 4)}


def paired(samples, names, fn, iterations, *, reverse=False):
    rng = random.Random(640)
    results = {}
    for label, fields in samples.items():
        values = {arm: [] for arm in names}
        for i in range(iterations + 3):
            call = fields[rng.randrange(len(fields))]
            order = names if (i + reverse) % 2 == 0 else names[::-1]
            for arm in order:
                start = perf_counter_ns()
                fn(arm, call)
                delta = perf_counter_ns() - start
                if i >= 3:
                    values[arm].append(delta)
        results[label] = {name: stats(timings) for name, timings in values.items()}
    return results


def check_neighbor_scope(conn, visits, query):
    cases = ((0, (1, 2)), (2, (2,)), (1, (3,)))
    rows = {}
    for i, bookings in cases:
        by_id = {row["id"]: row for row in conn.execute(query, params(visits[i], DAY))}
        for k in bookings:
            identity = synthetic_id(i, 0, k)
            assert identity in by_id
            rows[identity] = by_id[identity]
    assert all(rows[synthetic_id(0, 0, k)]["replaced_by"] is None for k in (1, 2))
    assert rows[synthetic_id(2, 0, 2)]["replaced_by"] is None
    assert rows[synthetic_id(1, 0, 3)]["replaces"] is None


def measure(ward, visits, iterations, versions, *, reverse):
    store = PilotStore(ward.database)
    queries = {key: sql(src) for key, src in versions.items()}
    with closing(store.connect()) as conn:
        tasks = samples_for(conn, visits)
        matches = {}
        for label, samples in tasks.items():
            matches[label] = [len(row_query(conn, queries["base"], values)) for values in samples]
            for name, query in queries.items():
                for fields in samples:
                    assert row_query(conn, query, fields) == row_query(conn, queries["base"], fields), name
        for query in queries.values():
            check_neighbor_scope(conn, visits, query)
        plans = {name: {label: [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query, calls[0])]
                        for label, calls in tasks.items()} for name, query in queries.items()}
        sql_timing = paired(tasks, tuple(queries), lambda arm, call: row_query(conn, queries[arm], call), iterations, reverse=reverse)
    return {"row_counts": matches, "pointer_scope_checks": 4, "plan": plans, "sql": sql_timing}


def measure_reads(ward, visits, iterations, versions, *, reverse):
    store = PilotStore(ward.database)
    with closing(store.connect()) as conn:
        rows = samples_for(conn, visits)
    http = {label: [(fields["visit"], "2022-01-01" if label.endswith("_none")
                     else ("2026-05-02" if label == "common_no_result" else DAY), fields["before"]) for fields in calls]
            for label, calls in rows.items()}
    expected = {}
    for calls in http.values():
        for call in calls:
            expected[call] = ward.read("terminal", *call).json()
    values = {label: {arm: [] for arm in versions} for label in http}
    order = tuple(versions)
    rng = random.Random(641)
    for label, calls in http.items():
        for i in range(iterations + 3):
            call = calls[rng.randrange(len(calls))]
            for arm in (order if (i + reverse) % 2 == 0 else order[::-1]):
                with patch.object(pilot, "read_callback_register", versions[arm]):
                    start = perf_counter_ns()
                    reply = ward.read("terminal", *call)
                    payload = reply.json()
                    delta = perf_counter_ns() - start
                assert reply.status_code == 200 and payload == expected[call], (arm, label)
                if i >= 3:
                    values[label][arm].append(delta)
    return {label: {arm: stats(times) for arm, times in arms.items()} for label, arms in values.items()}


def measure_writes(ward, versions, iterations, *, reverse):
    ward.move(DAY, "08:00")
    targets = {mode: ward.publish() for mode in versions}
    for visit in targets.values():
        ward.schedule_at(visit, DAY, "13:00")
    ward.move(DAY, "13:20", tick=True)
    for visit in targets.values():
        ward.attempt(visit, "no_answer")
    names = tuple(versions)
    values = {name: [] for name in names}
    for i in range(iterations + 3):
        for name in (names if (i + reverse) % 2 == 0 else names[::-1]):
            visit = targets[name]
            packet = ward.book_request(visit, DAY, "17:15")
            with patch.object(pilot, "read_callback_register", versions[name]):
                start = perf_counter_ns()
                reply = ward.api("day", f"/api/visits/{visit}/cadence/callback", packet)
                delta = perf_counter_ns() - start
            assert reply["saved"] and ward.contact(visit)["active_booking"] == packet["request_id"]
            if i >= 3:
                values[name].append(delta)
    store = PilotStore(ward.database)
    with closing(store.connect()) as conn:
        tallies = {name: conn.execute("""SELECT count(*)
                         FROM followup_cadence_callbacks b JOIN followup_cadence_tasks t ON b.task_id=t.id
                         WHERE t.visit_id=?""", (visit,)).fetchone()[0] for name, visit in targets.items()}
    assert set(tallies.values()) == {iterations + 3}
    return {"same_schema_and_writer_code": True, "persisted_per_arm": tallies,
            "booking_http": {name: stats(timings) for name, timings in values.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--visits", type=int, default=3500)
    parser.add_argument("--iterations", type=int, default=100)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--http-iterations", type=int, default=40)
    parser.add_argument("--analyze", action="store_true", help="Test persisted query planner statistics")
    parser.add_argument("--reverse", action="store_true", help="Reverse which arm runs first")
    parser.add_argument("--verify-sqlite-with", type=Path, help="Optional second Python executable for SQL-only equivalent replay")
    args = parser.parse_args()
    archival_digest = '0f74717765230c50080169abd6ee9b09c45517bcc88dab170e92b05379dae4c8'
    if sha256(BASE.encode()).hexdigest() != archival_digest:
        parser.error("archive the release in app/ before running")
    if args.visits < 12 or min(args.iterations, args.http_iterations) < 1:
        parser.error("use at least 12 visits and one measured iteration")
    versions = {"base": BASE, "inline": INLINE, "point_hinted": POINT_HINTED, "point": POINT}
    app_versions = {key: function(versions[key]) for key in ("base", "point")}
    assert BASE != INLINE
    run_started = perf_counter_ns()
    with TemporaryDirectory(prefix="callback-capacity-") as directory:
        ward = ReplayWard(Path(directory), day=DAY, population=12)
        with ward.online(seed=False):
            ward.create_semantic_cases()
            http = real_contract(ward, {key: function(src) for key, src in versions.items()})
            writes = measure_writes(ward, app_versions, args.http_iterations, reverse=args.reverse)
            visits, callbacks = timeseries(ward, args.visits, args.analyze)
            result = measure(ward, visits, args.iterations, versions, reverse=args.reverse)
            read = measure_reads(ward, visits, args.http_iterations, app_versions, reverse=args.reverse)
            if args.verify_sqlite_with:
                with closing(PilotStore(ward.database).connect()) as conn:
                    packet = {"queries": {name: sql(versions[name]) for name in app_versions},
                              "scenarios": samples_for(conn, visits), "iterations": args.iterations}
                alternate = subprocess.check_output(
                    [str(args.verify_sqlite_with), str(ROOT / "sqlite_runtime.py"), str(ward.database)],
                    input=json.dumps(packet).encode(), timeout=60,
                )
                result["alternate_runtime"] = json.loads(alternate)
    result |= {"source": SOURCE, "sqlite": sqlite3.sqlite_version, "background_visits": args.visits,
               "analyzed": args.analyze, "reverse_order": args.reverse, "http_read": read, "write": writes,
               "bulk_callbacks": callbacks, "live_http_contract": http, "wall_seconds": round((perf_counter_ns()-run_started)/1e9, 3)}
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({"wall_seconds": result["wall_seconds"], "sql": result["sql"], "http": http}, indent=2))


if __name__ == "__main__":
    main()
