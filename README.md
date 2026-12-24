# anomaly-detection-sidecar

English | [한국어](README.ko.md) | [简体中文](README.zh-CN.md)

anomaly-detection-sidecar is a sidecar that adds anomaly detection to Prometheus. It learns what each of
your metrics normally looks like and exports an anomaly score that you can alert on.

We built it for failures that never show up as errors: every request returns 200, latency is fine,
but the LLM has started answering in two tokens, or half of the traffic is gone.

```text
Prometheus  --- PromQL --->  anomaly-detection-sidecar  --- /metrics --->  Prometheus  --->  Alertmanager
```

- No thresholds to pick per metric. It learns from the history already in Prometheus.
- Nothing new to operate. Scores are ordinary metrics, so your alert rules and dashboards keep working.
- Two alert levels, warning and critical, so you can page people only for the serious ones.
- Works with anything that speaks the Prometheus HTTP API, such as VictoriaMetrics, Thanos and Mimir.

## Quick start

The demo starts Prometheus, the detector and a generator with 21 days of sample data. You need
Docker with Compose.

```sh
git clone https://github.com/youjin1ee/anomaly-detection-sidecar.git
cd anomaly-detection-sidecar/examples/compose
docker compose up -d

# Wait until all four series report 1
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_detector_ready'

# Drop the request rate for 15 minutes
curl -X POST 'localhost:9100/fault?kind=request_drop&seconds=900'

# Check the score after a minute or two
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_score{detector="request_rate_drop"}'
```

## Use it with your own Prometheus

Replace the query in `examples/quickstart/config.yaml` with one of your metrics, then run:

```sh
docker compose down   # still in examples/compose: stop the demo, it uses the same port
cd ../quickstart
export METRICS_URL=http://host.docker.internal:9090   # Prometheus on this machine
docker compose run --rm detector validate --config /etc/anomaly-detection/config.yaml --check
docker compose up -d
```

`validate --check` tells you whether Prometheus is reachable and has enough history to start
scoring. For Kubernetes, authentication and running without Docker, see the
[setup guide](docs/setup.md).

## How much history do I need?

The default model needs 5 days. If Prometheus already has them, scoring starts right after the
history is loaded.

| model | minimum history | loaded at start by default |
|---|---|---|
| `ensemble` (default) | 5 days | 7 days |
| `seasonal`, daily pattern | 2 days | 15 days |
| `seasonal`, weekly pattern | 14 days | 15 days |
| `rcf` | 1061 samples (about 18 hours at 1m) | 1 day |
| `subpca` | 272 samples (about 4.5 hours at 1m) | 1 day |

Until then `anomaly_detector_ready` is 0 and there is no score. The amount to load is set with
`backfill`, and your Prometheus retention has to cover it.

## Configuration

```yaml
datasource:
  url: http://prometheus:9090
detectors:
  - name: request_rate_drop
    query: sum(rate(http_requests_total[5m]))
    direction: below    # above | below | both
    min_expected: 1     # ignore drops while the expected traffic is below this
```

Alert on the result as you would on any other metric:

```yaml
groups:
  - name: anomaly-detection
    rules:
      - alert: MetricAnomaly
        expr: anomaly_tier >= 1   # 1: warning, 2: critical
        for: 3m
        labels: {severity: warning}
        annotations:
          summary: "{{ $labels.detector }} is outside its expected range"
```

| metric | description |
|---|---|
| `anomaly_score` | 0 (normal) to 1 (anomalous) |
| `anomaly_tier` | 0 none, 1 warning, 2 critical |
| `anomaly_value`, `anomaly_expected` | current value and expected value |
| `anomaly_detector_ready` | 1 once the series is being scored |

See the [reference](docs/reference.md) for all options and metrics.

## Benchmark

On NAB, the default model catches about as many anomalies as rrcf with about half the false alerts.

| Warning alerts, NAB | F1 | anomalies caught | false alerts per series per day |
|---|---|---|---|
| **ensemble (default)** | **0.374** | 63% | **0.16** |
| AWS RCF | 0.285 | 74% | 0.37 |
| seasonal | 0.284 | 51% | 0.24 |
| static limits | 0.282 | 23% | 0.03 |
| rrcf | 0.279 | 64% | 0.31 |
| Sub-PCA | 0.257 | 68% | 0.42 |

![F1 by data set and method](docs/assets/benchmark-f1.png)

F1 for each data set, higher is better. The lines are 95% intervals.

![Detection against false alerts](docs/assets/benchmark-tradeoff.png)

Anomalies caught against false alerts. The upper left corner is best.

The other data sets are less clear cut. Critical alerts on NAB are a tie, and on SMD both Sub-PCA
and static limits beat the default on warning alerts across all 28 machines. Precision of NAB
warning alerts is also only 0.27, so expect to tune your alert rules. We used NAB, SMD and PSM when choosing the
default model, so these numbers favour it, and none of them contains LLM metrics.

The default model takes 0.19 ms of CPU per sample, against 5.18 ms for rrcf. The full results and
the script to reproduce them are in [docs/benchmark.md](docs/benchmark.md).

## Models

`ensemble` averages AWS Random Cut Forest, Sub-PCA, a range learned from past values and, for
metrics with a daily pattern, a seasonal model. You can also pick one yourself: `seasonal`, `rcf`,
`awsrcf`, `subpca`, `static`, and the experimental `tspulse` and `toto`. See
[Models](docs/reference.md#models).

## Limitations

- Each series is scored on its own. There is no multivariate detection or root cause analysis.
- If a failure goes on long enough, the model learns it as normal.
- A series that disappears gets no score. Use `absent_over_time` for that.
- State is kept in memory, so history is loaded again after a restart.

## Documentation

- [Setup guide](docs/setup.md)
- [Reference](docs/reference.md)
- [Benchmark](docs/benchmark.md)
- [Design](docs/design.md)

## License

Apache-2.0. See [LICENSE](LICENSE).
