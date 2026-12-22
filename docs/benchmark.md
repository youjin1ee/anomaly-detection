# Public benchmark: default ensemble against single models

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
