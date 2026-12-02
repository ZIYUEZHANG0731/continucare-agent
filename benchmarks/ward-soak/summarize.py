"""Read completed checkpoints from a synthetic ward soak and print concise JSON."""
import argparse
from collections import defaultdict
import json
from pathlib import Path


def read_events(path):
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.endswith("\n"):
                yield json.loads(line)


def trend(values):
    observed = [value for value in values if value is not None]
    if not observed:
        return None
    return {"first": observed[0], "last": observed[-1], "min": min(observed), "max": max(observed)}


def summarize(folder):
    events = list(read_events(folder / "events.jsonl"))
    start = next(event for event in events if event["event"] == "start")
    load = next((event for event in events if event["event"] == "load_started"), None)
    samples = [event for event in events if event["event"] == "sample"]
    stop = next((event for event in reversed(events) if event["event"] == "end"), None)
    result = {
        "start_utc": start["utc"], "load_start_utc": load["utc"] if load else None,
        "deadline_utc": start["deadline_utc"], "planned_load_seconds": load["planned_seconds"] if load else None,
        "runner_pid": start["pid"], "exit_code": stop["exit_code"] if stop else None,
        "ended_utc": stop["utc"] if stop else None, "samples": len(samples),
        "maintenance": [event for event in events if event["event"] in {"restart_end", "backup_opened"}],
        "unexpected": [event for event in events if event["event"] in {
            "failure", "cycle_failure", "unexpected_http", "restart_failure", "backup_failure",
        }],
    }
    if not samples:
        return result
    latest = samples[-1]
    result.update({key: latest[key] for key in ("phase", "cycle", "business", "ledger", "rolling_restarts",
                                               "verified_backups", "final", "cumulative")})
    result["latest_sample_utc"] = latest["utc"]
    work = defaultdict(list)
    for sample in samples:
        for worker in sample["workers"]:
            work[(worker["worker"], worker["generation"], worker["pid"])].append(worker)
    result["worker_trends"] = [
        {"worker": index, "generation": generation, "pid": pid, "samples": len(values),
         **{key: trend([point[key] for point in values]) for key in ("rss_kib", "cpu_pct", "tcp_established")}}
        for (index, generation, pid), values in work.items()
    ]
    result["db_byte_trends"] = {kind: trend([sample["db_bytes"][kind] for sample in samples])
                                for kind in latest["db_bytes"]}
    result["phase_block_p95_ms"] = {
        phase: trend([sample["block"].get("_" + phase, {}).get("p95_ms") for sample in samples])
        for phase in ("pre_restart", "restarting", "post_restart")
    }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.run), indent=2, ensure_ascii=False))
