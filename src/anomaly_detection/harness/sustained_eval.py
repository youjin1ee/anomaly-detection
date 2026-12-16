"""Causal minute-by-minute fault injections through the live ensemble.

The JVM is required. Refuse to label a degraded ensemble as a full run.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass

import numpy as np

from ..models import create_model
from ..pipeline import SeriesPipeline
from .metrics import AlertRule, alerts

DAY = 1440
HISTORY = 7 * DAY
CONTROL = 2 * DAY
EVALUATION = 2 * DAY
PROFILES = ("steady", "daily", "correlated", "drift")
FAULTS = ("weak", "ramp", "strong", "short")


@dataclass(frozen=True)
class Event:
    kind: str
    start: int
    stop: int


def scenario(seed: int, profile: str) -> tuple[np.ndarray, list[Event]]:
    """Return queue depths with two negative-control days before the event days.

    Event indices are minutes from the end of history. One-minute isolated
    telemetry spikes are explicitly labeled nuisance, two-minute outages are real.
    """
    rng = np.random.default_rng([seed, PROFILES.index(profile)])
    t = np.arange(HISTORY + CONTROL + EVALUATION)
    noise = rng.normal(0, 4, len(t))
    base = np.full(len(t), 100.0)
    if profile == "daily":
        base += 30 * np.sin(2 * np.pi * t / DAY)
    elif profile == "correlated":
        for i in range(1, len(t)):
            noise[i] = 0.6 * noise[i - 1] + 0.8 * noise[i]
    elif profile == "drift":
        base += 2 * t / DAY
    values = base + noise
    values[HISTORY + 75 : HISTORY + CONTROL : 240] += 160
    events = []
    # Stagger the phases between runs so no fault is tied to a daily peak.
    shift = int(rng.integers(0, len(FAULTS)))
    for i, start in enumerate(range(CONTROL + 60, CONTROL + EVALUATION, 180)):
        kind = FAULTS[(i + shift) % len(FAULTS)]
        duration = 2 if kind == "short" else 30
        event = Event(kind, start, start + duration)
        window = values[HISTORY + event.start : HISTORY + event.stop]
        if kind == "weak":
            window += 8
        elif kind == "ramp":
            window += np.linspace(0, 12, duration)
        else:
            window += 160
        events.append(event)
    return np.round(values), events


def replay(values: np.ndarray, seed: int, sustained: bool) -> tuple[np.ndarray, bool]:
    params: dict = {"metric_kind": "resource"}
    if sustained:
        params["sustained_shift"] = True
    model = create_model("ensemble", params, interval=60, seed=seed)
    pipe = SeriesPipeline(model, direction="above")
    tiers = []
    try:
        for i, value in enumerate(values):
            result = pipe.update(i * 60.0, float(value))
            if i >= HISTORY:
                if result is None or result.tier is None:
                    raise RuntimeError(f"no tier at sample {i}")
                tiers.append(result.tier)
        components = pipe.components()
        if not components.get("awsrcf-nab"):
            raise RuntimeError("AWS RCF inactive, run the benchmark in the JVM image")
        return np.array(tiers), bool(components["seasonal"])
    finally:
        pipe.close()


def measure(tiers: np.ndarray, events: list[Event], stage: int, confirm: int) -> dict:
    # Confirm at the detector first, then merge nearby confirmed firings.
    # Earlier isolated spikes must not bridge the gap between two alerts.
    window = np.lib.stride_tricks.sliding_window_view(tiers, confirm)
    confirmed = np.pad(window.min(axis=1), (confirm - 1, 0))
    rule = AlertRule(threshold=stage, for_points=1, merge_gap=10, grace=0)
    fires = alerts(confirmed, rule)
    control = sum(t < CONTROL for t in fires)
    unmatched = sum(t >= CONTROL and not any(e.start <= t < e.stop for e in events) for t in fires)
    delays = {kind: [] for kind in FAULTS}
    for event in events:
        hit = next((t - event.start for t in fires if event.start <= t < event.stop), None)
        delays[event.kind].append(hit)
    return {"control": control, "outside": unmatched, "delays": delays}


def summarize(rows: list[dict]) -> dict:
    control = sum(r["control"] for r in rows)
    out = {
        "control_days": len(rows) * CONTROL / DAY,
        "control_alerts": control,
        "control_per_day": control / (len(rows) * CONTROL / DAY),
        "outside_events": sum(r["outside"] for r in rows),
    }
    for kind in FAULTS:
        delays = [v for r in rows for v in r["delays"][kind]]
        hits = [v for v in delays if v is not None]
        out[kind] = {
            "events": len(delays),
            "hits": len(hits),
            "median_minutes": float(np.median(hits)) if hits else None,
            "p90_minutes": float(np.quantile(hits, 0.9)) if hits else None,
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, nargs="+", default=list(range(1200, 1206)))
    parser.add_argument("--sustained", action="store_true")
    args = parser.parse_args()
    rows = {}
    for seed in args.seeds:
        for profile in PROFILES:
            values, events = scenario(seed, profile)
            tiers, periodic = replay(values, seed, args.sustained)
            print(seed, profile, "seasonal", periodic, file=sys.stderr, flush=True)
            for stage in (1, 2):
                for confirm in (1, 2, 3):
                    key = f"stage{stage}-confirm{confirm}"
                    row = measure(tiers, events, stage, confirm)
                    row.update(seed=seed, profile=profile, seasonal=periodic)
                    rows.setdefault(key, []).append(row)
    summary = {key: summarize(block) for key, block in rows.items()}
    print(json.dumps({"sustained": args.sustained, "summary": summary, "rows": rows}))


if __name__ == "__main__":
    main()
