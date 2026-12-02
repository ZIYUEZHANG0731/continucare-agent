#!/bin/sh
set -eu
if [ "$#" -ne 1 ]; then
    echo "Usage: sh benchmarks/evidence-calibration/run.sh NEW_OUTPUT_DIRECTORY" >&2
    exit 2
fi
mkdir -- "$1"
output=$(CDPATH= cd -- "$1" && pwd)
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
repo=$(CDPATH= cd -- "$here/../.." && pwd)
cd "$here"
runner=${CC_PYTHON:-python}
export PYTHONPATH="$repo:$repo/tests_v2:$here"
export PYTHONDONTWRITEBYTECODE=1
"$runner" calibration.py train --output "$output/training.json"
"$runner" calibration.py calibration --locked-training "$output/training.json" --output "$output/calibration.json"
"$runner" calibration.py final --locked-training "$output/training.json" --output "$output/final.json"
mkdir "$output/http-final"
export CALIBRATION_TRAINING="$output/training.json"
export CALIBRATION_EVIDENCE_DIR="$output/http-final"
export CALIBRATION_HTTP_SPLIT=final
"$runner" -m pytest -q -p no:cacheprovider http_replay.py
