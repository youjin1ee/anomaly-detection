# Public benchmark: default ensemble against single models

The default model of the sidecar (`ensemble`) against each model on its own, on three public
data sets, replayed one sample at a time.

**The ensemble does not win everywhere.** It has the best warning-alert F1 on NAB, ties on most
other comparisons, and loses to Sub-PCA on SMD and to several single models on PSM critical
alerts.

**These results are not out-of-sample.** The ensemble configuration was chosen
([m7-final-select](results/m7-final-select.md)) using, among other data, NAB, SMD and PSM. Read
them as a check of the shipped default on data that helped choose it, which favours the ensemble.

| data set, alert | ensemble wins against | tie | ensemble loses against |
|---|---|---|---|
| NAB, warning | AWS RCF, rrcf, Sub-PCA, seasonal, static (see the NAB check below) | | |
| NAB, critical | | AWS RCF, rrcf, Sub-PCA, seasonal, static | |
| SMD 6 machines, warning | seasonal | AWS RCF, rrcf, Sub-PCA, static | |
| SMD 6 machines, critical | AWS RCF, seasonal | rrcf, static | Sub-PCA |
| SMD 28 machines, warning (no rrcf) | seasonal | AWS RCF | Sub-PCA, static |
| SMD 28 machines, critical (no rrcf) | AWS RCF, seasonal | static | Sub-PCA |

"Wins" and "loses" mean that the 95% interval of the paired F1 difference excludes 0. PSM is one
unit, so it has no interval: by point estimate the ensemble is level with rrcf on warning alerts
(0.391 and 0.387) and above the others, and on critical alerts it is below rrcf, Sub-PCA, AWS
RCF and seasonal. All comparisons above are with the same rule layer on both sides. Without the
rule layer, static limits score 0.327 on SMD (6 machines) warning alerts, against 0.108 for the ensemble
without it.

![F1 by data set and method](assets/benchmark-f1.png)

## Method

- **Replay.** Every number comes from `update(timestamp, value)`, one sample at a time, through
  the same model and pipeline classes the sidecar runs. No batch path.
- **Methods.** `ensemble` is the default configuration. A single model is the ensemble with that
  one member, so it has the same warm-up and calibration data, alert budgets, alert stages,
  direction handling (`both`) and event matching. Note that this is how the single models are
  compared, not how `model: rcf` or `model: seasonal` behaves in the sidecar, which exports the
  model's own score without calibrated alert stages.
- **Rule layer.** The ensemble has a rule layer (direction by metric kind, minimum band, sparse
  series, drop to zero) that a single model in the sidecar does not. Each method is run with and
  without it. These data sets carry no metric kind, so only the minimum band can act.
- **Alerts.** `warning alert` is tier 1 (score 0.5 or more), `critical alert` is tier 2 (0.9 or
  more). The thresholds come from budgets of 1 and 0.1 alerts per series per day on the
  calibration window. An alert needs 3 consecutive samples, runs up to 10 samples apart merge,
  and it detects a labelled event if it fires between the event start and 5 samples after its end.
- **Units.** A NAB unit is one series. An SMD or PSM unit is a machine with many series (38 and
  25 dimensions, constant ones skipped), hot when any of them is. Precision, recall and F1 are
  event based and pooled over units. No point adjustment.
