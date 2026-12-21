#!/usr/bin/env bash
# Run the demo in a new project, then observe the injected failure through Prometheus.
set -euo pipefail
cd "$(dirname "$0")/../examples/compose"

if [ "$#" -gt 1 ] || [ "${1:-prometheus}" != prometheus ]; then
  echo "usage: scripts/compose-smoke.sh [prometheus]" >&2
  exit 2
fi
project="anomaly-smoke-$(python3 -c 'import secrets; print(secrets.token_hex(6))')"
export GENERATOR_PORT=0 PROMETHEUS_PORT=0 DETECTOR_PORT=0
export AD_IMAGE="$project:local"
compose=(docker compose --project-name "$project" --file compose.yaml)
cleanup() {
  "${compose[@]}" down -v
  docker image rm "$AD_IMAGE" >/dev/null 2>&1 || true
}
trap cleanup EXIT
"${compose[@]}" up -d --build
python3 -u - "$("${compose[@]}" port prometheus 9090)" "$("${compose[@]}" port generator 9100)" <<'PY'
import json
import sys
import time
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

prometheus, generator = sys.argv[1:]
http = build_opener(ProxyHandler({}))
query = '{__name__=~"up|anomaly_detector_ready|anomaly_score|anomaly_tier|anomaly_value"}'
url = f"http://{prometheus}/api/v1/query?" + urlencode({"query": query})
request_rate = "request_rate_drop"


def observe():
    with http.open(url, timeout=5) as response:
        result = json.load(response)["data"]["result"]
    values = {}
    for row in result:
        labels = row["metric"]
        name = labels["__name__"]
        key = labels["job"] if name == "up" else labels["detector"]
        values[name, key] = float(row["value"][1])
    ready = {key for (name, key), v in values.items() if name == "anomaly_detector_ready" and v == 1}
    if not all(values.get(("up", job)) == 1 for job in ("demo", "anomaly-detection")):
        return None
    if len(ready) != 4 or any(("anomaly_score", key) not in values for key in ready):
        return None
    return tuple(values[name, request_rate] for name in ("anomaly_value", "anomaly_score", "anomaly_tier"))


def wait_for(label, seconds, condition):
    started = time.monotonic()
    previous = None
    while time.monotonic() - started < seconds:
        current = observe()
        if current and condition(*current):
            print(f"{label} after {time.monotonic()-started:.1f}s: value, score, tier = {current}")
            return current
        if current and current != previous:
            print(f"waiting for {label}: value, score, tier = {current}")
            previous = current
        time.sleep(5)
    raise SystemExit(f"{label} not observed through Prometheus in {seconds}s")


normal, _, _ = wait_for("normal", 300, lambda value, score, tier: value > 5 and score < .5 and tier == 0)
fault = f"http://{generator}/fault?kind=request_drop&seconds=900"
with http.open(fault, data=b"", timeout=5) as response:
    print(response.read().decode().strip())
wait_for("detected", 600, lambda value, score, tier: value < normal * .1 and score >= .8 and tier >= 1)
PY
