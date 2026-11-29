#!/usr/bin/env bash
# Adds the second low density collection to the selection of docs/results/m7-final-select.md and
# prints the new tables. Usage: m7_add_low2.sh   (repository root, venv, env of m7_eval.sh set,
# ANOMALY_AWSRCF_HOME at the bridge jar built from this tree, cores and memory limited by the
# caller). The run directories of the collection (run1..3 with scores, made by examples/
# inject-lowdensity/run.sh) are only copied, the guarded scores are computed in the copies.
set -euo pipefail
PY=${PYTHON:-.venv/bin/python}
A=${A:-$HOME/work/anomaly-data}
R=${R:-$HOME/work/anomaly-detection}
H=${H:-$R/m7-final-select-out}
D2=${D2:-$A/inject-lowdensity2-20261129}
OUT=${OUT:-$H/run-low2}
Q=${QA_DIR:?dump directory of the recorded production metrics}
LOW2=""
for i in 1 2 3; do
  mkdir -p "$H/lab/low2-run$i"
  cp -n -r "$D2/run$i/signals.csv" "$D2/run$i/labels.json" "$D2/run$i/labels.csv" "$D2/run$i/scores" "$H/lab/low2-run$i/"
  LOW2="$LOW2 low=$H/lab/low2-run$i"
done
$PY -m anomaly_detection.lab.subtle_report --runs "$H"/lab/low2-run{1,2,3} \
  --models fixed,seasonal,awsrcf,awsrcf-nab,subpca,rcf,awsrcf-nab+hold,subpca+hold,seasonal+hold \
  --workers 3 --out "$H/lab/low2-report.md"
LOW2="$LOW2" ONLY=low scripts/m7_eval.sh "$OUT"
for f in azure boom nab psm smd subtle; do cp -n "$H/run/$f.json" "$OUT/"; done
$PY -m anomaly_detection.harness.final_select "$OUT"/*.json "$Q/reports/m7-final-qa.json"
