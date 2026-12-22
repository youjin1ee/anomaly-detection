# Connect your own metrics store

The detector reads from a store that speaks the Prometheus HTTP API and exposes its scores on
`:8080/metrics`. It only reads from your store. Pick one environment:

- [Docker](#docker)
- [Kubernetes](#kubernetes)
- [Python from a checkout](#python-from-a-checkout)

No public container image is published yet: you build it from this repository.

## How much history do I need?

A model gives no score until it has seen enough samples. At start, each detector replays
`backfill` of history from your store. Sample counts below are at the default `interval: 60s`.
`ensemble` and `seasonal` need days of history whatever the interval is. `awsrcf`, `rcf` and
`subpca` need a fixed number of samples, so at `5m` they take five times as long.

| model (`model:`) | minimum before the first score | recommended `backfill` | default `backfill` |
|---|---|---|---|
| `ensemble` (no `model` section) | 7201 samples (5d): 2d warm-up, 3d calibration | `7d` | `7d` |
| `seasonal`, daily | 2873 samples (2d) | `7d` (its full 7 day lookback) | `15d` |
| `seasonal`, weekly only | 20153 samples (14d) | `15d` or more (it looks back up to 4 weeks) | `15d` |
| `awsrcf` (needs a JVM) | 65 samples (65m) | `1d` | `1d` |
| `rcf` | 1061 samples (17h41m) | `1d` | `1d` |
| `subpca` | 272 samples (4h32m) | `1d` | `1d` |
| `static` | 1 sample | any | `1d` |

- **`seasonal` replays 15 days by default.** Without a `seasonality` it uses daily and weekly: it
  scores from 2 days on the daily pattern and switches to the weekly one once it has 14 days, so
  15 days starts it with both.
- **`defaults.backfill` overrides every default above,** for each detector that sets no `backfill`
  of its own. With `defaults.backfill: 1d`, a seasonal detector gets 1 day and gives no score
  after a restart until the second day has arrived live.
- **With less history than the minimum** there is no `anomaly_score` for the series and
  `anomaly_detector_ready` is 0. The detector keeps learning from live samples, but nothing is
  saved: after a restart it starts again from what `backfill` replays. If `backfill` is shorter
  than the minimum, every restart means waiting again.
- **Your store's retention must cover the backfill.** Prometheus keeps 15 days by default
  ([storage docs](https://prometheus.io/docs/prometheus/latest/storage/)), VictoriaMetrics one
  month ([retention](https://docs.victoriametrics.com/victoriametrics/single-server-victoriametrics/#retention)).
- **`seasonal` inside the ensemble** takes part only for a series with a daily cycle: day-lag
  correlation 0.5 or more, measured once, when the 5 days of warm-up and calibration end.
- `warmup_samples` adds its own minimum. For the ensemble,
  `anomaly_detector_training_samples_remaining` shows how many samples are still missing.
- `toto` and `tspulse` are experimental extras and are not covered here.
- **Over the [MCP datasource](reference.md#read-metrics-over-mcp) a long backfill is slow.** A
  request holds 60 points per series and at most two requests start per second. A 15 day
  `seasonal` backfill at 60s is 361 value requests and as many for the `timestamp_query` that MCP
  requires: at least about 6 minutes per detector, about 3 with `pair_queries: true`. Detectors
  share the limit, so their times add up. These times are calculated from the request pace, not
  measured.

`validate --check` tells you, per detector, whether your store and your `backfill` are enough and
roughly when scoring starts.

## Docker

Needs Docker with Compose. From the repository root:

```sh
git clone https://github.com/youjin1ee/anomaly-detection.git
cd anomaly-detection/examples/quickstart
```

1. In `config.yaml`, replace the query with one that exists in your store.
2. Point at your store. For a store on this machine use `host.docker.internal`, not `localhost`:

   ```sh
   export METRICS_URL=http://host.docker.internal:9090
   ```

3. Build, check, start:

   ```sh
   docker compose build
   docker compose run --rm detector validate --config /etc/anomaly-detection/config.yaml --check
   docker compose up -d
   ```

4. It works when the check ends with `check passed`, and after the backfill:

   ```sh
   curl -s localhost:8080/readyz          # ready
   curl -s localhost:8080/metrics | grep -E '^anomaly_(score|detector_ready)'
   ```

**Linux, store listening only on 127.0.0.1.** `host.docker.internal` is the Docker bridge address
there, so it cannot reach a loopback-only store (`connection refused`). Either let the store
listen on the bridge address too, or share the host network (set `server.listen: 127.0.0.1:8080`
in `config.yaml` to keep `/metrics` private):

```sh
docker run -d --name anomaly-detection --network host -e METRICS_URL=http://127.0.0.1:9090 \
  -v "$PWD/config.yaml:/etc/anomaly-detection/config.yaml:ro" anomaly-detection:local
docker exec anomaly-detection anomaly-detection validate \
  --config /etc/anomaly-detection/config.yaml --check
```

**Store in another Compose project.** Put the detector on the store's network and use the
store's service name in `METRICS_URL`. Add to `compose.yaml`:

```yaml
    # under services.detector
    networks: [store]
# at the top level
networks:
  store: {external: true, name: <project>_default}
```

## Kubernetes

[`examples/kubernetes/sidecar.yaml`](../examples/kubernetes/sidecar.yaml) runs the detector plus a
small Prometheus that keeps the scores for one day. Your own store is only read.

1. Build and push an image your cluster can pull, on the architecture of your nodes:

   ```sh
   docker build -t <registry>/anomaly-detection:<tag> .
   docker push <registry>/anomaly-detection:<tag>
   ```

   For a local kind cluster, skip the push and run `kind load docker-image <name>:<tag>`.

2. `cp examples/kubernetes/sidecar.yaml my-detector.yaml`, then edit the `image`,
   `datasource.url` (for example `http://<service>.<namespace>.svc:9090`) and the detector query.
3. Apply and check from inside the pod, so DNS and network policies are the real ones:

   ```sh
   kubectl create namespace anomaly-detection
   kubectl -n anomaly-detection apply -f my-detector.yaml
   kubectl -n anomaly-detection wait --for=jsonpath='{.status.phase}'=Running pod -l app=metrics-store
   kubectl -n anomaly-detection exec deploy/metrics-store -c anomaly-detection -- \
     anomaly-detection validate --config /etc/anomaly-detection/config.yaml --check
   ```

4. It works when the check passes and the rollout finishes (ready means the backfill is done):

   ```sh
   kubectl -n anomaly-detection rollout status deploy/metrics-store --timeout=15m
   kubectl -n anomaly-detection port-forward deploy/metrics-store 9090 8080
   curl -s localhost:8080/metrics | grep -E '^anomaly_(score|detector_ready)'   # other terminal
   ```

After editing the ConfigMap, run
`kubectl -n anomaly-detection rollout restart deploy/metrics-store` (this drops the one day of
stored scores). For a longer comparison with durable scores, use the
[shadow deployment](../examples/kubernetes/shadow/shadow.yaml).

For a token or a private CA, create a Secret and add it to the `anomaly-detection` container and
the pod's `volumes`, then refer to it in the config (`${METRICS_TOKEN}`, `tls.ca_file`):

```yaml
# container
env:
  - name: METRICS_TOKEN
    valueFrom: {secretKeyRef: {name: metrics-auth, key: token}}
volumeMounts:
  - {name: ca, mountPath: /etc/metrics-ca, readOnly: true}
# pod
volumes:
  - name: ca
    secret: {secretName: metrics-ca}
```

## Python from a checkout

Needs Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/youjin1ee/anomaly-detection.git
cd anomaly-detection
uv sync
cp examples/quickstart/config.yaml my-config.yaml   # replace the query
export METRICS_URL=http://localhost:9090
uv run anomaly-detection validate --config my-config.yaml --check
uv run anomaly-detection run --config my-config.yaml
```

It works when the check ends with `check passed` and `curl -s localhost:8080/readyz` says `ready`.

**Without a JVM the AWS RCF member of the ensemble (`awsrcf-nab`) is off.** The check and the log
say so, the other members keep scoring, and `anomaly_component_active{component="awsrcf-nab"}`
is 0. The container image includes the JVM. To use it from a checkout see
[AWS RCF Java integration](design.md#aws-rcf-java-integration).

## Your store

Put these under `datasource:`. `${VAR}` is replaced from the environment in that section only.
With Docker, pass each extra variable and file into the container (`environment:` and `volumes:`
in `compose.yaml`).

| store | datasource | run against |
|---|---|---|
| Prometheus | `url: http://prometheus:9090` ([API](https://prometheus.io/docs/prometheus/latest/querying/api/)) | yes, 3.15.1 |
| VictoriaMetrics single | `url: http://victoriametrics:8428` ([API](https://docs.victoriametrics.com/victoriametrics/single-server-victoriametrics/#prometheus-querying-api-usage)) | yes, 1.156.0 |
| VictoriaMetrics cluster | `url: http://vmselect:8481`, `path_prefix: /select/0/prometheus` (0 is the account ID, [URL format](https://docs.victoriametrics.com/victoriametrics/cluster-victoriametrics/#url-format)) | no, config only |
| Thanos Querier | `url: http://thanos-query:10902` (your `--http-address` port; add `path_prefix` if you set `--web.route-prefix`, [docs](https://thanos.io/tip/components/query.md/)) | no, config only |
| Mimir | `url: http://mimir:8080`, `path_prefix: /prometheus`, `headers: {X-Scope-OrgID: <tenant>}` ([HTTP API](https://grafana.com/docs/mimir/latest/references/http-api/)) | no, config only |
| Cortex | as Mimir, with your Cortex address ([HTTP API](https://cortexmetrics.io/docs/api/)) | no, config only |

The Mimir and Cortex ports depend on your deployment.

Authentication and TLS:

```yaml
datasource:
  url: https://metrics.example.org
  auth: {type: basic, username: reader, password: "${METRICS_PASSWORD}"}   # run against: yes
  # auth: {type: bearer, token: "${METRICS_TOKEN}"}                        # tests only
  # auth: {type: bearer, token_file: /run/secrets/metrics-token}
  tls:
    ca_file: /etc/anomaly-detection/ca.pem                                 # private CA, run against: yes
```

## Scrape the scores

Add the detector to your Prometheus (use an address your Prometheus can reach):

```yaml
scrape_configs:
  - job_name: anomaly-detection
    static_configs:
      - targets: ["anomaly-detection:8080"]
```

The Docker quickstart publishes the port on `127.0.0.1` only; change `ports` in `compose.yaml` if
the scraper runs elsewhere (the endpoint has no authentication). In Kubernetes,
`kubectl -n anomaly-detection expose deployment metrics-store --name anomaly-detection --port 8080`
makes the target `anomaly-detection.anomaly-detection.svc:8080`.

## One alert rule

For an ensemble detector, `anomaly_tier` is 1 for a warning alert and 2 for a critical alert.

```yaml
groups:
  - name: anomaly-detection
    rules:
      - alert: MetricAnomaly
        expr: anomaly_tier >= 1
        labels: {severity: warning}
        annotations:
          summary: "{{ $labels.detector }} is outside its expected range"
```

Single models have no tier: alert on `anomaly_score` instead. A series without a fresh value is
not exported, so also alert on silence, for example `absent_over_time(anomaly_score[15m])`.

## Memory

The example manifest requests 512Mi and limits at 1536Mi (Python plus the JVM, whose heap is
capped at 512 MB). One ensemble series with a 7 day backfill used about 290 MiB in the Docker
quickstart. Memory grows with the number of series (about 1 MB per series in the JVM alone), so
keep queries aggregated. `validate --check` in the same container needs memory of its own.

## Troubleshooting

Messages from `validate --check` and the log.

| message | what to do |
|---|---|
| `environment variable METRICS_URL is not set` | export it, or pass it into the container |
| `cannot resolve the host name` (DNS) | check the name; in Kubernetes use `<service>.<namespace>.svc`, in Docker be on the store's network |
| `connection refused` | wrong port, or `localhost` used inside a container; on Linux see the loopback note above |
| `no answer from ... within 30s` | firewall or network policy; raise `datasource.timeout` for a slow store |
| `TLS failed ... CERTIFICATE_VERIFY_FAILED` | set `tls.ca_file`; the certificate must name the host in `url` |
| `HTTP 401` or `HTTP 403` | token or password; Mimir and Cortex with tenants also need `X-Scope-OrgID` |
| `there is no Prometheus API at ...` | fix `path_prefix` (HTTP 404; VictoriaMetrics answers 400 `unsupported path`) |
| `query failed: HTTP 400` or `422` | the store rejected the PromQL; try it in the store's UI |
| `the query returns no series` | the metric or label does not exist in this store |
| `series now, only N are kept` | aggregate the query (`sum by (...)`) or raise `max_series_per_detector` |
| `short history` | wait until the printed time, or keep more history in the store |
| `backfill ... replays N samples, this model needs` | raise `backfill` for that detector |
| `ensemble member awsrcf-nab is off` | no JVM: use the container image, or see Python from a checkout |
| `backfill of <name> failed, retrying` (log) | same causes as above; run the check |
| `ImagePullBackOff` or `InvalidImageName` | replace `<registry>/anomaly-detection:<tag>` with an image you pushed |
| `/readyz` says `backfill not complete` | still replaying, or the store query fails: read the log |
