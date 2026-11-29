# Low density subtle fault lab

The subtle fault lab (`../inject-subtle`) with 3 injections per day instead of 12. At 12 a day
the faults filled over half of every day, so a model that keeps learning could take the fault
as normal after the first day. At 3 a day (about 12 percent of the day) the faults are rare, as
they would be in operation. Data: Azure LLM inference trace 2024, CC-BY, Stojkovic et al.,
DynamoLLM, HPCA 2025 (read from disk, never copied into this repository).

## What changes against `../inject-subtle`

- `--per-day 3 --min-gap 360` (`lab.injector.build_sparse_schedule`): per cycle of 4 days every
  scenario x size x time of day band cell is used once. A day gets 3 cells dealt alternately
  from the peak and trough lists. Events of one band share it in equal slots and keep at least
  360 s of recovery after each event, so the 180 s before an event is clean.
- Sizes: the draw range of the request and output length ratio is narrower than the target
  (0.56 to 0.64 inside 0.5 to 0.7), and the throughput duty range is fitted from a calibration
  with 3 duties per band (`calibrate_faults --fit`, linear interpolation of the monotone fit).
- Effect against the same time of day on other days (`slice_run`: `effect_ref`,
  `in_target_ref`): the first ratio mixes the fault with the daily cycle.
- Collection of 3 warm-up days plus 12 injection days (36 events, 3 runs of 4 days, 12 events per
  run: every cell once). The runs share the warm-up.
- After the collection `run.sh` scores the runs (`subtle_report`) and runs the ensemble.

## Steps

```sh
# 1. trace: weekdays only, 15 slots (3 warm-up and 12 injection days)
python -m anomaly_detection.lab.azure --csv AzureLLMInferenceTrace_code_1week.csv --out code-wk15.npz \
  --day-seconds 3600 --mean-rate 2 --ctx-scale 0.2 --ctx-cap 1700 --gen-cap 256 \
  --days 3,4,5,6,3,4,5,6,3,4,5,6,3,4,5

# 2. duty calibration, then the duty ranges for a decode speed ratio of 0.72 to 0.83
DUTIES_PEAK=0.1,0.18,0.26 DUTIES_TROUGH=0.28,0.36,0.45 ENGINE_BIN=<vllm bin> TRACE=$PWD/code-wk15.npz \
  OUT=<calib dir> ../inject-subtle/calibrate-throughput.sh
python -m anomaly_detection.lab.calibrate_faults --fit <calib dir>/calib-peak.json <calib dir>/calib-trough.json

# 3. sizes.json = the printed duty ranges plus the narrowed ratio ranges (see sizes.example.json)
# 4. collect, score, ensemble
ENGINE_BIN=<vllm bin> TRACE=$PWD/code-wk15.npz SIZES=sizes.json OUT=<dir>/collect \
  SCORE_PYTHON=<python> ./run.sh
```

`python -m anomaly_detection.lab.density_compare --dense <old events.csv> --sparse <new events.csv>`
puts the recall of both labs side by side.
