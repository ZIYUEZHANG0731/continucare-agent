"""Measure due-slot processing and shift counts on equivalent local SQLite snapshots."""

import json
from contextlib import closing
from datetime import date, datetime, time, timedelta
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from .pilot_cadence import SHANGHAI, FollowupCadence, stamp
from .pilot_shift import _elapsed_checkins
from .pilot_store import PilotStore

TODAY = date(2026, 12, 2)
HISTORICAL_CASES = 1800
ACTIVE_CASES = 12
ROUNDS = 30
WARMUP = 4


def _at(day: date, hour: int) -> str:
    return stamp(datetime.combine(day, time(hour), SHANGHAI))


def _seed(db) -> None:
    with db:
        db.executemany("INSERT INTO accounts VALUES (?,?,'coordinator',?,NULL)",
                       [(actor, actor, actor) for actor in ("synthetic-doctor", "synthetic-nurse")])
        for number in range(HISTORICAL_CASES + ACTIVE_CASES):
            active = number >= HISTORICAL_CASES
            starts = TODAY + timedelta(days=-2 if active else -390 + number % 360)
            days = 10 if active else 30
            ends = starts + timedelta(days=days - 1)
            visit, patient, callback = (f"synthetic-{kind}-{number}" for kind in ("visit", "patient", "callback"))
            created = _at(starts, 8)
            db.execute("INSERT INTO accounts VALUES (?,'合成患者','patient',?,NULL)", (patient, patient))
            db.execute(
                """INSERT INTO visits VALUES (?,'合成病例','synthetic-doctor','synthetic-doctor',?,
                   '010-55550123',1,0,?,?,'synthetic')""", (visit, patient, created, visit),
            )
            db.execute("INSERT INTO plans VALUES (?,1,'合成','合成','check-appointment',?,?)", (visit, str(ends), created))
            db.execute("INSERT INTO visit_staffing VALUES (?,'synthetic-nurse',?,?)", (visit, created, created))
            schedule = db.execute(
                """INSERT INTO followup_cadences
                   (visit_id,revision,doctor_id,signed_at,starts,ends,prompt,reminder,cutoff,threshold,enabled)
                   VALUES (?,1,'synthetic-doctor',?,?,?,'09:00','12:00','17:00',0,1)""",
                (visit, created, str(starts), str(ends)),
            ).lastrowid
            db.execute(
                """INSERT INTO followup_cadence_tasks (id,cadence_id,visit_id,kind,day,reason,opened_at,closed_at)
                   VALUES (?,?,?,'contact',?,'missed',?,?)""",
                (callback, schedule, visit, str(starts), _at(starts, 17), None if active else _at(ends, 18)),
            )
            rows = []
            for offset in range(days):
                day = starts + timedelta(days=offset)
                past = day < TODAY
                skipped = past and not active and offset % 4 == 0
                contact = past and not skipped
                rows.append((schedule, str(day), _at(day, 9), _at(day, 12), _at(day, 17),
                             _at(day, 9) if past else None, _at(day, 12) if contact else None,
                             callback if contact else None, _at(day, 10) if skipped else None))
            db.executemany(
                """INSERT INTO followup_cadence_slots
                   (cadence_id,day,due_at,reminder_at,cutoff_at,prompted_at,reminded_at,contact_task,skipped_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""", rows,
            )


def _advance(db, *, check: bool = False):
    db.execute("SAVEPOINT benchmark")
    try:
        started = perf_counter()
        FollowupCadence.advance_slots(db, _at(TODAY, 15))
        milliseconds = (perf_counter() - started) * 1000
        rows = list(db.execute(
            """SELECT cadence_id,prompted_at,reminded_at,contact_task FROM followup_cadence_slots
               WHERE day=? AND prompted_at IS NOT NULL ORDER BY cadence_id""", (str(TODAY),),
        )) if check else []
        return milliseconds, [tuple(row) for row in rows]
    finally:
        db.execute("ROLLBACK TO benchmark")
        db.execute("RELEASE benchmark")


def _shift(db):
    started = perf_counter()
    totals = _elapsed_checkins(db, _at(TODAY - timedelta(days=2), 8), _at(TODAY - timedelta(days=1), 8), _at(TODAY, 15))
    return (perf_counter() - started) * 1000, totals


def _compare(before, after, operation) -> dict:
    measurements = {"before": [], "after": []}
    for index in range(ROUNDS + WARMUP):
        order = (("before", before), ("after", after))
        for name, db in reversed(order) if index % 2 else order:
            elapsed, _ = operation(db)
            if index >= WARMUP:
                measurements[name].append(elapsed)
    return {name: {"p50_ms": round(median(times), 3), "p95_ms": round(sorted(times)[ceil(len(times) * .95) - 1], 3)}
            for name, times in measurements.items()}


def evaluate() -> dict:
    with (
        TemporaryDirectory(prefix="continucare-scheduling-") as temporary,
        closing(PilotStore(Path(temporary) / "after.sqlite").connect()) as after,
        closing(PilotStore(Path(temporary) / "before.sqlite").connect()) as before,
    ):
        _seed(after)
        after.backup(before)
        before.execute("DROP INDEX cadence_pending_due")
        before.execute("DROP INDEX cadence_slots_by_day")
        _, advances = _advance(before, check=True)
        assert advances == _advance(after, check=True)[1] and len(advances) == ACTIVE_CASES
        assert all(prompted == reminded == _at(TODAY, 15) and contact is None for _, prompted, reminded, contact in advances)
        _, totals = _shift(before)
        assert totals == _shift(after)[1] and totals["total"] > 0
        counts = after.execute(
            """SELECT count(*), count(*) FILTER (WHERE resolved_at IS NULL AND due_at<=:now),
                      count(*) FILTER (WHERE resolved_at IS NULL AND skipped_at IS NULL
                                       AND contact_task IS NULL AND due_at<=:now)
               FROM followup_cadence_slots""", {"now": _at(TODAY, 15)},
        ).fetchone()
        return {"cases": HISTORICAL_CASES + ACTIVE_CASES, "slots": counts[0], "samples_per_arm": ROUNDS,
                "due_index_candidates": {"before": counts[1], "after": counts[2]},
                "advanced_slots": len(advances), "shift_totals": totals,
                "advance": _compare(before, after, _advance), "shift": _compare(before, after, _shift)}


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2))
