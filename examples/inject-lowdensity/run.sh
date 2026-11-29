#!/bin/bash
# The subtle fault lab (`../inject-subtle`) with a few injections per day instead of twelve, then
# the scoring and the ensemble run, all in one go (start it with setsid nohup so it outlives
# the shell that started it). Everything runs on the cores in CPUSET.
#
#   ENGINE_BIN=/path/to/venv/bin TRACE=$PWD/code-wk15.npz SIZES=sizes.json OUT=$HOME/data/collect \
#   SCORE_PYTHON=/path/to/python ENSEMBLE_PYTHON=/path/to/python ./run.sh
#
# TRACE, SIZES: as in ../inject-subtle (the trace needs WARMUP_DAYS + INJECT_DAYS day slots).
# SIZES also holds the narrowed draw ranges of the subtle sizes, see README.md.
set -euo pipefail
cd "$(dirname "$0")"
: "${OUT:?collection directory; runs and scores are written beside it}"
: "${SCORE_PYTHON:?python with the package dependencies, for the scoring}"
: "${ENSEMBLE_PYTHON:=$SCORE_PYTHON}"
CPUSET="${CPUSET:-12-19}"
export COMPOSE_PROJECT_NAME=inject-lowdensity
export SEED="${SEED:-1200}" INJECT_DAYS="${INJECT_DAYS:-12}" BLOCK_DAYS="${BLOCK_DAYS:-4}"
export INJECTOR_ARGS="--per-day ${PER_DAY:-3} --min-gap ${MIN_GAP:-360}"
export CPUSET
RUNS_ROOT="${RUNS_ROOT:-$(dirname "$OUT")}"
export RUNS_ROOT OUT
MODELS="${MODELS:-fixed,seasonal,awsrcf,awsrcf-nab,subpca,rcf}"
export PYTHONPATH="$PWD/../../src${PYTHONPATH:+:$PYTHONPATH}"

export SLICE_PYTHON="$SCORE_PYTHON"
if [ -n "${SKIP_COLLECT:-}" ]; then  # resume after a collection that stopped at the slicing
  "$SCORE_PYTHON" -m anomaly_detection.lab.slice_run --dump-dir "$OUT" --out-root "$RUNS_ROOT"
else
  ../inject-subtle/run.sh
fi

RUNS=("$RUNS_ROOT"/run[0-9]*)
mkdir -p "$RUNS_ROOT/logs"
taskset -c "$CPUSET" "$SCORE_PYTHON" -m anomaly_detection.lab.subtle_report --runs "${RUNS[@]}" \
  --models "$MODELS" --out "$RUNS_ROOT/report.md" --events-csv "$RUNS_ROOT/events.csv" \
  > "$RUNS_ROOT/logs/report.out" 2>&1
LABS=()
for r in "${RUNS[@]}"; do LABS+=(--lab-dir "lowdensity-$(basename "$r")=$r"); done
mkdir -p "$RUNS_ROOT/ensemble"
taskset -c "$CPUSET" "$ENSEMBLE_PYTHON" -m anomaly_detection.harness.ensemble_cli run \
  --out "$RUNS_ROOT/ensemble/lowdensity.json" "${LABS[@]}" > "$RUNS_ROOT/ensemble/run.log" 2>&1
taskset -c "$CPUSET" "$ENSEMBLE_PYTHON" -m anomaly_detection.harness.ensemble_cli report \
  "$RUNS_ROOT/ensemble/lowdensity.json" > "$RUNS_ROOT/ensemble/report.md" 2>> "$RUNS_ROOT/ensemble/run.log"
echo "all done: $RUNS_ROOT" | tee "$RUNS_ROOT/logs/all.done"
