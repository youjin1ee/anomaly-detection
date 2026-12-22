# Design notes

Implementation choices of the first milestone and the evidence behind them.

## RCF implementation: rrcf

Requirement: installs cleanly on linux/arm64 and linux/amd64, licence MIT, BSD or Apache-2.0,
no JVM by default.

| candidate | result |
|---|---|
| AWS Java implementation (Apache-2.0) via a JPype wrapper | needs a JVM and a jar in the image, heavier image and one more moving part for air-gapped installs. Implemented later as an optional model, see [AWS RCF (Java) integration](#aws-rcf-java-integration) |
| AWS Rust crate | no Python binding found in this investigation |
| PyPI `randomcutforest` | does not exist (404 on the PyPI JSON API) |
| `pyrcf` | unrelated project (robot control) |
| rrcf 0.4.4 (MIT, kLabUM) | pure Python, depends on numpy only |

Checked on the ARM64 test machine (Python 3.12, numpy 2.5.5):

- `uv pip install rrcf` builds from the sdist (pure Python, no compiler needed) and works.
- Import fails without `pkg_resources`. rrcf does not declare setuptools, and setuptools 81
  and newer do not ship `pkg_resources`, so the project pins `setuptools<81` and rrcf `==0.4.4`.
- Cost: about 3.4 ms per update with 40 trees, sample 256, 8 dimensions; about 1.5 ms with
  20 trees and sample 128. The evaluation measured about 5 ms per sample inside the harness.
- Duplicate points (a constant series) are handled; a test covers it.
- The release is from 2023 and the project is barely maintained. That is the main risk, and the
  reason the model sits behind the registry interface.

amd64: every compiled dependency (numpy, pydantic-core, PyYAML) has a manylinux x86_64 wheel in
`uv.lock`, and rrcf is pure Python. The amd64 image build itself was not run (the test machine
is arm64 only).

## Model design choices

- One interface, `update(timestamp, value) -> ModelOutput | None`. Direction, tolerance, the
  low-traffic floor and the warm-up guard are in `SeriesPipeline`, shared by all models.
- A model that cannot produce a band (RCF) returns `None` for lower and upper and the band
  series are simply not exported for it.
- Seasonal baseline: values at the same slot of earlier periods, pooled with neighbouring
  slots, then median and MAD. The longest period with enough points wins. Defaults came from a
  sweep on tuning seeds: a narrow pool and a small `band_k` gave many false alarms on the
  steepest signal (request rate), `band_k` 6 with `slot_window` 8 removed them without
  slowing detection.
- RCF: values are normalised with the trailing median and MAD, stacked into shingles, and the
  mean CoDisp over the trees is divided by its own recent 99th percentile and squashed. The
  model sees shape; after a failure has lasted long enough to fill the sample with the new
  level, its score decays. That limits detection to the start of a failure.
- `expected` of RCF is a trailing median, used only for direction, tolerance and the floor.

## Runtime choices

- Threads, one per detector, and the standard library HTTP server: few dependencies, enough
  for hundreds of series. Revisit if the load measurements say otherwise.
- Evaluation times are aligned to the interval grid so seasonal slots match the backfill.
- Exposition is built at scrape time from state. A series that has no fresh value is not
  exported; there is no stale gauge to clean up.
- State is not persisted. Backfill replays history at start. If the store returns nothing at
  start (for example freshly written data is not searchable yet), series that appear later get
  a history replay on a later evaluation (at most once per two intervals), so a model is not
  left cold.
- Detector-level limits (`max_series_per_detector`, `max_series_total`) are enforced at model
  creation and the number of skipped series is exported.

## Found while testing the compose demo

- Seed data without the labels that scraping adds made a second series that `sum()` doubled.
  The seed now carries the same `job` and `instance` labels.
- The first backfill returned nothing because the store had not made seeded data searchable yet.
  This led to the late backfill described above.

## AWS RCF (Java) integration

Optional model `awsrcf` (`models/awsrcf.py`, `sidecar/awsrcf/AwsRcfBridge.java`). Measurements are
in [docs/results/m3-poc-awsrcf.md](results/m3-poc-awsrcf.md).

### Where the library comes from

- Maven Central, group `software.amazon.randomcutforest`: `randomcutforest-core` and
  `randomcutforest-parkservices` 4.4.0 (Apache-2.0), plus the jackson jars that parkservices
  declares. They are not in the repository and not in the default install.
- The Rust crate in the same repository (`rcflib`, version 4.0.0 in its `Cargo.toml`) has no
  Python binding and no PyPI package. PyPI `randomcutforest` does not exist.
- The upstream `python_rcf_wrapper` directory calls the Java classes through JPype and ships
  4.0.0-SNAPSHOT jars. It is not a package either.

### How it is connected

| option | judgement |
|---|---|
| JPype, JVM in the Python process | extra native Python dependency (a wheel for each architecture), one crash or out-of-memory takes the sidecar down, JVM heap and Python heap share one process limit. One-step latency is about the same as the child process (see results) |
| Rust binding | would have to be written and built for two architectures. Not done |
| Java child process, line protocol on stdin and stdout (chosen) | no Python dependency; the JVM is a separate process with its own heap limit; one JVM serves all series of the Python process; `java` plus six jars, no compiler at run time |

The Python adapter keeps one shared child. `NEW`, `U`, `DEL` and `MEM` are the whole
protocol (see the header of `AwsRcfBridge.java`). The child ends when its stdin closes, so a
crashed or killed parent leaves no orphan. If the child dies, the next call raises and the next
model creation starts a new one; series state is lost, as after any restart.

"Optional extra" means the jars and the JVM, not a Python extra: nothing changes for a default
install, `import anomaly_detection.models` does not touch Java, and creating an `awsrcf` model
without `ANOMALY_AWSRCF_HOME` fails with a message that names the variable.

```sh
# on a machine with a JDK: jars from Maven Central into one directory, then
scripts/build-awsrcf-bridge.sh /path/to/awsrcf      # writes awsrcf-bridge.jar there
export ANOMALY_AWSRCF_HOME=/path/to/awsrcf ANOMALY_AWSRCF_JAVA=/path/to/jre/bin/java
export ANOMALY_AWSRCF_JAVA_OPTS="-Xmx2g -XX:+UseParallelGC -XX:ParallelGCThreads=2"
```

The runtime needs only the `java.base` module (checked with a `jlink` image). For a container,
that is the part to copy into the image.

### What the library gives

| class | output used here |
|---|---|
| `RandomCutForest` (core) | anomaly score of the sample before it is added. No threshold, no band |
| `ThresholdedRandomCutForest` | RCF score, anomaly grade (0 for normal, up to 1), the threshold it keeps (adapts to the score history, `anomalyRate` and `zFactor`). Expected values only when it flags an anomaly. No band |
| `RCFCaster` | the above plus a forecast of the next `forecastHorizon` samples with `lower` and `upper` per step, calibrated from the forecast errors seen so far (`SIMPLE`, `MINIMAL` or `NONE`) |

### Modes and the score mapping

- `caster` (default): the forecast made after sample t is the expected value and band of
  sample t+1, so `ModelOutput` carries `expected`, `lower` and `upper` for the sample being
  scored. Horizon 1. Until the first forecast exists the band is `None` and `expected` is a
  trailing median.
- `trcf`: no band, `expected` is the trailing median like `rcf`.
- `rcf`: plain forest. Raw score divided by `score_div` (default log2 of the sample size, the
  normalisation the NAB entry of AWS used) and capped to [0, 1].
- `trcf` and `caster` score: `logistic((raw / threshold - 1) / threshold_width)`, 0.5 at the
  threshold the library itself keeps. `score_from: grade` uses the anomaly grade instead.
  The first mapping fires at the library's own threshold and so far too often for a
  per-record alert (numbers in the results). It is kept because it is a fixed, documented rule
  that was not fitted to NAB; the grade variant is the alternative that was measured.
- Direction, tolerance and the low-traffic floor stay in `SeriesPipeline`, as for every model.

### Limits of this integration

- A series is a forest in the JVM heap, 0.9 to 1.2 MB at sample size 256, so memory, not time,
  limits how many series one child serves. Several children would be needed beyond that.
- Calls are serialised in one lock per child. Series are processed one after the other.
- State is not persisted: a restart replays the backfill, which costs about as much per sample
  as live scoring.
- Only linux/arm64 with Temurin 21 was run. amd64 was not.

## Sub-PCA

Model `subpca` (`models/subpca.py`), numpy only.

### Origin and licence

- TSB-AD (TheDatumOrg/TSB-AD, NeurIPS 2024 benchmark) ranks Sub-PCA first among univariate
  detectors. Its `LICENSE` is Apache-2.0, checked on the `main` branch on 2026-11-26. Its
  `models/PCA.py` is adapted from pyod, which is BSD-2-Clause.
- No code is copied or vendored. Only the idea (PCA over sliding subsequences) and the
  published default parameters were used. The implementation here is written from the method
  description.

### What TSB-AD does and what is different here

| | TSB-AD `Sub_PCA` | `subpca` here |
|---|---|---|
| mode | offline, one fit on the whole series, then scores the same series | streaming, refit on a moving span of recent subsequences |
| window | dominant autocorrelation period (rank 1), 125 if none in 3 to 300 | fixed, default 16 |
| components | `n_components=None` (all); the grid also has 0.25, 0.5, 0.75 | default 0.75 of the variance (the top of their grid) |
| score | sum over the selected eigenvectors of the distance to the vector divided by the explained variance ratio | root mean square reconstruction error, as asked for this project |
| normalisation | z-score per column | trailing median and MAD of the training span |

All components with a reconstruction error would give an error of zero, so a component count
below the window length is required here.

### Defaults and why

| parameter | default | reason |
|---|---|---|
| `window` | 16 | see the NAB sweep below: windows 6 to 20 all land at 17 to 24, 16 is inside the TSB-AD style range and short enough to refit often. Not tuned per file |
| `n_components` | 0.75 | from the TSB-AD grid; a share of the variance adapts to the file instead of a fixed count |
| `train_size` | 1024 | about 3.5 days at 5 minute data, the same span as the default `sample_size` of `rcf` |
| `min_train` | 256 | first score after 256 subsequences, which is record 271 for window 16. Enough for a stable PCA of 16 dimensions |
| `retrain_every` | 64 | an SVD of 1024 x 16 takes about a millisecond, so it is cheap. Refitting every 288 instead cost 6 to 8 NAB points in the sweep, because the model lags behind drift |
| `exclude_score` | off | see below |
| score | `log(1+r) / (log(1+r) + log(1+2))` | `r` is the error divided by the 99th percentile of the training errors. A logistic saturated at exactly 1.0 on NAB (errors reach millions of times the reference), which ties records that a threshold must rank |

### Leaving high scores out of the fit

The earlier `exclude_score` and `exclude_max_run` options are replaced by the shared new-normal
guard `hold` (see [New-normal guard](#new-normal-guard)). On the 58 NAB files the old options
cost score (17.8 off, 16.3 and below on) because NAB has many level shifts. The guard is off by
default for the same reason; its measurements are in
[docs/results/m6-new-normal.md](results/m6-new-normal.md).

## New-normal guard

Code: `models/hold.py` (`HoldGate`), used by `awsrcf` (mode `rcf` only), `rcf`, `subpca` and
`seasonal` through `hold: true`. Off by default.

- A sample is held (not learned) when its model score is at or above the 0.99 quantile of the
  model's own scores of learned samples over the last 3 days. This is surprise `-log10 p >= 2`
  of the ensemble calibration, without the tail fit.
- A run of held samples that lasts `hold_max_seconds` (default 21600, 6 hours) is accepted as the
  new normal: learning resumes until the score has been below the threshold for 15 minutes.
- Lengths are in series time, so one setting fits every sampling interval.
- Per model: `awsrcf` skips the forest update in the Java bridge (`U` takes a raw score limit
  and replies `held`); `rcf` forgets the scored point again and does not add the value to the
  normalisation or CoDisp history; `subpca` leaves held samples, and every subsequence that
  contains one, out of the fit; `seasonal` does not store held samples. `trcf` and `caster`
  have no score-only path in the library classes used here and reject `hold`.
- The 6 hour default was set before the evaluation, from the length of a failure (minutes to a
  few hours) against a level shift (days). It was not tuned; the evaluation shows that no
  single value serves both the fault lab and NAB.

### NAB result

One run, no per-file parameter (`anomaly-detection-nab run --models subpca`): standard 17.8,
reward_low_FP_rate 14.3, reward_low_FN_rate 19.6 at one corpus threshold of 0.5985. At the
fixed threshold 0.5 the standard score is 5.0. The sweep over window (6, 8, 12, 16, 20),
components (0.5, 0.75, 2, 3) and refit period (64, 288) gave 7.6 to 24.1, the best being
window 6 with 3 components refitted every 64 samples. That setting was not adopted: it was
chosen on the same corpus it is scored on, and a window of 6 is not a subsequence in the
sense of the method.

## Ensemble judgement layer

Code: `src/anomaly_detection/ensemble/` (calibration, combination, rules, stages), the sidecar
model `models/ensemble.py`, the evaluation tool `harness/ensemble_*.py`. Measurements are in
[docs/results/m5-ensemble.md](results/m5-ensemble.md).

### Why several models

No single model won on every data set (m2 to m4 results): AWS RCF with the NAB setting on NAB and
SMD, Sub-PCA on PSM, the fixed range and AWS RCF (caster) on large faults of an LLM serving
trace. The false alarm ranking is different again (awsrcf-nab and fixed lowest, seasonal and
awsrcf caster highest). The gap between the best threshold and the operating rule (score at
least 0.5 for three samples) was large for every model, and the scores do not share a scale
(awsrcf concentrates in 0.97 to 0.9999, fixed is 0 or 1). So the layer has to bring the models to
one scale first, and the thresholds have to come from a false alarm budget, not from 0.5.

### Score calibration

Per model and per series, from the calibration window (default 3 days right after the warm-up,
at least 300 samples so that hourly series get more days):

- surprise `x = -log10 p`, `p` being the probability that a normal sample of this series scores
  at least this high. One scale for every model, higher is more anomalous, capped at 8.
- body: empirical, `p = (rank + 1) / (n + 1)` (the plus one is the usual conformal p-value, so
  a score at or above the window maximum has `p = 1 / (n + 1)`, never 0).
- tail: above the 90th percentile of the window the excesses get a generalised Pareto
  distribution, fitted by probability weighted moments (closed form, numpy only). A score above
  everything in the window then still gets a finite `x` that grows with the score.
- shape clamped to [0, 0.5]. Scores are bounded, which would call for a negative shape, but a
  heavier tail only raises `p` of large scores, so the clamp errs towards fewer alerts.
- no tail (fewer than 20 excesses, or discrete scores such as the 0/1 of `fixed`): empirical body
  only. Everything above the maximum ties at `log10(n + 1)`.
- fewer than 100 scores in the window: the model is left out for that series.

Why a tail model: the maximum of a short window does not represent the tail. On BOOM the
threshold taken from the calibration window maximum with a floor of 0.5 stayed in budget but let
some series go silent forever, without the floor it exceeded the budget 2.5 to 5 times
(docs/results/m4-boom.md). Options considered:

| option | judgement |
|---|---|
| rank or quantile only | ties above the window maximum, no information about how far above |
| z-score or logistic of the raw score | needs a distribution assumption per model, scores are bounded and discrete |
| extreme value fit of block maxima | blocks of a 3 day window are too few |
| generalised Pareto over a threshold (chosen) | uses the top 10 percent of samples, closed form fit, the extrapolation is explicit and can be switched off (`extrapolate=False`) for comparison |

### Combination

All inputs are surprise values, so they can be compared and averaged.

| method | combined score | meaning |
|---|---|---|
| `max` (or) | highest surprise | any model alone alerts |
| `mean` | mean over the models that gave a score | evidence adds up, one model rarely alerts alone |
| `vote` (m of k) | m-th highest surprise | at least m models agree |
| routing | by metric kind, see `combine.ROUTES` | request: fixed and awsrcf, latency: 2 of 3, error: fixed and awsrcf-nab, resource: subpca and awsrcf-nab, other: or of the three |

The default members are `awsrcf-nab`, `subpca` and `fixed` (data based range: half the minimum and
1.5 times the maximum of the warm-up). `seasonal` is in the default only through periodic
routing (next section).

### Periodic routing

`seasonal` is strong on series with a clear daily cycle and weak or noisy on the rest, so it is
added per series. `ensemble/periodicity.py` measures the daily strength on the data before the
evaluation window: correlation of the series with itself one day later, after averaging into 48
bins per day and removing the one-day trailing level. Under two days of data, under half a day of
finite pairs or a flat series give NaN, which counts as not periodic. A series with strength at
least `EnsembleSpec.gate` also takes `seasonal` into the mean (`combine.GATE_MODES`: `mean4`
equal weight, `w3` weight 3, `only` seasonal alone); the other series keep the mean of the three
members. The rule layer stays as it is. The gate and the mode are chosen by leave-one-dataset-out
(`harness/routing_select.py`); results in [docs/results/m6-periodic-routing.md](results/m6-periodic-routing.md).

The sidecar model `models/ensemble.py` has it as `seasonal_gate` (default 0.5, `null` switches it
off; ignored when `seasonal` is listed in `members`, which then always counts). It runs a
`seasonal` member next to the others from the first sample, because the strength is not known
before calibration ends. At the last calibration sample it calls the same `daily_strength` on the
values seen so far (warm-up plus calibration), as `prepare_series` does on the array path, and
keeps the answer: above the gate the member stays and joins the mean (`with_seasonal`, `mean4`),
below it (or NaN) the member is dropped from the series. The decision is not revisited, so a
series that becomes periodic later stays without `seasonal` until the next restart. A test
compares the streamed scores and tiers with the array path on a periodic and a non-periodic
synthetic series.

### Rule layer

Ideas from the decision rules of Grafana's promql-anomaly-detection (Apache-2.0). No code was
copied. Expected value is the median of 48 samples spread over the last day, so the rules need
nothing from the model.

| rule | effect |
|---|---|
| direction by kind | latency and error series count rises only |
| minimum band | deviations up to 5 percent of the series scale (99th percentile of the calibration window) or of the expected value are ignored, and falls while the expected value is below 5 percent of the scale |
| sparse | a request series below 5 events per minute in the calibration window is left out (needs a known unit) |
| zero drop | a request series that is 0 where it was above 0 one day earlier alerts at once (needs that 0 is a real zero) |

Suppression applies before the thresholds are taken, the forced alert after, so one forced event
in the window does not raise the thresholds.

### Two stages from one score

The stage thresholds come from the same combined score and two budgets (setting, default 1 alert
per unit per day for a warning alert, 0.1 for a critical alert). On the calibration window the held score (smallest of the last 3 values, the `for: 3`
clause) is clustered like the alert merge rule. The peaks of the clusters get an exponential tail
(peaks over threshold: the 10 highest peaks above the next one, mean excess as scale) and the
threshold is the level at which `rate = budget`. With fewer than 3 peaks the scale is one
decade of surprise. This is needed because budget 0.1 per day on a 3 day window means 0.3 alerts,
which the alert count of the window cannot express. A threshold above the cap means the unit is
silent for that stage.

The sidecar model `ensemble` (the default model, see the next section) streams the same steps (warm-up, calibration, scoring) and returns
`score` (0.5 at the first threshold, 0.9 at the second, 1.0 for a forced alert) and `tier` (0, 1
or 2), exported as `anomaly_tier`. A test keeps it equal to the array path. The alert rule
stays outside: `anomaly_score >= 0.5` for 3 minutes is a warning alert, `>= 0.9` a critical
alert. The
backfill must cover warm-up and calibration (default 2 + 3 days) after every restart.

```yaml
detectors:
  - name: request_rate
    query: sum(rate(vllm:request_success_total[1m]))
    interval: 5m
    backfill: 7d  # warm-up 2 days + calibration 3 days, plus margin
    model:
      kind: ensemble
      params:
        metric_kind: request   # the rule layer: direction, sparse series, zero drop
        zero_is_real: true
```

### Default configuration (decided 2026-11-30)

A detector without a `model` section runs `kind: ensemble` with no parameters:

| setting | default |
|---|---|
| members | `awsrcf-nab`, `subpca`, `fixed`; `seasonal` when the daily strength is at least 0.5 |
| combination | `mean` (was `max` before this decision) |
| rule layer | on, `metric_kind: other` |
| hold | off (no `hold` anywhere in the members) |
| stages | budgets 1 and 0.1 alerts per series per day, `anomaly_tier` |
| warm-up, calibration | 2 and 3 days. an unset `backfill` is 7 days for such a detector (15 days for `seasonal`, 1 day for others); an explicit `defaults.backfill` overrides these |

Why this and not another: the selection in [m7-final-select](results/m7-final-select.md) ranked 21
candidates with a pooled objective over 8 data sets and a leave-one-dataset-out check. The top
four (`seasonal` always, or from a strength of 0.4, 0.5 or 0.6) could not be told apart, with
every paired interval containing 0. The one with 0.5 is the configuration of the sixth
milestone, had the highest leave-one-out mean F1, and keeps `seasonal` out of series where it was
noisy. `hold` was lower on 6 of 7 `awsrcf-nab` candidates, so it stays off.

Single model configurations (`model: seasonal`, `rcf`, ...) are unchanged. A config that gave
`kind: ensemble` with explicit `members` before now also gets the gated `seasonal` and `mean`
unless it sets `combine: max` and `seasonal_gate: null`.

#### JVM and the image

`awsrcf-nab` needs Java. The `Dockerfile` has an extra stage on `eclipse-temurin:21-jdk-jammy`
(jammy so the glibc stays older than the final image's): it downloads the five jars of
[AWS RCF](#aws-rcf-java-integration) from Maven Central against pinned SHA-256 hashes, builds the
bridge jar from `sidecar/awsrcf` with `scripts/build-awsrcf-bridge.sh`, and links a runtime with
`jlink --add-modules java.base`. The final stage copies `/opt/awsrcf/jre` (39 MB) and
`/opt/awsrcf/jars` (2.7 MB) and sets `ANOMALY_AWSRCF_HOME`, `ANOMALY_AWSRCF_JAVA` and
`ANOMALY_AWSRCF_JAVA_OPTS="-Xmx512m -XX:+UseSerialGC"`. The image grows from 233.6 MB to 276.6 MB
(+43.0 MB, arm64 build). The build needs network access to Maven Central; amd64 was not built.

Without a JVM or jars (a pip install, a custom image) the member is left out, not fatal:

- one `WARNING` per process names the reason (`ANOMALY_AWSRCF_HOME` not set, no `java`, the
  bridge did not start); later series of the process do not retry the start
- `anomaly_component_active{component="awsrcf-nab"}` is 0 for every series, from the first sample
- thresholds are taken on the remaining members, so the scores are still calibrated, but the mix
  is not the one that was evaluated. Alert on `anomaly_component_active == 0` if that matters
- if the Java process dies while running, the same happens for the series that notice it
  (member off, warning, metric 0); a restart is needed to bring it back

### Limits

- Calibration assumes the window is normal. Anomalies inside it raise the thresholds; the
  evaluation counts them as normal, as a deployment without labels would.
- A series with few values in the window (sparse data) stays silent.
- Per unit budgets are not guaranteed out of sample: data drift after the window and anomalies in
  the window move the real rate (numbers in the results document).
- The ensemble exports no band (`anomaly_upper_band` and `anomaly_lower_band` are absent); the
  rule layer's minimum band is an internal suppression, not an output.
- Cost of the default (arm64, one core each for Python and the JVM; see the results document):
  1.4 to 2.7 s per series to replay the 5 days of warm-up and calibration (1 to 100 series), 0.2 to
  0.45 ms per sample afterwards (0.3 to 0.65 s per series and day at 1 minute spacing), Python
  60 to 260 MB and the JVM 300 MB for 100 series with `-Xmx256m` (790 MB with the default heap
  options, which is why the image sets them). Not measured above 100 series.
- The streaming rule layer indexes the last day by sample count, the array path by grid
  position, so they differ for series with missing samples.
