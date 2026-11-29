#!/usr/bin/env bash
# Commands of docs/results/m6-new-normal.md. Usage: m6_eval.sh OUT (repository root, venv, env of
# the earlier runs set, ANOMALY_AWSRCF_HOME pointing at a bridge jar built from this tree).
# OUT must hold copies of the earlier lab runs (lab/azure, lab/subtle-run1..3: signals.csv,
# labels.json, scores/), the BOOM cache (boom/cache) and the SMD scores of the plain models.
# Run `anomaly-detection-nab run` with --mem-limit-gb 0: a JVM in an address space limit dies.
set -euo pipefail
O=$1
PY=${PYTHON:-.venv/bin/python}
H=awsrcf-nab+hold,subpca+hold,rcf+hold,seasonal+hold
M=fixed,seasonal,awsrcf,awsrcf-nab,subpca,rcf,tspulse,$H
$PY -m anomaly_detection.lab.azure_report --signals "$O/lab/azure/signals.csv" \
  --labels "$O/lab/azure/labels.json" --models "fixed,seasonal,rcf,awsrcf-nab,awsrcf,subpca,tspulse,toto-4m,$H" \
  --cache-dir "$O/lab/azure/scores" --workers 8 --out "$O/lab/azure-report.md"
$PY -m anomaly_detection.lab.subtle_report --runs "$O"/lab/subtle-run{1,2,3} --models "$M" \
  --workers 8 --out "$O/lab/subtle-report.md" --events-csv "$O/lab/subtle-events.csv"
$PY scripts/m6_order.py "$O/lab/subtle-events.csv" "$M" > "$O/lab/subtle-order.md"
NAB=awsrcf-nab,subpca,seasonal,rcf
.venv/bin/anomaly-detection-nab run --nab-dir "$NAB_DIR" --workers 8 --mem-limit-gb 0 \
  --models "$NAB,awsrcf-nab+hold,subpca+hold,seasonal+hold,rcf+hold" --scores-dir "$O/nab-scores/seed0"
.venv/bin/anomaly-detection-nab report --nab-dir "$NAB_DIR" --scores-dir "$O/nab-scores/seed0" \
  --models "$NAB,$H" --out "$O/nab-report.md"
.venv/bin/anomaly-detection-boom "$BOOM_DIR" --cache-dir "$O/boom/cache" --out-dir "$O/boom" \
  --tag subsetB-m6 --max-days 14 --subset 20,40 --subset-seed 0 --workers 8 --models "fixed,$NAB,$H"
.venv/bin/python -m anomaly_detection.harness.bench_cli run --dataset smd --data-dir "$SMD_DIR" \
  --out "$O/smd" --machines s3 --models awsrcf-nab+hold,subpca+hold,seasonal+hold --workers 8
.venv/bin/python -m anomaly_detection.harness.bench_cli run --dataset smd --data-dir "$SMD_DIR" \
  --out "$O/smd" --machines s3 --test-rows 10000 --models rcf+hold --workers 8
for rows in "" "--test-rows 10000"; do
  .venv/bin/python -m anomaly_detection.harness.bench_cli report --dataset smd \
    --data-dir "$SMD_DIR" --out "$O/smd" --machines s3 $rows
done
