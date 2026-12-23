#!/usr/bin/env bash
# Reproduces docs/benchmark.md. Usage: scripts/benchmark.sh OUT
# Needs Linux, uv, curl, a JDK 17 or newer (JAVA_HOME or javac on PATH) and about 2 GB of disk.
# Downloads the public data into DATA (default OUT/data) unless it is already there:
#   NAB  github.com/numenta/NAB (MIT)
#   SMD  github.com/NetManAIOps/OmniAnomaly, ServerMachineDataset (MIT)
#   PSM  github.com/eBay/RANSynCoders, data (CC BY 4.0)
# WORKERS (default 4) series are replayed in parallel. A stopped run resumes where it was.
set -euo pipefail
out=$(mkdir -p "${1:?usage: benchmark.sh OUT}" && cd "$1" && pwd)
repo=$(cd "$(dirname "$0")/.." && pwd)
data=${DATA:-$out/data}
SMD_REF=7fb0e0acf89ea49908896bcc9f9e80fcfff6baf4
PSM_REF=948e61eb579815ff2a6bce721332d8220d59ca47
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 CUDA_VISIBLE_DEVICES=
cd "$repo"
uv sync --frozen
run() { "$repo/.venv/bin/python" -m "$@"; }
# a file appears under its name only when it is complete, so a stopped download is retried
fetch() { [ -f "$1" ] || { curl -fsSL -o "$1.part" "$2" && mv "$1.part" "$1"; }; }

# data sets are unpacked beside their place and renamed, so a stopped run never leaves half of one
mkdir -p "$data"
if [ ! -d "$data/nab/data" ]; then
  rm -rf "$data/nab.part"
  run anomaly_detection.harness.nab_cli fetch --dest "$data/nab.part"
  mv "$data/nab.part" "$data/nab"
fi
if [ ! -d "$data/smd/test" ]; then
  tmp=$(mktemp -d "$data/tmp.XXXXXX")
  curl -fsSL "https://codeload.github.com/NetManAIOps/OmniAnomaly/tar.gz/$SMD_REF" |
    tar -xz -C "$tmp" "OmniAnomaly-$SMD_REF/ServerMachineDataset"
  mv "$tmp/OmniAnomaly-$SMD_REF/ServerMachineDataset" "$data/smd"
  rm -rf "$tmp"
fi
mkdir -p "$data/psm"
for f in train.csv test.csv test_label.csv; do
  fetch "$data/psm/$f" "https://raw.githubusercontent.com/eBay/RANSynCoders/$PSM_REF/data/$f"
done

# AWS RCF: the jars and hashes of the Dockerfile, and the Java bridge
if [ -z "${ANOMALY_AWSRCF_HOME:-}" ]; then
  export ANOMALY_AWSRCF_HOME=$out/awsrcf
  mkdir -p "$ANOMALY_AWSRCF_HOME"
  sed -n "/<<'LIST'/,/^LIST\$/{//!p;}" Dockerfile | while read -r path sha; do
    jar=$ANOMALY_AWSRCF_HOME/${path##*/}
    fetch "$jar" "https://repo1.maven.org/maven2/$path"
    echo "$sha  $jar" | sha256sum -c --quiet -
  done
  [ -f "$ANOMALY_AWSRCF_HOME/awsrcf-bridge.jar" ] || sh scripts/build-awsrcf-bridge.sh "$ANOMALY_AWSRCF_HOME"
fi
export ANOMALY_AWSRCF_JAVA=${ANOMALY_AWSRCF_JAVA:-${JAVA_HOME:+$JAVA_HOME/bin/java}}
export ANOMALY_AWSRCF_JAVA=${ANOMALY_AWSRCF_JAVA:-java} ANOMALY_AWSRCF_JAVA_OPTS="-Xmx512m -XX:+UseSerialGC"

bench() { run anomaly_detection.harness.public_bench "$@" --smd-root "$data/smd"; }
bench run --out "$out" --nab-dir "$data/nab" --psm-root "$data/psm" --workers "${WORKERS:-4}"
bench cost --out "$out"
bench summarize --out "$out" --result "$repo/docs/benchmark/results.json"
echo "results in docs/benchmark/results.json"
echo "graphs: uv run --with matplotlib python scripts/plot_benchmark.py --run-dir $out"
