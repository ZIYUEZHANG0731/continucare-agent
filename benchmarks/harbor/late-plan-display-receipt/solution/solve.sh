#!/bin/sh
set -eu
solution_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python "$solution_dir/apply.py" "${1:-/app}"
