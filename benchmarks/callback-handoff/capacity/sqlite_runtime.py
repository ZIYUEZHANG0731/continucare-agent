"""Read anonymized synthetic SQL benchmark packets with another SQLite runtime."""

import json
import math
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from statistics import median
from time import perf_counter_ns


def run(path, packet):
    results = {"sqlite": sqlite3.sqlite_version, "sql": {}, "plan": {}}
    queries = packet["queries"]
    arms = tuple(queries)
    count = packet["iterations"]
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for label, scenarios in packet["scenarios"].items():
            elapsed = {arm: [] for arm in arms}
            results["plan"][label] = {arm: [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query, scenarios[0])]
                                     for arm, query in queries.items()}
            for i in range(count + 3):
                fields = scenarios[i % len(scenarios)]
                observed = {}
                for arm in (arms if i % 2 else arms[::-1]):
                    start = perf_counter_ns()
                    observed[arm] = db.execute(queries[arm], fields).fetchall()
                    delta = perf_counter_ns() - start
                    if i >= 3:
                        elapsed[arm].append(delta)
                assert observed[arms[0]] == observed[arms[1]], label
            results["sql"][label] = {arm: {"n": count, "p50_ms": round(median(times) / 1e6, 4),
                                          "p95_ms": round(sorted(times)[math.ceil(count * 0.95) - 1] / 1e6, 4)}
                                     for arm, times in elapsed.items()}
    return results


if __name__ == "__main__":
    print(json.dumps(run(Path(sys.argv[1]), json.load(sys.stdin))))
