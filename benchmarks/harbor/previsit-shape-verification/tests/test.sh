#!/bin/sh
set -eu
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "${1:-/app}"
reward_dir=${2:-/logs/verifier}
mkdir -p "$reward_dir"
reward=0
if PYTHONPATH="$PWD" python "$script_dir/verify.py"; then
    reward=1
fi
printf '%s\n' "$reward" > "$reward_dir/reward.txt"