- **Details and rules fixed in advance:** see [Pre-registration](#pre-registration).

## Results

### NAB: 56 series, 100 labelled events, seeds 0, 1, 2

2 of the 58 files are shorter than 5 days of samples and are left out. 7 hourly files have fewer than 100 calibration samples, so no method can alert on them and their events count as missed. rrcf (10 files) and Sub-PCA (8 files) have no threshold on a few more. The delay is measured from the start of the NAB window, which begins before the anomaly itself.

Warning alert

| method | F1 [95%] | precision | recall | false alerts /unit/day | delay, min | ensemble minus method, F1 [95%] | verdict |
|---|---|---|---|---|---|---|---|
| **ensemble** | 0.374 [0.318, 0.451] | 0.266 | 0.633 | 0.161 | 725 |  |  |
| awsrcf-nab (AWS RCF) | 0.285 [0.240, 0.344] | 0.177 | 0.740 | 0.365 | 585 | +0.089 [+0.034, +0.158] | ensemble wins |
| rcf (rrcf) | 0.279 [0.233, 0.333] | 0.178 | 0.643 | 0.311 | 570 | +0.095 [+0.040, +0.158] | ensemble wins |
| subpca | 0.257 [0.213, 0.315] | 0.158 | 0.680 | 0.416 | 485 | +0.117 [+0.071, +0.173] | ensemble wins |
| seasonal | 0.284 [0.231, 0.348] | 0.197 | 0.510 | 0.237 | 510 | +0.091 [+0.032, +0.151] | ensemble wins |
| fixed (static) | 0.282 [0.204, 0.370] | 0.364 | 0.230 | 0.033 | 970 | +0.092 [+0.011, +0.183] | ensemble wins |

Critical alert

| method | F1 [95%] | precision | recall | false alerts /unit/day | delay, min | ensemble minus method, F1 [95%] | verdict |
|---|---|---|---|---|---|---|---|
| **ensemble** | 0.301 [0.200, 0.396] | 0.677 | 0.193 | 0.005 | 990 |  |  |
| awsrcf-nab (AWS RCF) | 0.358 [0.279, 0.455] | 0.348 | 0.370 | 0.049 | 975 | -0.057 [-0.163, +0.031] | tie |
| rcf (rrcf) | 0.302 [0.237, 0.375] | 0.271 | 0.343 | 0.069 | 990 | -0.002 [-0.082, +0.073] | tie |
| subpca | 0.337 [0.274, 0.409] | 0.297 | 0.390 | 0.070 | 650 | -0.036 [-0.133, +0.050] | tie |
| seasonal | 0.294 [0.191, 0.396] | 0.442 | 0.220 | 0.022 | 550 | +0.007 [-0.085, +0.087] | tie |
| fixed (static) | 0.239 [0.143, 0.333] | 0.586 | 0.150 | 0.006 | 1075 | +0.062 [-0.035, +0.155] | tie |

A check made after seeing the results (not pre-registered): on the 46 files where every method
has a threshold (76 events), the ensemble's warning-alert F1 is 0.397, and its lead still
excludes 0 against AWS RCF (+0.086), rrcf (+0.103), Sub-PCA (+0.129) and seasonal (+0.113), but
not against static limits (+0.076 [-0.024, +0.180]). Critical alerts stay a tie against all five.

### SMD: 6 machines, 188 series, 60 events

The subset is machine-1-4, machine-1-7, machine-2-6, machine-2-9, machine-3-1, machine-3-10. False alerts are per machine, about 31 series each, so the budget per machine is that many times the budget per series. This is why precision is low for every method.

Warning alert

| method | F1 [95%] | precision | recall | false alerts /unit/day | delay, min | ensemble minus method, F1 [95%] | verdict |
|---|---|---|---|---|---|---|---|
| **ensemble** | 0.100 [0.023, 0.228] | 0.056 | 0.467 | 5.238 | 6 |  |  |
| awsrcf-nab (AWS RCF) | 0.080 [0.007, 0.178] | 0.046 | 0.317 | 5.146 | 3 | +0.020 [-0.009, +0.094] | tie |
| rcf (rrcf) | 0.124 [0.061, 0.196] | 0.068 | 0.717 | 8.964 | 3 | -0.023 [-0.068, +0.046] | tie |
| subpca | 0.104 [0.038, 0.197] | 0.057 | 0.667 | 9.166 | 4 | -0.004 [-0.036, +0.050] | tie |
| seasonal | 0.028 [0.000, 0.088] | 0.017 | 0.067 | 3.122 | 6.5 | +0.073 [+0.021, +0.162] | ensemble wins |
| fixed (static) | 0.185 [0.071, 0.456] | 0.120 | 0.400 | 1.877 | 8 | -0.085 [-0.298, +0.005] | tie |

Critical alert

| method | F1 [95%] | precision | recall | false alerts /unit/day | delay, min | ensemble minus method, F1 [95%] | verdict |
|---|---|---|---|---|---|---|---|
| **ensemble** | 0.272 [0.156, 0.447] | 0.174 | 0.617 | 1.996 | 4 |  |  |
| awsrcf-nab (AWS RCF) | 0.139 [0.046, 0.348] | 0.080 | 0.533 | 3.892 | 4.5 | +0.132 [+0.061, +0.172] | ensemble wins |
| rcf (rrcf) | 0.298 [0.214, 0.425] | 0.186 | 0.750 | 2.399 | 5 | -0.027 [-0.074, +0.045] | tie |
| subpca | 0.319 [0.193, 0.522] | 0.202 | 0.750 | 2.024 | 6 | -0.047 [-0.103, -0.007] | ensemble loses |
| seasonal | 0.133 [0.074, 0.253] | 0.078 | 0.467 | 3.910 | 4 | +0.138 [+0.069, +0.219] | ensemble wins |
| fixed (static) | 0.168 [0.062, 0.426] | 0.111 | 0.350 | 1.841 | 7 | +0.104 [-0.057, +0.192] | tie |

### PSM: 1 unit, 25 series, 72 events

One unit, so no intervals. Treat differences here as anecdotal. False alerts are for the whole machine.

Warning alert

| method | F1 [95%] | precision | recall | false alerts /unit/day | delay, min | ensemble minus method, F1 [95%] | verdict |
|---|---|---|---|---|---|---|---|
| **ensemble** | 0.391 | 0.321 | 0.500 | 5.623 | 7 |  |  |
| awsrcf-nab (AWS RCF) | 0.278 | 0.246 | 0.319 | 4.967 | 26 |  |  |
| rcf (rrcf) | 0.387 | 0.305 | 0.528 | 8.721 | 5 |  |  |
| subpca | 0.352 | 0.321 | 0.389 | 8.770 | 6 |  |  |
| seasonal | 0.221 | 0.183 | 0.278 | 5.475 | 16 |  |  |
| fixed (static) | 0.079 | 0.750 | 0.042 | 0.016 | 375 |  |  |

Critical alert

| method | F1 [95%] | precision | recall | false alerts /unit/day | delay, min | ensemble minus method, F1 [95%] | verdict |
|---|---|---|---|---|---|---|---|
| **ensemble** | 0.313 | 0.807 | 0.194 | 0.377 | 32.5 |  |  |
| awsrcf-nab (AWS RCF) | 0.398 | 0.444 | 0.361 | 2.934 | 25 |  |  |
| rcf (rrcf) | 0.473 | 0.397 | 0.583 | 2.213 | 6 |  |  |
| subpca | 0.445 | 0.446 | 0.444 | 1.852 | 10 |  |  |
| seasonal | 0.347 | 0.333 | 0.361 | 4.393 | 20.5 |  |  |
| fixed (static) | 0.079 | 0.750 | 0.042 | 0.016 | 375 |  |  |

### Secondary: SMD, all 28 machines, 889 series, 327 events

All methods except rrcf, which is too slow for this size.

Warning alert

| method | F1 [95%] | precision | recall | false alerts /unit/day | delay, min | ensemble minus method, F1 [95%] | verdict |
|---|---|---|---|---|---|---|---|
| **ensemble** | 0.091 [0.062, 0.127] | 0.052 | 0.373 | 6.070 | 4 |  |  |
| awsrcf-nab (AWS RCF) | 0.070 [0.041, 0.103] | 0.042 | 0.217 | 4.586 | 2 | +0.021 [-0.004, +0.049] | tie |
| subpca | 0.134 [0.096, 0.175] | 0.075 | 0.636 | 9.639 | 2 | -0.042 [-0.076, -0.011] | ensemble loses |
| seasonal | 0.050 [0.029, 0.071] | 0.032 | 0.116 | 3.468 | 2 | +0.042 [+0.016, +0.072] | ensemble wins |
| fixed (static) | 0.180 [0.121, 0.258] | 0.126 | 0.312 | 1.787 | 7 | -0.088 [-0.164, -0.032] | ensemble loses |

Critical alert

| method | F1 [95%] | precision | recall | false alerts /unit/day | delay, min | ensemble minus method, F1 [95%] | verdict |
|---|---|---|---|---|---|---|---|
| **ensemble** | 0.220 [0.173, 0.275] | 0.144 | 0.474 | 2.486 | 4 |  |  |
| awsrcf-nab (AWS RCF) | 0.157 [0.114, 0.210] | 0.095 | 0.450 | 4.165 | 4 | +0.064 [+0.022, +0.106] | ensemble wins |
| subpca | 0.303 [0.246, 0.370] | 0.210 | 0.547 | 1.868 | 5 | -0.083 [-0.131, -0.034] | ensemble loses |
| seasonal | 0.147 [0.106, 0.193] | 0.097 | 0.309 | 3.041 | 5 | +0.073 [+0.033, +0.117] | ensemble wins |
| fixed (static) | 0.170 [0.115, 0.247] | 0.121 | 0.287 | 1.703 | 6.5 | +0.050 [-0.007, +0.103] | tie |

### With and without the rule layer

F1 with the rule layer / without it.

Warning alert

| method | NAB | SMD (6) | PSM |
|---|---|---|---|
| **ensemble** | 0.374 / 0.381 | 0.100 / 0.108 | 0.391 / 0.340 |
| awsrcf-nab (AWS RCF) | 0.285 / 0.281 | 0.080 / 0.069 | 0.278 / 0.253 |
| rcf (rrcf) | 0.279 / 0.263 | 0.124 / 0.123 | 0.387 / 0.402 |
| subpca | 0.257 / 0.239 | 0.104 / 0.109 | 0.352 / 0.368 |
| seasonal | 0.284 / 0.279 | 0.028 / 0.037 | 0.221 / 0.118 |
| fixed (static) | 0.282 / 0.290 | 0.185 / 0.327 | 0.079 / 0.053 |

Critical alert

| method | NAB | SMD (6) | PSM |
|---|---|---|---|
| **ensemble** | 0.301 / 0.304 | 0.272 / 0.262 | 0.313 / 0.440 |
| awsrcf-nab (AWS RCF) | 0.358 / 0.359 | 0.139 / 0.141 | 0.398 / 0.394 |
| rcf (rrcf) | 0.302 / 0.318 | 0.298 / 0.263 | 0.473 / 0.454 |
| subpca | 0.337 / 0.304 | 0.319 / 0.279 | 0.445 / 0.511 |
| seasonal | 0.294 / 0.317 | 0.133 / 0.131 | 0.347 / 0.163 |
| fixed (static) | 0.239 / 0.251 | 0.168 / 0.301 | 0.079 / 0.053 |

On NAB the ensemble with and without the rules is a tie (warning -0.007 [-0.025, +0.012]), so
its warning-alert lead there comes from combining and calibration, not from the rules. On all
28 SMD machines the rules add a little on critical alerts (+0.012 [+0.004, +0.025]). On PSM they
lower the critical-alert F1 of the ensemble from 0.440 to 0.313.

## Detection against false alerts

![Detection against false alerts](assets/benchmark-tradeoff.png)

On NAB the ensemble raises the fewest false warning alerts apart from static limits (0.16 per
series per day, AWS RCF 0.37) while detecting 63% of events (AWS RCF 74%). Its critical alerts
are very precise (0.68) and rare, and detect only 19% of events.

## One example

The series is chosen by rule, not by result: the first NAB `realKnownCause` file by name that
the ensemble can calibrate and that has a labelled window after training. It is one series with
one long labelled window and says nothing about the averages.

![Example series with scores](assets/benchmark-example.png)

## Cost

One process, one series at a time, on a 1 minute SMD series on an ARM64 Linux machine (CPU only).

| method | ms per sample | memory per series, MB (approximate) |
|---|---|---|
| **ensemble** | 0.194 | 16.2 |
| awsrcf-nab (AWS RCF) | 0.106 | 16.3 |
| rcf (rrcf) | 5.179 | 35.6 |
| subpca | 0.047 | 0.6 |
| seasonal | 0.048 | 1.0 |
| fixed (static) | 0.026 | 0.3 |

Time per sample is for the scoring phase. Memory is the growth of the resident set of Python
and the Java child divided over 10 series after warm-up and calibration. The Java heap grows in
steps, so read the two forest rows with AWS RCF in them as rough. The fixed cost of the JVM
process is not included.

## Limitations

- Not out-of-sample for the ensemble (see the top).
- Public benchmark labels are coarse and disputed, and NAB, SMD and PSM are not Prometheus
  service metrics. Absolute F1 is low for every method; do not read it as the precision to
  expect on your metrics.
- No metric kind, so the direction, sparse-series and zero-drop rules are never exercised. The
  silent-failure case the project targets is not tested here.
- The default 2 + 3 days of warm-up and calibration means hourly data never alerts.
- Single models run with default parameters and no per-data-set tuning. On NAB, rrcf cannot
  alert on 3 files and Sub-PCA on 1 where the ensemble and others can: their forest or window is
  not full early enough in the 5 days of coarse data (10 and 8 files without a threshold, against
  7 for the rest). See the check under the NAB table.
- SMD comparisons with rrcf use 6 machines; PSM is one machine; SMD and PSM use one seed. The
  bootstrap covers the choice of units, not the difference between data sets, and no correction
  is made for the number of comparisons.
- The alert rule asks for 3 consecutive samples. The sidecar's `confirm_samples` defaults to 1,
  so alerting directly on `anomaly_tier` fires more often than counted here.

## Reproduce

Linux, [uv](https://docs.astral.sh/uv/), curl and a JDK 17 or newer (`JAVA_HOME`).

```sh
WORKERS=12 scripts/benchmark.sh /path/to/out
uv run --with matplotlib python scripts/plot_benchmark.py --run-dir /path/to/out
```

The script downloads NAB ([numenta/NAB](https://github.com/numenta/NAB), MIT), SMD
([NetManAIOps/OmniAnomaly](https://github.com/NetManAIOps/OmniAnomaly), MIT) and PSM
([eBay/RANSynCoders](https://github.com/eBay/RANSynCoders), data CC BY 4.0) at pinned commits,
and the AWS RCF jars with checked hashes. No data is stored in this repository. With 12 workers
on 12 ARM64 cores the replay took 3 hours and the whole script about 3.5 hours; with the default
4 workers expect about three times that. A stopped run resumes. The numbers are in
[benchmark/results.json](benchmark/results.json).

## Pre-registration

Written and committed before any accuracy number of this benchmark was computed. Only the CPU
cost per sample of each model had been measured, to size the run.

- Data: NAB (58 files), SMD (server machines, 38 dimensions), PSM (25 dimensions). Public only.
- Methods: `ensemble` (default configuration of the sidecar), `awsrcf-nab` (AWS Random Cut
  Forest), `rcf` (rrcf), `subpca`, `seasonal`, `fixed` (static limits). Each also without the
  rule layer. A single model is the ensemble with that one member, default model parameters.
- Replay: one `update(timestamp, value)` per sample. No batch path.
- Windows: the default 2 days of warm-up and 3 days of calibration, counted in samples. NAB
  uses the sampling interval of each file. SMD and PSM take those 5 days from the end of the
  train split (1 sample per minute) and are scored on the whole test split. A NAB file shorter
  than 5 days of samples has nothing to score and is left out for every method.
- Alerts: `warning alert` is tier 1 or more, `critical alert` is tier 2 (budgets of 1 and 0.1
  per series per day, set on the calibration window). An alert is 3 consecutive samples, runs
  up to 10 samples apart merge, and a labelled event is detected by an alert from its start to
  5 samples after its end. On SMD and PSM a machine is hot when any of its dimensions is.
- Metrics: event precision, recall and F1 pooled over units, false alerts per unit per day,
  median detection delay, CPU time per sample and memory per series. No point adjustment.
- Uncertainty: 95% bootstrap over units (files, machines), 2000 draws, the same draw for every
  method, for F1 and for the difference ensemble minus each method. No interval below 6 units.
- Seeds: 0, 1, 2 on NAB (mean reported), 0 on SMD and PSM.
- Subset rule (rrcf costs about 12 ms per sample): the SMD comparison uses 6 machines picked by
  `stratified_subset` (groups by size, evenly spaced ranks of the labelled anomaly rate inside
  a group), for every method. All other methods are also reported on all 28 machines.
- Reading: a difference whose interval contains 0 is a tie. Nothing is tuned after the results.
- Example graph: the first NAB `realKnownCause` file by name that the default ensemble can
  calibrate (at least 100 calibration samples) and that has a labelled window after training.
