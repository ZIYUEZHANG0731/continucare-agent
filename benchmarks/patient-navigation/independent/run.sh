#!/bin/sh
set -eu

evaluation_root="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
if [ "$#" -ne 3 ]; then
    echo "Usage: sh run.sh /absolute/python /absolute/checkout /absolute/output.json" >&2
    exit 2
fi
python_executable="$1"
checkout="$2"
output="$3"

cd "$checkout"
OUTPUT="$output" PYTHONPATH="$checkout:$checkout/tests_v2" "$python_executable" \
    -m pytest -q -o "cache_dir=$evaluation_root/.pytest_cache" "$evaluation_root/live_eval.py"
"$python_executable" "$evaluation_root/judge_live.py" "$output"
