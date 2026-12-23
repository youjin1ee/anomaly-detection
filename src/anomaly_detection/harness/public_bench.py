"""Public benchmark of docs/benchmark.md: the shipped ensemble against single models on NAB,
SMD and PSM, every sample replayed through `update(timestamp, value)`.

A single model is the ensemble with that one member, so it gets the same warm-up, calibration,
alert budgets and alert stages. `<name>+no-rules` is the same without the rule layer.

    python -m anomaly_detection.harness.public_bench run --out RUN --nab-dir D --smd-root D \
        --psm-root D --workers 12
    python -m anomaly_detection.harness.public_bench cost --out RUN --smd-root D
    python -m anomaly_detection.harness.public_bench summarize --out RUN --result results.json
"""

from __future__ import annotations

import argparse
import json
import math
import multiprocessing as mp
import os
import platform
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ..ensemble.alerts import fast_alert_spans
from ..models import create_model
from ..pipeline import SeriesPipeline
from .bench_data import STEP_SECONDS, label_events, load_psm, load_smd
from .bench_runner import stratified_subset
from .ensemble_eval import case_counts
from .final_select import MIN_UNITS, _f1
from .metrics import AlertRule
from .nab_data import load_corpus
from .nab_runner import accepted_records, estimate_interval

SINGLES = ("awsrcf-nab", "rcf", "subpca", "seasonal", "fixed")
NO_RULES = "+no-rules"
METHODS = tuple(n + s for n in ("ensemble", *SINGLES) for s in ("", NO_RULES))
STAGES = ("warning", "critical")  # tier 1 or more, tier 2
RULE = AlertRule()  # 3 consecutive samples, merge gap 10, grace 5
SMD_SUBSET = 6  # machines that also run rrcf, chosen by `stratified_subset` on the label rate
NAB_SEEDS = (0, 1, 2)
BOOT = 2000
EXAMPLE_PREFIX = "realKnownCause/"


def params(method: str) -> dict:
    name, sep, _ = method.partition(NO_RULES)
    p: dict = {} if name == "ensemble" else {"members": [name], "seasonal_gate": None}
    if sep:
        p["rules"] = False
    return p


@dataclass
class Series:
    dataset: str
    unit: str
    dim: int
    interval: float
    ts: np.ndarray
    values: np.ndarray
    events: list[tuple[int, int]]  # sample indices, of the unit
    methods: tuple[str, ...]


class _Shared:
    """One member model used by several ensembles fed in lockstep, so it is computed once."""

    def __init__(self, model):
        self.model, self.t, self.out = model, None, None

    def update(self, timestamp, value):
        if timestamp != self.t:
            self.out, self.t = self.model.update(timestamp, value), timestamp
        return self.out


def replay(
    methods: tuple[str, ...], ts: np.ndarray, values: np.ndarray, interval: float, seed: int
) -> dict[str, dict[str, np.ndarray]]:
    """Per method: tier (-1 while training) and score of every sample, one `update` at a time."""
    shared: dict[str, _Shared] = {}
    models, pipes = {}, {}
    for m in methods:
        model = models[m] = create_model("ensemble", params(m), interval, seed)
        for name, member in model.members.items():
            if name in shared:
                getattr(member, "close", lambda: None)()
            else:
                shared[name] = _Shared(member)
            model.members[name] = shared[name]
        pipes[m] = SeriesPipeline(model, direction="both")
    out = {
        m: {"tier": np.full(len(values), -1, np.int8), "score": np.zeros(len(values), np.float16)}
        for m in methods
    }
    for i, (t, v) in enumerate(zip(ts, values, strict=True)):
        if not np.isfinite(v):
            continue
        for m, pipe in pipes.items():
            res = pipe.update(float(t), float(v))
            if res is not None:
                out[m]["tier"][i], out[m]["score"][i] = res.tier, res.score
    for m, model in models.items():
        _require_members(m, model)
    for m, model in models.items():
        # no threshold (too few calibration scores of its members) means it can never alert
        out[m]["calibrated"] = math.isfinite(model._thr[0])
    for s in shared.values():
        getattr(s.model, "close", lambda: None)()
    return out


def _require_members(method: str, model) -> None:
    # a member that is off would silently turn a method into another one
    if model._down:
        raise RuntimeError(f"{method}: members unavailable: {model._down}")


def training_samples(interval: float) -> int:
    """Warm-up plus calibration of the default configuration (2 + 3 days)."""
    return 5 * max(1, round(86400.0 / interval))


