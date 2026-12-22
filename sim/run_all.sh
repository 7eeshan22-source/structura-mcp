#!/usr/bin/env bash
# Runs the three scenarios in parallel (one core each) and prints a summary.
# Usage: sim/run_all.sh OUT_DIR [USERS] [REQUESTS]
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
out="${1:?output directory}"
users="${2:-1000000}"
requests="${3:-150000}"
py="${PYTHON:-$here/.venv/bin/python}"
mkdir -p "$out"
pids=()
for run in "steady 101" "viral 202" "abuse 303"; do
  set -- $run
  "$py" -u "$here/sim/simulate.py" --scenario "$1" --seed "$2" --users "$users" --requests "$requests" \
    --out "$out/$1" > "$out/$1.log" 2>&1 &
  pids+=($!)
done
status=0
for pid in "${pids[@]}"; do wait "$pid" || status=1; done
"$py" "$here/sim/summarize.py" "$out"/*/result.json
exit $status
