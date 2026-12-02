"""Export aggregate observations from a completed synthetic ward run."""

import argparse
import json
from collections import Counter
from pathlib import Path

from summarize import summarize


def release_summary(folder, source):
    result = summarize(folder)
    if result["exit_code"] is None or not result.get("final"):
        raise ValueError("A final sample and process exit are required.")
    restarts = []
    backups = []
    for event in result["maintenance"]:
        if event["event"] == "restart_end":
            restarts.append({key: event[key] for key in ("utc", "worker", "generation", "worker_unavailable_ms")})
        else:
            backups.append({key: event[key] for key in (
                "utc", "size_bytes", "latency_ms", "integrity_ok", "foreign_key_errors", "tables", "backup_safeguards",
            )})
    return {
        "application_source": source,
        **{key: result[key] for key in (
            "load_start_utc", "planned_load_seconds", "ended_utc", "exit_code", "samples", "cycle", "business", "ledger",
        )},
        "requests_all_phases": result["cumulative"]["_all"],
        "unexpected_event_counts": Counter(event["event"] for event in result["unexpected"]),
        "worker_restarts": restarts,
        "verified_backups": backups,
        "workers": [{key: value for key, value in worker.items() if key != "pid"} for worker in result["worker_trends"]],
        "database_bytes": result["db_byte_trends"],
        "sample_p95_ms_by_phase": result["phase_block_p95_ms"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--source", required=True, help="tested revision or published source manifest")
    args = parser.parse_args()
    print(json.dumps(release_summary(args.folder, args.source), ensure_ascii=False, indent=2))
