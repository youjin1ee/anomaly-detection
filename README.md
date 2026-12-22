# anomaly-detection

A Prometheus sidecar for silent failures, such as HTTP 200 everywhere while the output length of
your LLM collapses.

English | [한국어](README.ko.md) | [简体中文](README.zh-CN.md)

## What it does

It runs your PromQL queries, keeps one model per returned series and exposes `anomaly_score` as
an ordinary Prometheus metric, which you scrape and alert on like any other. It is meant for
values where "too low" depends on the time of day or on what the series usually does, so that a
single fixed threshold is hard to set. It reads any store with the Prometheus HTTP API, such as
Prometheus, VictoriaMetrics, Thanos and Mimir.

```text
 Prometheus-compatible API          anomaly-detection                    your store
 (query_range at start,    --->  one model per series      --->   scrapes /metrics
  instant query every            score, expected, band             alerts on anomaly_score
  interval)
```

A failed query or an empty result is never turned into a zero.

## Try the demo

Needs Docker with Compose. No public container image is published yet, so the first run builds
one. A generator, one Prometheus and one detector start with 21 days of synthetic history.

```sh
git clone https://github.com/youjin1ee/anomaly-detection.git
cd anomaly-detection/examples/compose
docker compose up -d --build
# Repeat until it returns four series with value 1.
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_detector_ready'
# Inject a 15 minute drop in the request rate.
curl -X POST 'localhost:9100/fault?kind=request_drop&seconds=900'
# Wait a minute or two, then read the score.
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_score{detector="request_rate_drop"}'
```

The demo uses loopback ports 9090, 9100 and 8080.

## Connect your own store

```sh
docker compose down -v   # stop the demo, it uses port 8080 too
cd ../quickstart
# Edit config.yaml: replace the query with one of your own metrics.
export METRICS_URL=http://host.docker.internal:9090   # a store on this machine
docker compose build
docker compose run --rm detector validate --config /etc/anomaly-detection/config.yaml --check
docker compose up -d
```

`validate --check` only reads. For each detector it says whether the store answers, whether
there is enough history and roughly when scoring starts. On Linux, a store that listens only on
`127.0.0.1` is not reachable this way. That case, Kubernetes, a Python checkout, authentication
and troubleshooting are in the [setup guide](docs/setup.md).

## How much history it needs

A model gives **no score** until it has seen enough samples. At start, each detector reads
history from your store, so **if the store already has it, there is no waiting**. Sample counts
are at the default `interval: 60s`.

| model (`model:`) | minimum before the first score | recommended `backfill` | default `backfill` |
|---|---|---|---|
| `ensemble` (no `model` section) | **5 days** (7201 samples) | `7d` | `7d` |
| `seasonal`, daily | **2 days** (2873 samples) | `7d` | `15d` |
| `seasonal`, weekly only | **14 days** (20153 samples) | `15d` or more | `15d` |
| `awsrcf` (needs a JVM) | 65 samples (65m) | `1d` | `1d` |
| `rcf` | 1061 samples (17h41m) | `1d` | `1d` |
| `subpca` | 272 samples (4h32m) | `1d` | `1d` |
| `static` | 1 sample | any | `1d` |

- **With less than the minimum** the series has no `anomaly_score` and
  `anomaly_detector_ready` is 0. It keeps learning from live samples, but nothing is saved: a
  restart starts again from what `backfill` reads.
- **Your store must keep at least as much as the backfill.** Prometheus keeps 15 days by
  default.
- `defaults.backfill`, if you set it, overrides every default in the last column.

