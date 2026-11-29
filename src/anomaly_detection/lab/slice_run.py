"""Cut one long collection into separate runs and measure what every injection did.

A collection has `warmup_days` quiet days followed by injection days, in blocks of
`block_days` (`injector --block-days`). Run N is the warm-up plus block N, with the block moved
back by a whole number of days so the time axis is continuous and the time of day is kept. A
model replayed on run N sees the warm-up and then that block only, never the injections of the
other blocks, so one warm-up serves several runs. The runs share the warm-up, so the limits
of a fixed threshold are the same in all of them.

The labels of each run get, per event, the effect that really happened (`effect`: median of
its own signal from 60 s after the start to the end, divided by the median of the 180 s before,
as in `lab.replay.effect_sizes`), the level before it (`level_before`) and, for subtle events,
`in_target`, plus `effect_ref` and `in_target_ref` against the same time of day on the other
days without an event there (the first ratio mixes the fault with the daily cycle). Writes
<out-root>/run<N>/{signals.csv,labels.json,labels.csv}. The raw dump
(sidecar scores) is not cut: the live sidecar saw every block in a row.

    python -m anomaly_detection.lab.slice_run --dump-dir collect --out-root .
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
from pathlib import Path

import numpy as np

from . import replay
from .injector import Event, write_labels
from .signals import BY_SCENARIO


def block_window(meta: dict, block: int) -> tuple[float, float, float]:
    """(start, end, shift) in unix seconds of a block's injection days and how far it moves."""
    day, w, b = meta["day_seconds"], meta["warmup_days"], meta["block_days"]
    start = meta["epoch"] + (w + (block - 1) * b) * day
    return start, start + b * day, (block - 1) * b * day


def cut_signals(src: Path, dst: Path, meta: dict, block: int, last: bool) -> None:
    warm_end = meta["eval_start"]
    lo, hi, shift = block_window(meta, block)
    with src.open() as f, dst.open("w", newline="") as g:
        r = csv.reader(f)
        w = csv.writer(g)
        w.writerow(next(r))
        for ts, labels, value in r:
            t = float(ts)
            if t < warm_end:
                w.writerow([ts, labels, value])
            elif lo <= t < hi or (last and t >= lo):
                w.writerow([f"{t - shift:.3f}" if shift else ts, labels, value])


def daily_reference(
    ts: np.ndarray, vals: np.ndarray, t0: float, t1: float, epoch: float, day: float,
    busy: list[tuple[float, float]], margin: float = 120.0,
) -> float | None:  # fmt: skip
    """Median over the other days of the median of the signal in the same time of day window
    (t0 to t1), leaving out days where an event (plus `margin` seconds) touches that window.
    None when fewer than two days are left."""
    k0 = int((t0 - epoch) // day)
    meds = []
    for k in range(int((ts[0] - epoch) // day), int((ts[-1] - epoch) // day) + 1):
        a, b = t0 + (k - k0) * day, t1 + (k - k0) * day
        if k == k0 or a < ts[0] or b > ts[-1]:
            continue
        if any(s - margin <= b and e + margin >= a for s, e in busy):
            continue
        w = vals[(ts >= a) & (ts <= b) & np.isfinite(vals)]
        if len(w):
            meds.append(float(np.median(w)))
    return float(np.median(meds)) if len(meds) >= 2 else None


def annotate(
    events: list[Event], signals: dict, settle: float = 60.0, before: float = 180.0,
    epoch: float | None = None, day: float | None = None,
):  # fmt: skip
    """Fill effect, level_before and in_target of every event, in place. With `epoch` and `day`
    also effect_ref and in_target_ref (see `daily_reference`)."""
    busy = [(e.actual_start, e.actual_end) for e in events]
    for e in events:
        ts, vals = signals[BY_SCENARIO[e.scenario].name]
        s, t_end = e.actual_start, e.actual_end
        inside = vals[(ts >= s + settle) & (ts <= t_end) & np.isfinite(vals)]
        ahead = vals[(ts >= s - before) & (ts < s) & np.isfinite(vals)]
        ok = len(inside) > 0 and len(ahead) > 0 and np.median(ahead) != 0
        e.effect = float(np.median(inside) / np.median(ahead)) if ok else None
        e.level_before = float(np.median(ahead)) if len(ahead) else None
        e.in_target = (
            None
            if not e.target or e.effect is None
            else bool(e.target[0] <= e.effect <= e.target[1])
        )
        if epoch is None or day is None:
            continue
        ref = daily_reference(ts, vals, s + settle, t_end, epoch, day, busy)
        e.effect_ref = float(np.median(inside) / ref) if ref and len(inside) else None
        e.in_target_ref = (
            None
            if not e.target or e.effect_ref is None
            else bool(e.target[0] <= e.effect_ref <= e.target[1])
        )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m anomaly_detection.lab.slice_run", description=__doc__
    )
    p.add_argument("--dump-dir", type=Path, required=True, help="signals.csv and labels.json")
    p.add_argument("--out-root", type=Path, required=True)
    p.add_argument("--step", type=int, default=5)
    a = p.parse_args(argv)

    doc = json.loads((a.dump_dir / "labels.json").read_text())
    meta = doc["meta"]
    nblocks = max(e["block"] for e in doc["events"])
    for block in range(1, nblocks + 1):
        out = a.out_root / f"run{block}"
        out.mkdir(parents=True, exist_ok=True)
        _, _, shift = block_window(meta, block)
        cut_signals(a.dump_dir / "signals.csv", out / "signals.csv", meta, block, block == nblocks)
        fields = set(Event.__dataclass_fields__)
        events = [
            Event(**{k: v for k, v in e.items() if k in fields})
            for e in copy.deepcopy(doc["events"])
            if e["block"] == block
        ]
        for e in events:
            for k in ("start", "end", "actual_start", "actual_end"):
                if getattr(e, k) is not None:
                    setattr(e, k, getattr(e, k) - shift)
        sig = replay.load_signals(out / "signals.csv", a.step)
        done = [e for e in events if e.status == "completed"]
        annotate(done, sig, epoch=meta["epoch"], day=meta["day_seconds"])
        run_meta = {**meta, "run": block, "shift_seconds": shift, "of_collection": str(a.dump_dir)}
        run_meta["planned_end"] = max((e.end for e in events), default=meta["eval_start"])
        write_labels(out / "labels.json", run_meta, events, [])
        print(f"run{block}: {len(done)} completed events of {len(events)}, shift {shift:g} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
