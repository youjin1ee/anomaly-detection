#!/usr/bin/env bash
# Runs of docs/results/m7-final-select.md. Usage: m7_eval.sh OUT   (repository root, venv with the
# boom extra, QA_DIR set, GPU hidden, cores and memory limited by the caller)
# Needs the plain score caches of the earlier runs, the guarded (`+hold`) caches of
# docs/results/m6-new-normal.md, and the guarded scores computed for the datasets that lacked them
# (low density runs, PSM, the recorded production metrics): see the commands at the end of this file.
# Another low density collection is added with LOW2="low=DIR low=DIR ..." (a run directory per item),
# ONLY=low runs that dataset alone (see m7_add_low2.sh).
set -euo pipefail
O=${1:?out dir}
PY=${PYTHON:-.venv/bin/python}
A=${A:-$HOME/work/anomaly-data}
R=${R:-$HOME/work/anomaly-detection}
N=${N:-$R/m6-new-normal-out}
H=${H:-$R/m7-final-select-out}   # guarded scores computed for m7
Q=${QA_DIR:?dump directory of the recorded production metrics}
S=$N/nab-scores/seed0
CLI="$PY -m anomaly_detection.harness.ensemble_cli run --suite m7"
NAB="--nab-dir $A/nab --nab-score fixed=$A/nab-scores/seed0/fixed.npz"
NAB="$NAB --nab-score seasonal=$A/nab-scores/seed0/seasonal.npz"
NAB="$NAB --nab-score awsrcf-nab=$R/m3-poc-awsrcf-run/scores/awsrcf-nab.npz"
NAB="$NAB --nab-score awsrcf=$R/m3-poc-awsrcf-run/scores/awsrcf.npz"
NAB="$NAB --nab-score subpca=$R/m3-integrate-out/scores/subpca.npz"
for m in awsrcf-nab subpca seasonal; do NAB="$NAB --nab-score $m+hold=$S/$m+hold.npz"; done
LOW=""
for i in 1 2 3; do LOW="$LOW --lab-dir low=$H/lab/low-run$i"; done
for item in ${LOW2:-}; do LOW="$LOW --lab-dir $item"; done
mkdir -p "$O"
cat > "$O/jobs.txt" <<JOBS
$CLI --out $O/nab.json $NAB
$CLI --out $O/smd.json --smd-root $A/public/smd --bench-out $R/m4-bench-smd-psm-out/run
$CLI --out $O/psm.json --psm-root $A/public/psm --bench-out $H/psm
$CLI --out $O/boom.json --boom-root $A/public/boom --boom-cache $N/boom/cache
$CLI --out $O/azure.json --lab-dir azure=$N/lab/azure
$CLI --out $O/subtle.json --lab-dir subtle=$N/lab/subtle-run1 --lab-dir subtle=$N/lab/subtle-run2 --lab-dir subtle=$N/lab/subtle-run3
$CLI --out $O/low.json $LOW
$CLI --out $Q/reports/m7-final-qa.json --qa-dumps $Q --qa-cache $Q/reports/m7-cache
JOBS
[ -n "${ONLY:-}" ] && { grep -- "/$ONLY.json" "$O/jobs.txt" > "$O/jobs.sel"; mv "$O/jobs.sel" "$O/jobs.txt"; }
xargs -P"${PAR:-6}" -I{} sh -c '{} > /dev/null 2>>'"$O"'/err.log; echo finished {} | cut -c1-120 >> '"$O"'/done.log' < "$O/jobs.txt"
# Guarded scores that had no cache (copies of the run directories and caches, new names only):
#   subtle_report --runs <copy of run1..3> --models <plain>,awsrcf-nab+hold,subpca+hold,seasonal+hold
#   bench_cli run --dataset psm --out $H/psm --models awsrcf-nab+hold,subpca+hold,seasonal+hold
#   ensemble_cli qa-score --qa-dumps $Q --qa-cache $Q/reports/m7-cache --models <the three +hold>
# with ANOMALY_AWSRCF_HOME at the bridge jar built from this tree.
# The selection: $PY -m anomaly_detection.harness.final_select $O/*.json $Q/reports/m7-final-qa.json