def nab_series(root: Path) -> list[Series]:
    out = []
    for s in load_corpus(root):
        idx = accepted_records(s)
        out.append(
            Series(
                "nab",
                s.path,
                0,
                estimate_interval(s.timestamps),
                s.timestamps[idx],
                s.values[idx],
                [
                    (int(np.searchsorted(idx, a)), int(np.searchsorted(idx, b, "right")) - 1)
                    for a, b in s.windows
                ],
                METHODS,
            )
        )
    return out


def machine_series(dataset: str, machines, methods_of) -> list[Series]:
    """One series per dimension. The model gets the last 5 days of train, then the test rows.
    Dimensions that never change cannot alert in any method and are skipped."""
    out = []
    n0 = training_samples(STEP_SECONDS)
    for m in machines:
        constant = set(m.constant_dims())
        ts = np.concatenate([m.train_ts[-n0:], m.test_ts])
        events = [(a + n0, b + n0) for a, b in label_events(m.labels)]
        for d in range(m.dims):
            if d not in constant:
                values = np.concatenate([m.train[-n0:, d], m.test[:, d]])
                out.append(
                    Series(dataset, m.name, d, STEP_SECONDS, ts, values, events, methods_of(m.name))
                )
    return out


def smd_subset(machines) -> list[str]:
    return stratified_subset(
        [m.name for m in machines], [float(m.labels.mean()) for m in machines], SMD_SUBSET
    )


def all_series(nab_dir: Path, smd_root: Path, psm_root: Path) -> list[Series]:
    smd = load_smd(smd_root)
    chosen = smd_subset(smd)
    no_rrcf = tuple(m for m in METHODS if not m.startswith("rcf"))
    return [
        *nab_series(nab_dir),
        *machine_series("smd", smd, lambda n: METHODS if n in chosen else no_rrcf),
        *machine_series("psm", load_psm(psm_root), lambda n: METHODS),
    ]


def run_path(out: Path, s: Series, seed: int) -> Path:
    unit = s.unit.replace("/", "__")
    return out / "series" / s.dataset / f"seed{seed}" / f"{unit}.{s.dim:02d}.npz"


def example_unit(series: list[Series]) -> str:
    """The example of the graph, fixed before the results: the first NAB realKnownCause file by
    name that the default ensemble can calibrate and that has a labelled window after training."""
    for s in sorted((s for s in series if s.dataset == "nab"), key=lambda s: s.unit):
        cal = 3 * round(86400 / s.interval)
        start = training_samples(s.interval)
        if (
            s.unit.startswith(EXAMPLE_PREFIX)
            and cal >= 100
            and any(e >= start for _, e in s.events)
        ):
            return s.unit
    raise ValueError("no example series")