More in the [setup guide](docs/setup.md#how-much-history-do-i-need).

## Benchmark

**On NAB warning alerts, the default ensemble detects about as many labelled events as rrcf (63%
against 64%) with about half the false alerts (0.16 against 0.31 per series per day).** Results on
the other data sets and on critical alerts are mixed and are listed below.

The default `ensemble` against single models on three public data sets, replayed one sample at a
time. A warning alert is a score of 0.5 or more, a critical alert 0.9 or more. An alert here
needs 3 consecutive samples.

![F1 by data set and method](docs/assets/benchmark-f1.png)

Further right is better. Lines are 95% intervals: where they overlap a lot, the difference may not
be real. Filled markers use the rule layer, hollow ones do not.

![Detection against false alerts](docs/assets/benchmark-tradeoff.png)

Up and to the left is better: more events found, fewer false alerts. Each panel has its own
horizontal scale, so compare methods within a panel only.

Warning alerts on NAB (56 series, 100 labelled events):

| method | F1 [95% interval] | share of events detected (recall) | false alerts per series per day |
|---|---|---|---|
| **ensemble (default)** | **0.374** [0.318, 0.451] | 0.633 | 0.161 |
| AWS RCF | 0.285 [0.240, 0.344] | 0.740 | 0.365 |
| rrcf | 0.279 [0.233, 0.333] | 0.643 | 0.311 |
| Sub-PCA | 0.257 [0.213, 0.315] | 0.680 | 0.416 |
| seasonal | 0.284 [0.231, 0.348] | 0.510 | 0.237 |
| static limits | 0.282 [0.204, 0.370] | 0.230 | 0.033 |

On this comparison the default has the highest F1 of these six methods. Its recall is close to
rrcf's at about half the false alerts. AWS RCF and Sub-PCA find more events, with more false
alerts, and static limits raise far fewer false alerts but find far fewer events. The absolute
numbers are low: precision is 0.27, so most warning alerts match no labelled event.

**It is not better everywhere:**

- Critical alerts on NAB are a tie against all five.
- Sub-PCA beats it on SMD critical alerts (6 and 28 machines) and on SMD 28-machine warning
  alerts.
- Static limits beat it on SMD 28-machine warning alerts.
- On PSM critical alerts, rrcf, Sub-PCA, AWS RCF and seasonal have a higher point estimate (PSM
  is one machine, so there is no interval).
- On the 46 NAB files where every method can alert (checked after seeing the results), its
  warning alert lead over static limits is no longer significant.
- **This is not out-of-sample.** The default configuration was chosen partly on these data sets,
  which favours it.
- The data sets are not Prometheus service metrics, and the silent failure case above is not
  tested by this benchmark.
- A single model here is the ensemble with that one member, so it shares the calibration and
  alert rules. It is not the same as `model: rcf` or `model: seasonal` in the sidecar.

CPU time per sample: 0.194 ms for the ensemble, 5.18 ms for rrcf (one 1 minute SMD series,
ARM64 Linux, CPU only). Full tables, method and how to reproduce:
[docs/benchmark.md](docs/benchmark.md).

## Configuration

```yaml
datasource:
  url: http://prometheus:9090
detectors:
  - name: request_rate_drop
    query: sum(rate(http_requests_total[5m]))   # aggregate: one model per returned series
    direction: below                            # above | below | both
    min_expected: 1                             # ignore drops in quiet hours
    # No model section: the default ensemble.
```

Main metrics, all labelled with `detector` and the labels of your series:

| metric | meaning |
|---|---|
| `anomaly_score` | 0 normal to 1 certainly anomalous |
| `anomaly_tier` | ensemble only: 0 none, 1 warning alert, 2 critical alert |
| `anomaly_value`, `anomaly_expected` | the scored value and what the model expected |
| `anomaly_upper_band`, `anomaly_lower_band` | expected band, only for models that have one (not the ensemble) |
| `anomaly_detector_ready` | 1 when scored, 0 while warming up or without a fresh value |

```yaml
groups:
  - name: anomaly-detection
    rules:
      - alert: MetricAnomaly
        expr: anomaly_tier >= 1     # 2 for critical alerts only
        for: 3m
        labels: {severity: warning}
        annotations:
          summary: "{{ $labels.detector }} is outside its expected range"
```

A series without a fresh value is not exported, so also alert on silence. All options, metrics
and alert rules are in the [reference](docs/reference.md).

## Models

The default `ensemble` averages the calibrated scores of AWS Random Cut Forest, Sub-PCA, limits
taken from the warm-up data and, for series with a daily cycle, a seasonal model. You can pick a
single model instead: `seasonal`, `rcf`, `subpca`, `awsrcf`, `static`, or the experimental
`tspulse` and `toto`. See [models](docs/reference.md#models).

## Limitations

- One series, one model: no multivariate detection and no root cause analysis.
- State is not saved. After a restart the backfill is read again.
- A failure that lasts long enough becomes the new normal.
- A series that disappears is not reported as an anomaly. Use `absent_over_time`.
- Scores are not probabilities. Check the thresholds against your own data.
- The AWS RCF member needs a JVM. The container image includes one.
- `/metrics` has no authentication.

The full list is in the [reference](docs/reference.md#limitations).

## Documentation

- [Setup guide](docs/setup.md): Docker, Kubernetes, Python, your store, troubleshooting
- [Reference](docs/reference.md): configuration, models, metrics, alerting
- [Benchmark](docs/benchmark.md), [evaluation method and tools](docs/evaluation.md)
- [Design notes](docs/design.md) (some result documents under `docs/results/` are in Korean)

## License

Apache-2.0, see [LICENSE](LICENSE).
