#!/bin/sh
set -eu
cd "${1:-/app}"
python - <<'PY'
from pathlib import Path

path = Path("continucare_v2/pilot.py")
source = path.read_text(encoding="utf-8")
old = 'GUIDE_CITATION_FIELDS = ("title", "summary",'
new = 'GUIDE_CITATION_FIELDS = ("title", "summary", "version",'
if new not in source:
    if source.count(old) != 1:
        raise SystemExit("Unexpected pinned guide projection")
    path.write_text(source.replace(old, new), encoding="utf-8")
PY
