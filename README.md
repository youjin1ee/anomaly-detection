# anomaly-detection

A small sidecar that adds anomaly scores and expected bands to any metric store that speaks the
Prometheus HTTP API (Prometheus, VictoriaMetrics, Thanos, Mimir, Cortex and friends).

It reads PromQL results, keeps one model per time series, and exposes the result as ordinary
Prometheus metrics. Your store scrapes it, and you alert on `anomaly_score` the same way you
alert on anything else. There is no new storage, no query language and no dashboard to adopt.

The case it is built for is the silent failure: HTTP 200 everywhere, latency fine, and yet the
output length collapsed, traffic stopped arriving, or a training job runs at half speed. A fixed
threshold cannot see those, because the value that matters is "lower than usual for this time
of day", not "lower than N".

Status: first milestone, usable but young. See [Limitations](#limitations).

## How it works

```text
 Prometheus-compatible API          anomaly-detection                    your store
 (query_range at start,    --->  one model per series      --->   scrapes /metrics
  instant query every            score, expected, band             alerts on anomaly_score
  interval)
```

1. At start, each detector replays `backfill` of history with `query_range`, so models learn
   before the first score is exported. Nothing is stored on disk: a restart repeats the
   backfill.
2. Every `interval`, each detector runs its PromQL as an instant query and feeds one sample per
   returned series to that series' model.
3. A failed query or an empty result feeds nothing. It is never turned into a zero, and a
   series without a fresh value stops being exported instead of reporting a stale score.
4. The model returns a score between 0 and 1, an expected value, and (for models that have one)
   a band. Direction, tolerance and a low-traffic floor are applied on top, the same way for
   every model.

Default model: when a detector has no `model` section, the sidecar uses the `ensemble` below with
its default configuration (decided 2026-11-30 from [m7-final-select](docs/results/m7-final-select.md)):

- members `awsrcf-nab` (AWS Random Cut Forest, NAB scoreboard setting), `subpca`, `fixed` (range of
  the warm-up widened by half) and `seasonal`, each turned to a calibrated surprise value and
  averaged; `seasonal` joins the average only for a series whose daily cycle is strong (day-lag
  correlation of 0.5 or more, measured once when calibration ends)
- rule layer on top (direction by metric kind, minimum band, sparse series left out, a drop to
  zero alerts at once where zero is real), hold off, two stages from budgets of 1 and 0.1 alerts
  per series per day (`anomaly_tier`)
- why: no single model won on every data set. This configuration (`nab/g0.5/mean` in the
  selection) scored 0.547 on the pooled objective (second of 21, not separable from ranks 1, 3
  and 4) and had the highest mean F1 when each labelled data set was left out in turn (0.563 AI
  stage, 0.531 human stage). Details and doubts: [m7-final-select](docs/results/m7-final-select.md)
- needs a JVM for `awsrcf-nab`: the container image carries one (jlink runtime, +43 MB). Without
  it (a checkout without `ANOMALY_AWSRCF_HOME`) the sidecar logs a warning, runs the other
  members and exports `anomaly_component_active{component="awsrcf-nab"} 0`
- needs 5 days of history (2 warm-up, 3 calibration) before the first score; the default
  `backfill` of an ensemble detector is 7 days. A single model config such as `model: seasonal`
  or `model: rcf` works as before, with the old 1 day default

Models:

| kind | what it does | when to use |
|---|---|---|
| `seasonal` | median and MAD of the same time of day (and week) in the past, pooled over neighbouring slots | cheap, works after two days of history (defaults tuned on synthetic data), has a band. For bursty series that are idle most of the day, `idle_scale_ratio` stops bursts of a size seen before from alerting |
| `rcf` | Random Cut Forest ([rrcf](https://github.com/kLabUM/rrcf)) over shingled, normalised values | shape changes that a band does not describe; heavier, no band |
| `subpca` | Sub-PCA (the TSB-AD top univariate method), streaming: reconstruction error of the newest window against a PCA of recent windows, numpy only | shape changes in series with a regular pattern; no band; first score after about 270 samples. Defaults and NAB score in [docs/design.md](docs/design.md#sub-pca) |
| `awsrcf` | AWS Random Cut Forest (Java, Apache-2.0) through a Java child process, optional | a forest that scores shape and, in mode `caster`, also gives an expected value and a calibrated band; needs a JVM, see [docs/design.md](docs/design.md#aws-rcf-java-integration) |
| `tspulse` | IBM Granite TSPulse (1M parameters, zero-shot, Apache-2.0): three heads (time, fft, one step forecast), each scaled against its own history, maximum taken; band from forecast residuals | experimental. Needs the `tspulse` extra and the model files; 512 samples of context plus about 50 samples of history before the first score; CPU only |
| `ensemble` | the default model. Several members (default `awsrcf-nab`, `subpca`, data based range, `seasonal` on periodic series) turned to one calibrated scale, combined (`mean` by default, or `max`, `vote`, routing by metric kind) with a rule layer (direction, minimum band, sparse, zero drop), two alert stages from false alarm budgets | when no single model is the best on every metric; needs 5 days of backfill (2 warm-up, 3 calibration), a JVM for `awsrcf-nab` and no band (expected value only). See [docs/design.md](docs/design.md#ensemble-judgement-layer) and [m5-ensemble](docs/results/m5-ensemble.md) |
| `static` | fixed lower and upper limit | hard limits, and as a comparison baseline |
| `toto` | next-step quantile forecast of [Toto 2.0](https://github.com/DataDog/toto) (Apache-2.0, 4M to 2.5B parameters) over the last 512 values; band is the 0.1 and 0.9 quantiles | optional extra `pip install 'anomaly-detection[toto]'` and a downloaded checkpoint (`model_dir`); CPU only here. Proof of concept, see [m3-poc-toto](docs/results/m3-poc-toto.md) for accuracy and cost |

New model kinds register with `anomaly_detection.models.register_model(kind, factory)`. A model
only has to implement `update(timestamp, value) -> ModelOutput | None`.

## Quick start

Docker Compose runs a generator, one Prometheus and one detector. The first start seeds
21 days of synthetic history. Prometheus scrapes both input and scores every 15 seconds.

```sh
cd examples/compose
docker compose up -d --build
# Wait for four ready series, then inject a 15-minute failure.
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_detector_ready'
curl -X POST 'localhost:9100/fault?kind=request_drop&seconds=900'
# Check after the next evaluation and scrape.
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_score{detector="request_rate_drop"}'
```

For an automated check, run `scripts/compose-smoke.sh` from the repository root with
Docker Compose and Python 3. It uses a disposable project on random loopback ports.
The interactive demo uses loopback ports 9100 (generator), 9090 (Prometheus) and 8080
(detector). Stop the old demo before upgrading. The new stack uses a fresh volume and
does not migrate or remove existing history.

Only the empty, offline demo store gets a recent seed. The detector forgets a series
after a 30-minute gap. A long interruption can therefore require another training period.
Use a fresh Compose project to start a new demo, for example
`docker compose -p another-demo up -d --build` after stopping the old one.
Never import overlapping blocks into a live store. See the
[Prometheus backfill guidance](https://prometheus.io/docs/prometheus/latest/storage/#backfilling-from-openmetrics-format).

From a checkout, against your own store:

```sh
uv sync
uv run anomaly-detection validate --config examples/config.example.yaml
uv run anomaly-detection run --config my-config.yaml
```

Container image (multi-arch Dockerfile, non-root, Python 3.12 slim, plus a jlink Java runtime and
the AWS RCF jars for the default ensemble; the jars are downloaded at build time and checked
against pinned hashes):

```sh
docker buildx build --platform linux/amd64,linux/arm64 -t anomaly-detection .
docker run --rm -v $PWD/my-config.yaml:/etc/anomaly-detection/config.yaml:ro -p 8080:8080 anomaly-detection
```

In Kubernetes, set the input URL to your existing query service with application history.
The [sidecar example](examples/kubernetes/sidecar.yaml) stores scores for one day in a pod-local
Prometheus on `127.0.0.1:9090`. A pod replacement discards these scores.
The [shadow deployment](examples/kubernetes/shadow/shadow.yaml) uses a dedicated
`prometheus-scores:9090` Service and a new 5 GiB volume with 30-day retention. Neither example
sends alerts.
The same container also runs standalone; point `datasource.url` at the store's Service.

## Configuration

One YAML file, one data source, any number of detectors. The full annotated example is
[`examples/config.example.yaml`](examples/config.example.yaml).

```yaml
datasource:
  url: http://prometheus:9090
  path_prefix: ""            # for example /select/0/prometheus (VictoriaMetrics cluster)
  headers: {}                # for example X-Scope-OrgID for Mimir
  auth: {type: none}         # none | bearer | basic
  tls: {}                    # ca_file, cert_file, key_file, insecure_skip_verify

defaults:
  interval: 60s
  backfill: 1d               # unset: 1d, or 7d for a detector on the default ensemble

detectors:
  - name: request_rate_drop
    query: sum(rate(http_requests_total[5m]))
    direction: below         # above | below | both
    min_expected: 1          # low-traffic floor, see below
    tolerance: {ratio: 0.05} # ignore deviations within 5 percent of expected
    # no model section: the default ensemble. A single model is chosen like this:
    model:
      kind: seasonal
      seasonality: [daily, weekly]
      band_k: 6
```

Notes:

- Write aggregated queries (`sum`, `avg`, `max`, ...). The detector keeps one model per returned
  series, so a query that returns thousands of series is expensive. `max_series_per_detector`
  (default 100) and `max_series_total` (default 500) cap it. Series over the cap are skipped
  and counted in `anomaly_detector_series_dropped`, never silently.
- `min_expected` protects low-traffic series: a downward move is ignored when the expected
  value is below it. A fall from a large expected value to zero is still scored, because the
  expected value is large.
- `tolerance` ignores small deviations: `amount` is absolute, `ratio` is relative to the
  expected value.
- `warmup_samples` adds a minimum number of samples before any score is exported. Models also
  have their own readiness rules; the seasonal model needs two days of history for a daily
  pattern and two weeks for the weekly one.
- Durations are seconds or `30s`, `5m`, `6h`, `7d`, `2w`. `${VAR}` is expanded in the
  `datasource` section only, for secrets.
- `interval` is also the spacing of model samples. Backfill uses the same step, so a long
  backfill at a short interval means many samples (10000 per request, chunked automatically).
  RCF costs a few milliseconds per sample and needs `sample_size` (default 1024) samples before it scores, so keep its backfill short or its interval longer.
- `timestamp_query` optionally returns the source observation time in Unix seconds per matching
  label set. PromQL can return an older observation with the current evaluation timestamp.
  Set this query when the original sample time matters. Without it the detector can only check
  the timestamp in the query response. This adds a second read to each evaluation and replay.
- `max_sample_age` limits the age at evaluation (default one interval, capped at `stale_after`).
  Missing, repeated, backwards, future and older timestamps are skipped in live and backfill
  data. A gap over `stale_after` retires the model. Use an evaluation interval at least as
  long as the source scrape interval.

For an aggregate, keep the same labels in both queries. Taking the minimum here checks the
oldest contributing series still returned by the store. Monitor missing targets separately.

```yaml
detectors:
  - name: queue_depth
    query: max by (service) (queue_items)
    timestamp_query: min by (service) (timestamp(queue_items))
    interval: 60s
    max_sample_age: 90s
    direction: above
    confirm_samples: 2
```

`confirm_samples` defaults to 1. For instant-query consumers, set it to 2 or 3 to require
consecutive detector observations before reporting a threshold crossing. This applies to
both stages, including forced zero drops. At a one-minute cadence, 2 adds at least one
minute of delay and misses isolated one-minute incidents. Keep 1 if alert rules already
require persistence or an immediate response is essential.

Confirmation takes the lowest guarded score and corresponding tier over the last N
evaluations, or 0 until the window fills. A gap breaks the run. Repeated scrapes cannot
confirm a sample. Value, expected value and timestamp always describe the newest observation.
When confirmation is enabled, use the instant metrics below to inspect isolated spikes.

The ensemble option `sustained_shift: true` can add a warning for a persistent median
shift. It compares 9 recent observations with the 60 before them and uses seasonal
residuals when the daily gate is on. It never raises a critical alert. Start in shadow
mode and compare with the default on your own data. See the
[injection benchmark and trade-offs](docs/results/sustained-shift.md).

For a large, stable baseline, the default 5% guard may hide a meaningful change.
With `sustained_shift: true`, you can set `sustained_min_delta` to a positive finite
amount in the metric's units. For example, if a capacity gauge is measured in MiB,
`sustained_min_delta: 256` requires **more than** 256 MiB of displacement in both the
window and the latest sample. This replaces the two percentage checks for the extra
warning only. The calibrated thresholds, direction, sparse-series rule, outer
`tolerance` and `confirm_samples` still apply. Instantaneous ensemble scoring and
critical thresholds are unchanged. A two-sample jump by itself is too short for
this additional warning. Evaluate on an unmodified control interval as well, since
reducing the band can increase alerts. To replay the same guard, pass
`--sustained-shift --sustained-min-delta 256` to `matrix_eval`.

#### Large rises after an exactly constant baseline

An opt-in warning can catch a rise before the median moves. Set `flat_rise_delta`
in the same units as the metric, above an explicit `sustained_min_delta`. Require
at least two consecutive observations with `confirm_samples`. For example, use
the following options for a capacity gauge measured in MiB.

```yaml
direction: above
confirm_samples: 2
model:
  kind: ensemble
  metric_kind: resource
  sustained_shift: true
  sustained_min_delta: 10
  flat_rise_delta: 100
```

The warm-up and calibration values must all be identical, with no gaps. The
seasonal path does not use this rule. After calibration, the rise must follow
60 consecutive observations at the learned level. A gap clears the rolling
windows. Each candidate must exceed the configured difference, including the
latest observation. The extra score is a warning (0.5). Higher ensemble scores
and the pipeline's direction, tolerance and confirmation checks still apply.

A gauge holding at 10,000 MiB and then reading 10,105 and 10,108 can warn on
the second reading. A lone increase from that level cannot confirm itself.
Normal allocations can also cause a warning. Compare a clean recording before
enabling this option and omit `flat_rise_delta` to return to the slower test.
For an offline comparison, add `--confirm-samples 2 --sustained-shift
--sustained-min-delta 10 --flat-rise-delta 100` to `matrix_eval`.

### Read metrics over MCP

The default source is the Prometheus HTTP API. For a stateless JSON-RPC endpoint that
accepts a direct `tools/call` for `query_metrics`, see
[the MCP configuration](examples/config.mcp.yaml). The endpoint must accept the arguments
`query`, `start`, `end` and `step` as strings. Times are Unix seconds. The transport does
not negotiate sessions or expose other tools. Use a read-only credential scoped to metrics.

The response must be a matrix in `structuredContent`, a single JSON text block, or the
result itself. Here is an example of the expected data.

```json
{
  "result_type": "matrix",
  "series_total": 1,
  "step_sec": 60,
  "series": [
    {"metric": {"service": "example"}, "samples": 2, "points": [[120, 5], [180, 0]]}
  ]
}
```

Use the full HTTPS endpoint in `url` and leave `path_prefix` empty. The client reads a
mounted bearer token on every call. The detector needs a `timestamp_query` with the same
output labels as the value query. Choose a whole-second interval from 15 to 86400 seconds.

Each request covers at most one day and 60 points per series. The client rejects clipped
series lists, summaries with fewer points than advertised, mismatched queries, duplicate
JSON fields, off-grid timestamps, unsuccessful calls, and replies over 2 MiB. An instant evaluation requests
two times and selects only the requested endpoint. An absent point stays missing.
Narrow the label selectors when a server limits the number of series.

A shared client starts at most two tool calls per second across all detectors. Monitor
`/readyz`, failures and the age of the exported sample while the model warms up.

#### Read values and sample times together

Set `pair_queries: true` on an individual MCP detector to request both matrices in one
call per chunk and one call per live evaluation. The endpoint must support PromQL
`label_replace` and `or` on instant vectors. Use this option for queries that return
few enough series to fit both results in one reply. The client joins each point to
its clock by labels and evaluation time. A missing clock excludes that point.

| Six days at 60 s, 60 points per series per call | Default | Paired |
|---|---:|---:|
| Calls per detector with complete history | 290 | 145 |
| Series per reply for ten matching targets | 10 | 20 |

Keep the default separate requests if the combined reply exceeds the server limit
or either input uses the reserved label `anomaly_sample_part`. The client rejects
a reported truncation or conflicting label and never retries the two halves separately.
A failed history read follows the usual backoff policy.

The first paired evaluation can also read observations that arrived while history
was loading. For example, if the backfill ends at 10:00 and the first evaluation
runs at 10:03, a single call requests 10:01 through 10:03 at a one-minute interval.
Existing models learn from the two intervening observations in order. Only a valid
10:03 sample can produce a current score. Missing values stay missing.

This catch-up applies once per startup backfill, within one request of at most
ten points including the current one, at most one day and within the model's
staleness limit. Later evaluations query the current point, even after the first
request fails. A longer delay leaves a gap and the usual confirmation rules apply.

## Output metrics

On `/metrics`, each series has the `detector` name plus all original labels except
`__name__`. Source labels named `detector` or `component` gain one `exported_` prefix.
The same applies recursively to already-prefixed versions to avoid collisions.
For instance, `exported_detector` becomes `exported_exported_detector`.
Queries with duplicate identities after removing `__name__` fail closed.

| metric | meaning |
|---|---|
| `anomaly_score` | 0 normal to 1 certainly anomalous |
| `anomaly_instant_score`, `anomaly_instant_tier` | guarded score and ensemble tier before confirmation, only with `confirm_samples > 1` |
| `anomaly_value` | the value that was scored |
| `anomaly_sample_timestamp_seconds` | Unix seconds of the sample behind the score, using the source time when `timestamp_query` is configured |
| `anomaly_expected` | expected value according to the model |
| `anomaly_upper_band`, `anomaly_lower_band` | expected band (models that have one) |
| `anomaly_tier` | `ensemble` model only: 0 none, 1 ai analysis stage (score 0.5 or more), 2 human stage (score 0.9 or more) |
| `anomaly_component_active` | `ensemble` model only, label `component`: 1 when the member takes part in the score, 0 when it is off (no JVM for `awsrcf-nab`, too few calibration scores, `seasonal` on a series without a daily cycle) |
| `anomaly_detector_training_samples_remaining` | accepted observations still needed for ensemble warm-up and calibration, per series. Models without this information omit the metric |
| `anomaly_detector_ready` | 1 when the series is scored, 0 while warming up or without a fresh value |

To find series still training, query `anomaly_detector_training_samples_remaining > 0`.
At a one-minute interval the default ensemble trains on 7,200 observations. Gaps in the input can
extend this period. The last calibration point brings the count to zero. The next valid point can
produce a score. Check `anomaly_detector_ready` and the observation timestamp before acting.
During training or when observations are missing, the detector omits the score.

The ensemble gives an expected value but no band, so `anomaly_upper_band` and `anomaly_lower_band` are absent for it; alert on `anomaly_tier` or on `anomaly_score` (0.5 is the first stage, 0.9 the second).

Detector level (label `detector`):

| metric | meaning |
|---|---|
| `anomaly_detector_managed_series` | series with a model |
| `anomaly_detector_series_dropped` | series skipped in the last evaluation because of the limits |
| `anomaly_detector_query_failures_total` | failed queries |
| `anomaly_detector_query_empty_total` | queries that returned nothing |
| `anomaly_detector_samples_rejected_total` | live samples rejected by timestamp checks |
| `anomaly_detector_evaluations_total` | evaluations run |
| `anomaly_detector_evaluation_lag_seconds` | scheduled time to completion |
| `anomaly_detector_evaluation_duration_seconds` | duration of the last evaluation |
| `anomaly_detector_last_success_timestamp_seconds` | evaluation time of the last successful query |
| `anomaly_detector_backfill_complete`, `anomaly_detector_backfill_samples` | startup backfill |
| `anomaly_detector_startup_catchup_samples` | intervening samples replayed on the first paired evaluation, counted separately from the backfill |

Process metrics from `prometheus_client` are included. `/healthz` is 200 while all detector
threads are alive. `/readyz` is 200 once every detector finished its startup backfill.

## Alerting

The sidecar only exports metrics. A failed query clears readiness immediately. If a single
series disappears or its sample is rejected, only that series loses its score and tier. If
the evaluation loop stalls, the exporter drops a score after two intervals plus five seconds.
The following optional filter retains the numeric tier (1 or 2) for fresh ensemble observations
at a 60-second interval. Match all labels to keep each detector and series isolated. Adjust the
125-second bound for other intervals. Repeated scrapes of one sample share its timestamp.

```promql
(anomaly_tier >= 1)
  and (anomaly_detector_ready == 1)
  and (time() - anomaly_sample_timestamp_seconds >= 0)
  and (time() - anomaly_sample_timestamp_seconds <= 125)
```

Apply persistence to distinct observations before acting. These are detection stages and
carry no permission to execute a remediation.

An instant consumer can request
`{__name__=~"anomaly_(tier|detector_ready|score|sample_timestamp_seconds)"}`
at one evaluation time. Join on the detector and every remaining label, including any
scrape labels. Map the original dimensions to a target explicitly. For example,
`detector="queue_depth", node="node-a"` describes the queue on that node.
Require readiness 1, a fresh timestamp and a complete set of four metrics for an
ensemble decision. Treat missing data as unknown. Keep tier 2 escalation independent
of tier 1 deduplication so an earlier warning cannot hide a new critical observation.

Make the store scrape `:8080/metrics`, then alert on the score. For the default ensemble the
score is 0.5 at the threshold of the first stage (1 alert per series per day on the calibration
window) and 0.9 at the second (0.1 per day), so `>= 0.5` is the automatic analysis stage and
`>= 0.9` pages a person. For the seasonal model the score is 0.5 at the band edge, so a
threshold between 0.7 and 0.9 with a `for` clause is a reasonable start.

```yaml
groups:
  - name: anomaly-detection
    rules:
      - alert: MetricAnomaly
        expr: anomaly_score{detector="request_rate_drop"} >= 0.8
        for: 3m
        labels: {severity: warning}
        annotations:
          summary: "{{ $labels.detector }} is outside its expected range"

      # The detector itself must not fail silently.
      - alert: AnomalyDetectorNoScore
        expr: absent_over_time(anomaly_score{detector="request_rate_drop"}[15m])
        for: 5m
      - alert: AnomalyDetectorQueryFailing
        expr: increase(anomaly_detector_query_failures_total[10m]) > 3
      - alert: AnomalyDetectorBehind
        expr: anomaly_detector_evaluation_lag_seconds > 120
      - alert: AnomalyDetectorSeriesDropped
        expr: anomaly_detector_series_dropped > 0
```

Band form, if you prefer to see the value leave the band: `anomaly_value < anomaly_lower_band`.

## Evaluation

`anomaly-detection-eval` replays synthetic series with injected silent failures (request volume
collapse, output length collapse, throughput drop with step time increase) through the models
and reports event-level precision, recall, F1, detection delay and false alarms per day, with a
fixed threshold as comparison. Definitions are in [docs/evaluation.md](docs/evaluation.md) and
the numbers of the latest run in [docs/results/](docs/results/).

```sh
uv run anomaly-detection-eval --models fixed,seasonal,rcf --variants 20 --workers 8
```

`anomaly-detection-nab` runs the same models on the Numenta Anomaly Benchmark and reports the
NAB score (three profiles), event metrics per category and the published scoreboard next to
them. The data is downloaded on request and never stored in the repository; see the NAB
section of [docs/evaluation.md](docs/evaluation.md).

```sh
uv run anomaly-detection-nab fetch --dest /path/to/nab
uv run anomaly-detection-nab run --nab-dir /path/to/nab --scores-dir out/scores --workers 8
uv run anomaly-detection-nab report --nab-dir /path/to/nab --scores-dir out/scores
```

`anomaly-detection-replay` replays a recorded dump of your own metrics (any Prometheus range
query exported to CSV with the columns `timestamp`, `labels`, `value`, plain or gzip, one file
per query) through the same models and counts alerts per series per day after a warm-up
period. A recording has no labels, so every alert is a candidate false alarm. It is meant for
checking how many alerts a model would have raised on your own quiet or messy data, with and
without the low-traffic guards. The numbers of one such run are in
[docs/results/m2-real-replay.md](docs/results/m2-real-replay.md).

```sh
uv run anomaly-detection-replay dumps/ --models fixed,seasonal,rcf --warmup-days 2 \
    --workers 4 --cache-dir .replay-cache --json alerts.json
```

To score saved Prometheus range queries without a running metrics server, use the
offline matrix replay. Save each `query_range` response in a separate JSON file.
The full response, its `data` object or its `result` list are accepted. Match labels,
step and evaluation ticks across the value and optional timestamp queries.

```sh
docker run --rm --network none --entrypoint python -v "$PWD/samples:/data:ro" anomaly-bench \
  -m anomaly_detection.harness.matrix_eval /data/values.json --timestamps /data/times.json \
  --step 60 --name queue_depth --direction above --metric-kind resource \
  --confirm-samples 2 --sustained-shift --details > report.json
```

Build the image with `docker build -t anomaly-bench .`. Use the same detector name and
labels for a paired comparison. Omit `--sustained-shift` to measure confirmation alone,
then use `--confirm-samples 1` for the default ensemble. At 60 seconds this needs 7,201
valid observations to return the first score. Use `--end` for the requested last tick
in Unix seconds, especially if the final values are missing. Otherwise the most recent
finite value across all series is the end. Without `--timestamps`, the grid time
is the observation time and the replay cannot detect stale lookback values.

The report gives accepted samples, resets, component states, points at each tier and
the latest result. Missing data at the end yields `latest: null`. Labels and individual
scores are omitted by default. Add `--include-labels` or `--details` for local analysis.
Check `components.awsrcf-nab` before comparing a run with the full ensemble.
Keep recorded metrics and reports private. Point counts measure alert activity.
Measuring recall and false alarms also requires event labels.

Add `--episodes` to see when a confirmed warning began, escalated, or returned.
It works independently of `--details` and `--include-labels`. Each series gets an
`episodes` list, including an empty list when no alert was confirmed. Each entry
groups adjacent evaluation ticks at tier 1 or 2. An escalation stays in the same
episode. `start`, `last`, `first_critical` and `last_critical` use evaluation times
in Unix seconds. The two critical times are null for a warning-only episode.
`warning_points` and `critical_points` count the ticks in each tier.

The `end_reason` is `normal` if the next scored tick returned to tier 0, `gap`
if the next tick was missing or unscored, and `open` if the episode reached the
requested end. `seconds_since_prior_critical` measures from the most recent
critical tick in a previous episode to this start. It is null before the first
critical episode and after a gap. A short interval can flag a recurrence for
review. Replay summaries have no effect on live alerting.

`anomaly-detection-boom` does the same replay on the [Datadog BOOM](https://huggingface.co/datasets/Datadog/BOOM)
observability metrics (Apache-2.0), one univariate series per variate, and adds per resolution,
domain and metric type breakdowns, simultaneous alerts and an experiment that calibrates a
per series threshold to a false alarm budget. Method and numbers:
[docs/results/m4-boom.md](docs/results/m4-boom.md). The data stays outside the repository
(`pip install 'anomaly-detection[boom]'` for the arrow reader).

```sh
uv run anomaly-detection-boom /path/to/boom --cache-dir cache --out-dir out --tag subset \
    --max-days 14 --subset 20,40 --models fixed,seasonal,rcf,tspulse --workers 4
```

`anomaly-detection-ensemble` evaluates the ensemble judgement layer on the model score caches of
the runs above (NAB, SMD, PSM, BOOM, recorded dumps, fault injection labs): single models and
the combination methods side by side, with two alert stages taken from false alarm budgets.
Method and numbers: [docs/results/m5-ensemble.md](docs/results/m5-ensemble.md).

```sh
uv run anomaly-detection-ensemble run --out out/boom.json --boom-root /path/to/boom \
    --boom-cache cache
uv run anomaly-detection-ensemble report out/boom.json
```

For data with real noise, [`examples/inject-lab`](examples/inject-lab) runs a serving engine
under a compressed-day load, injects the same kind of silent failures with ground truth
labels, and replays the dump through the same models (`python -m anomaly_detection.lab.replay`).
Results of the first run: [docs/results/m2-inject-lab.md](docs/results/m2-inject-lab.md).

## Limitations

- Models learn from what they see. A failure that lasts long enough becomes the new normal;
  the sliding window of RCF and the median over past periods of the seasonal model bound how
  long that takes, and detection delay is part of the evaluation for that reason.
- The seasonal model keeps no trend. A fast level change (a launch, a migration) shows up as an
  anomaly until the history catches up.
- Weekly patterns need about two weeks of history before the weekly estimate is used; before
  that the daily estimate is used and weekends can look anomalous.
- RCF is pure Python (rrcf), a few milliseconds per sample and per series. Hundreds of series
  at a one minute interval are fine; a long backfill for each of them is slow. It has no band.
  On a series that is almost flat, rrcf can build a chain-shaped tree that exceeds the recursion
  limit; the forest is then rebuilt and the series is silent until it has refilled.
- rrcf imports `pkg_resources`, so the project pins `setuptools<81`.
- One series, one model: no multivariate detection and no root cause analysis.
- Forecast-band models (statsforecast and similar) are not included; the model registry is the
  place to add them.
- State is not persisted. After a restart a series is silent until its backfill is replayed.
- A series that disappears is not reported as an anomaly. Use `absent_over_time` on the
  original metric or on `anomaly_score`, as shown above.
- Scores are not calibrated probabilities. Thresholds need a look at your own data, and
  `anomaly-detection-eval` is there to help with that.
- Only the Prometheus HTTP API is read. Stores that do not implement `query_range` and
  `query` are not supported.

## License

Apache-2.0, see [LICENSE](LICENSE).