def _job(job: tuple[Series, int, Path, bool]) -> float:
    s, seed, path, is_example = job
    t0 = time.perf_counter()
    res = replay(s.methods, s.ts, s.values, s.interval, seed)
    start = training_samples(s.interval)
    days = (s.ts[-1] - s.ts[start] + s.interval) / 86400 if start < len(s.ts) else 0.0
    arrays = {m: r["tier"][start:] for m, r in res.items()}
    if is_example:
        for m in ("ensemble", "awsrcf-nab"):
            arrays[f"score:{m}"] = res[m]["score"]
        arrays["values"], arrays["ts"] = s.values, s.ts
    meta = {
        "unit": s.unit,
        "interval": s.interval,
        "start": start,
        "days": days,
        "uncalibrated": [m for m, r in res.items() if not r["calibrated"]],
        "events": [(max(a, start) - start, b - start) for a, b in s.events if b >= start],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.npz")
    np.savez_compressed(tmp, meta=json.dumps(meta), **arrays)
    tmp.rename(path)  # a killed run leaves no half file behind
    return time.perf_counter() - t0


def cmd_run(a: argparse.Namespace) -> None:
    series = all_series(a.nab_dir, a.smd_root, a.psm_root)
    example = example_unit(series)
    jobs = []
    for s in series:
        for seed in NAB_SEEDS if s.dataset == "nab" else (0,):
            path = run_path(a.out, s, seed)
            if not path.exists():
                jobs.append((s, seed, path, s.unit == example and seed == 0))
    # longest first, so no worker is left with a long series at the end
    jobs.sort(key=lambda j: -len(j[0].values) * (1 + 20 * ("rcf" in j[0].methods)))
    print(f"{len(jobs)} series to replay, example series {example}", flush=True)
    t0 = time.perf_counter()
    with mp.get_context("spawn").Pool(a.workers, maxtasksperchild=16) as pool:
        for i, _ in enumerate(pool.imap_unordered(_job, jobs, chunksize=1), 1):
            if i % 50 == 0 or i == len(jobs):
                print(f"{i}/{len(jobs)} after {time.perf_counter() - t0:.0f} s", flush=True)
    (a.out / "run.json").write_text(
        json.dumps({"wall_seconds": time.perf_counter() - t0, "workers": a.workers})
    )


# ---- summary ----------------------------------------------------------------------------


def unit_counts(tiers: list[np.ndarray], events, stage: int) -> tuple[int, int, int, int, list]:
    """(events, detected, alerts, false alarms, delays in samples) of one unit. The unit is
    hot when any of its series is at the stage (`max by (unit) (anomaly_tier)`)."""
    hot = np.max(np.stack(tiers), axis=0) >= stage
    fires = [f for _, f, _ in fast_alert_spans(hot.astype(float), RULE)]
    detected, _, false, delays = case_counts(fires, events, 1.0, RULE)
    return len(events), detected, len(fires), false, delays


def load_units(out: Path, dataset: str, seed: int) -> dict[str, dict]:
    """unit -> meta plus `tiers`: method -> list of tier arrays, one per series."""
    units: dict[str, dict] = {}
    for f in sorted((out / "series" / dataset / f"seed{seed}").glob("*.npz")):
        if f.name.endswith(".tmp.npz"):
            continue
        with np.load(f) as z:
            meta = json.loads(str(z["meta"]))
            u = units.setdefault(meta["unit"], {**meta, "uncalibrated": None, "tiers": {}})
            # a unit cannot alert only when none of its series has a threshold
            seen = set(meta["uncalibrated"])
            u["uncalibrated"] = seen if u["uncalibrated"] is None else u["uncalibrated"] & seen
            for m in METHODS:
                if m in z:
                    u["tiers"].setdefault(m, []).append(z[m])
    return units


def records(units: list[dict], method: str, stage: int):
    """(unit, 5) array of events, detected, alerts, false alarms, days, and pooled delays (min)."""
    rows, delays = [], []
    for u in units:
        ev, det, al, fa, d = unit_counts(u["tiers"][method], u["events"], stage)
        rows.append((ev, det, al, fa, u["days"]))
        delays += [x * u["interval"] / 60 for x in d]
    return np.array(rows, dtype=float), delays


def interval95(v: np.ndarray) -> list[float]:
    return [round(float(x), 4) for x in np.quantile(v, [0.025, 0.975])]


def summarize_dataset(by_seed: list[list[dict]], methods: list[str], boot: int = BOOT) -> dict:
    """Pooled metrics per method and stage, averaged over seeds, with a bootstrap over units
    (the same draw for every method and seed, so differences to the ensemble are paired)."""
    n = len(by_seed[0])
    idx = np.random.default_rng(0).integers(0, n, (boot, n))
    out: dict = {}
    draws: dict = {}
    for stage, name in enumerate(STAGES, 1):
        for m in methods:
            per_seed, boots, delays = [], [], []
            for units in by_seed:
                rec, d = records(units, m, stage)
                ev, det, al, fa, days = rec.sum(axis=0)
                per_seed.append(
                    {
                        "f1": float(_f1(ev, det, al, fa)),
                        "precision": (al - fa) / al if al else None,
                        "recall": det / ev,
                        "false_per_unit_day": fa / days,
                        "events": int(ev),
                        "detected": int(det),
                        "alerts": int(al),
                        "false_alarms": int(fa),
                        "unit_days": round(float(days), 2),
                    }
                )
                delays += d
                if n >= MIN_UNITS:
                    s = rec[idx].sum(axis=1)
                    boots.append(_f1(s[:, 0], s[:, 1], s[:, 2], s[:, 3]))
            row = {}
            for k in per_seed[0]:
                vals = [p[k] for p in per_seed if p[k] is not None]
                row[k] = round(float(np.mean(vals)), 4) if vals else None
            row["f1_seeds"] = [round(p["f1"], 4) for p in per_seed]
            row["delay_median_min"] = round(float(np.median(delays)), 1) if delays else None
            if boots:
                draws[name, m] = np.mean(boots, axis=0)
                row["f1_ci"] = interval95(draws[name, m])
            row["units_without_threshold"] = sum(m in u.get("uncalibrated", ()) for u in by_seed[0])
            out.setdefault(m, {})[name] = row
        for m in methods:
            if (name, m) in draws and m != "ensemble":
                diff = out["ensemble"][name]["f1"] - out[m][name]["f1"]
                out[m][name]["ensemble_minus_f1"] = round(diff, 4)
                out[m][name]["ensemble_minus_ci"] = interval95(
                    draws[name, "ensemble"] - draws[name, m]
                )
    return out


def cmd_summarize(a: argparse.Namespace) -> None:
    chosen = smd_subset(load_smd(a.smd_root))
    result: dict = {"rule": vars(RULE), "bootstrap_draws": BOOT, "smd_subset": chosen}
    result["datasets"] = {}
    for name, dataset, seeds in (
        ("nab", "nab", NAB_SEEDS),
        ("smd", "smd", (0,)),
        ("psm", "psm", (0,)),
        ("smd-all", "smd", (0,)),
    ):
        by_seed = []
        for seed in seeds:
            units = load_units(a.out, dataset, seed)
            if name == "smd":
                units = {k: v for k, v in units.items() if k in chosen}
            by_seed.append([u for u in units.values() if u["days"] > 0])
        methods = [m for m in METHODS if all(m in u["tiers"] for u in by_seed[0])]
        everything = load_units(a.out, dataset, seeds[0])
        result["datasets"][name] = {
            "units": len(by_seed[0]),
            "units_too_short": sum(u["days"] == 0 for u in everything.values()),
            "series": sum(len(u["tiers"]["ensemble"]) for u in by_seed[0]),
            "seeds": list(seeds),
            "methods": summarize_dataset(by_seed, methods),
        }
    cost = a.out / "cost.json"
    if cost.exists():
        result["cost"] = json.loads(cost.read_text())
    a.result.parent.mkdir(parents=True, exist_ok=True)
    a.result.write_text(json.dumps(result, indent=1) + "\n")


# ---- cost -------------------------------------------------------------------------------


def _rss_mb(pid: int) -> float:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS"):
            return int(line.split()[1]) / 1024
    return 0.0


def _rss_with_children() -> float:
    pid = os.getpid()
    kids = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    return sum(_rss_mb(int(p)) for p in (pid, *kids))


def _cost(job: tuple[str, np.ndarray, int]) -> dict:
    method, values, copies = job
    n0 = training_samples(STEP_SECONDS)
    # one throwaway series first, so the imports and the JVM start are not charged to a series
    warm = create_model("ensemble", params(method), STEP_SECONDS, 0)
    for i in range(50):
        warm.update(i * STEP_SECONDS, float(values[i]))
    before = _rss_with_children()
    models = [create_model("ensemble", params(method), STEP_SECONDS, s) for s in range(copies)]
    for m in models:
        for i in range(n0):
            m.update(i * STEP_SECONDS, float(values[i]))
    for m in (warm, *models):
        _require_members(method, m)
    memory = (_rss_with_children() - before) / copies
    t0 = time.perf_counter()
    for i in range(n0, len(values)):
        models[0].update(i * STEP_SECONDS, float(values[i]))
    ms = (time.perf_counter() - t0) / (len(values) - n0) * 1000
    _require_members(method, models[0])  # it can also fail while being measured
    return {"ms_per_sample": round(ms, 3), "mb_per_series": round(memory, 2)}


def cmd_cost(a: argparse.Namespace) -> None:
    """One process per method, one series at a time, on the first SMD dimension that varies."""
    m = load_smd(a.smd_root, ["machine-1-1"])[0]
    d = next(i for i in range(m.dims) if i not in m.constant_dims())
    n0 = training_samples(STEP_SECONDS)
    values = np.concatenate([m.train[-n0:, d], m.test[:5000, d]])
    out = {"machine": platform.machine(), "series": f"SMD {m.name} dimension {d}", "methods": {}}
    with mp.get_context("spawn").Pool(1, maxtasksperchild=1) as pool:
        for method in ("ensemble", *SINGLES):
            out["methods"][method] = pool.apply(_cost, ((method, values, 10),))
            print(method, out["methods"][method], flush=True)
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "cost.json").write_text(json.dumps(out, indent=1))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="public-bench", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("run", "cost", "summarize"):
        s = sub.add_parser(name)
        s.add_argument("--out", type=Path, required=True)
        s.add_argument("--smd-root", type=Path, required=True)
        if name == "run":
            s.add_argument("--nab-dir", type=Path, required=True)
            s.add_argument("--psm-root", type=Path, required=True)
            s.add_argument("--workers", type=int, default=4)
        if name == "summarize":
            s.add_argument("--result", type=Path, required=True)
    a = p.parse_args(argv)
    {"run": cmd_run, "cost": cmd_cost, "summarize": cmd_summarize}[a.cmd](a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
