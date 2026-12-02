#!/bin/sh
set -eu
cd "${1:-/app}"
python - <<'PY'
from pathlib import Path

path = Path("continucare_v2/pilot_store.py")
source = path.read_text(encoding="utf-8")
start = '            if role == "nurse" and previous != recipient:\n'
snapshot = "                    (transfer, utc_now(), visit),"
settle = (
    "                at = utc_now()\n"
    "                # Settle cutoffs missed by the worker before capturing this case's handoff.\n"
    "                FollowupCadence.advance_slots(db, at, elapsed_visit=visit)\n"
)
if start + settle not in source:
    if source.count(start) != 1 or source.count(snapshot) != 1:
        raise SystemExit("Unexpected pinned handoff implementation")
    source = source.replace(start, start + settle).replace(snapshot, "                    (transfer, at, visit),")
    path.write_text(source, encoding="utf-8")
PY
