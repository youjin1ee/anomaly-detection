"""`anomaly-detection-ensemble`: evaluate the ensemble judgement layer on cached model scores.

    anomaly-detection-ensemble run --out out.json \
        --nab-dir NAB --nab-score fixed=a.npz --nab-score awsrcf-nab=b.npz \
        --smd-root SMD --psm-root PSM --bench-out m4-bench-smd-psm-out/run \
        --boom-root BOOM --boom-cache boom/cache \
        --qa-dumps DUMPS --qa-cache DUMPS/reports/cache --lab-dir azure=azure/run-code
    anomaly-detection-ensemble qa-score --qa-dumps DUMPS --qa-cache CACHE --workers 8
    anomaly-detection-ensemble report out.json

Model scores come from the caches of the earlier runs; only the models that a cache lacks are
computed (`qa-score`). One run evaluates every spec of `SPECS` on every dataset given, with one
fixed configuration, nothing is tuned per dataset.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import replace
from pathlib import Path

from ..ensemble.core import STAGES, EnsembleConfig, EnsembleSpec
from .ensemble_data import (
    HOLD_BASES,
    Unit,
    boom_units,
    hold_view,
    lab_units,
    nab_units,
    qa_units,
    score_missing,
    smd_psm_units,
)
from .ensemble_eval import Aggregator, evaluate_units

BASE = ("awsrcf-nab", "subpca", "fixed")
SINGLES = ("fixed", "seasonal", "subpca", "awsrcf-nab", "awsrcf")
ENSEMBLES: tuple[EnsembleSpec, ...] = (
    EnsembleSpec("or2", ("awsrcf-nab", "subpca")),
    EnsembleSpec("or3", BASE),
    EnsembleSpec("mean3", BASE, "mean"),
    EnsembleSpec("vote2of3", BASE, "vote", 2),
    EnsembleSpec("route", route=True),
    EnsembleSpec("or3+rules", BASE, rules=True),
    EnsembleSpec("mean3+rules", BASE, "mean", rules=True),
    EnsembleSpec("vote2of3+rules", BASE, "vote", 2, rules=True),
    EnsembleSpec("route+rules", route=True, rules=True),
    # comparison only: seasonal is not in the default composition
    EnsembleSpec("or3+seasonal", (*BASE, "seasonal")),
)
GATES = (0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)  # daily strength thresholds of the m6 suite
GATE_MODES = ("mean4", "w3", "only")


def gate_name(mode: str, gate: float) -> str:
    return f"pr-{mode}@{gate:g}"


def routing_specs() -> list[EnsembleSpec]:
    """Periodic routing candidates against the recommended mean3+rules and seasonal alone."""
    base = [
        EnsembleSpec("seasonal", ("seasonal",)),
        EnsembleSpec("mean3", BASE, "mean"),
        EnsembleSpec("mean3+rules", BASE, "mean", rules=True),
    ]
    gated = [
        EnsembleSpec(gate_name(m, g), BASE, "mean", rules=True, gate=g, gate_mode=m)
        for m in GATE_MODES
        for g in GATES
    ]
    return [*base, *gated]


# ---- m7: candidates of the final selection (docs/results/m7-final-select.md) ----------------

RCF_SETS = {"nab": ("awsrcf-nab",), "cast": ("awsrcf",), "both": ("awsrcf-nab", "awsrcf")}
SEASONALS = ("none", "all", "g0.4", "g0.5", "g0.6")  # never, always, or by daily strength
COMBINES = {"mean": ("mean", 2), "vote2": ("vote", 2)}
HOLD_SUFFIX = "|hold"


def final_specs() -> list[EnsembleSpec]:
    """Every candidate runs on the same rule layer. Name: `<rcf set>/<seasonal>/<combination>`.
    A daily strength gate exists for the mean only (`combine.with_seasonal`)."""
    out = []
    for r, rcf in RCF_SETS.items():
        for z in SEASONALS:
            for c, (how, vote) in COMBINES.items():
                if z.startswith("g") and how != "mean":
                    continue
                members = (*rcf, "subpca", "fixed", *(("seasonal",) if z == "all" else ()))
                gate = float(z[1:]) if z.startswith("g") else None
                out.append(EnsembleSpec(f"{r}/{z}/{c}", members, how, vote, rules=True, gate=gate))
    return out


FINAL_REFS = (
    EnsembleSpec("ref:seasonal", ("seasonal",)),
    EnsembleSpec("ref:fixed", ("fixed",)),
    EnsembleSpec("ref:awsrcf", ("awsrcf",)),
    EnsembleSpec("ref:mean3+rules", BASE, "mean", rules=True),
)


def _needs(sp: EnsembleSpec) -> set[str]:
    return set(sp.members) | ({"seasonal"} if sp.gate is not None else set())


def _have(u: Unit) -> set[str]:
    return set.intersection(*(set(s.raws) for s in u.series))


def evaluate_m7(
    units,
    cfg: EnsembleConfig,
    agg: Aggregator,
    alt: str | None = None,
    alt_hold: bool = False,
    hold_base: bool = True,
    log=print,
) -> None:
    """Candidates and references on the plain scores, the candidates again on the guarded
    scores (names get `HOLD_SUFFIX`). A spec runs on a unit only when the unit has all its
    models. Datasets that only part of the units can serve are also evaluated on that part under
    the name `alt`: units with every candidate (`alt_hold`: also with guarded scores), so that
    every candidate has the same units there. `hold_base` False: no guarded runs in the base."""
    cands = final_specs()
    for k, u in enumerate(units, 1):
        off = [sp for sp in (*cands, *FINAL_REFS) if _needs(sp) <= _have(u)]
        hv = hold_view(u)
        on = [sp for sp in cands if hv is not None and _needs(sp) <= _have(hv)]
        runs = [(u, off, "")] + ([(hv, on, HOLD_SUFFIX)] if on and hold_base else [])
        if alt and sum(sp in cands for sp in off) == len(cands) and (not alt_hold or on):
            runs.append((replace(u, dataset=alt), [*cands, *FINAL_REFS], ""))
            if alt_hold:
                runs.append((replace(hv, dataset=alt), on, HOLD_SUFFIX))
        for view, specs, suffix in runs:
            evaluate_units([view], [(cfg, specs, suffix)], agg, log=lambda *a, **k: None)
        if k % 100 == 0:
            log(f"{u.dataset} {k} units", flush=True)


ABLATION = ("or3", "or3+rules")  # also run without tail extrapolation (suffix @max)


def specs_for(models: list[str]) -> list[EnsembleSpec]:
    singles = [EnsembleSpec(m, (m,)) for m in SINGLES if m in models]
    raw = [EnsembleSpec(f"raw:{m}", (m,), raw=True) for m in SINGLES if m in models]
    return [*raw, *singles, *ENSEMBLES]


def parse_pairs(items: list[str]) -> dict[str, Path]:
    out = {}
    for it in items:
        k, _, v = it.partition("=")
        out[k] = Path(v)
    return out


def cmd_run(a: argparse.Namespace) -> int:
    cfg = EnsembleConfig(
        cal_days=a.cal_days,
        budgets=(a.budget_ai, a.budget_human),
        min_cal=a.min_cal,
    )
    m7 = a.suite == "m7"
    agg = Aggregator(keep_units=m7)
    models_all = ["fixed", "seasonal", "subpca", "awsrcf-nab", "awsrcf"]
    held = [*models_all, *(m + "+hold" for m in HOLD_BASES)] if m7 else models_all

    def plans(models: list[str]):
        if a.suite == "m6":
            return [(cfg, routing_specs(), "")]
        sp = specs_for(models)
        ab = [s for s in sp if s.name in ABLATION]
        return [(cfg, sp, ""), (replace(cfg, extrapolate=False), ab, "@max")]

    def run(units, models: list[str], **kw) -> None:
        if m7:
            evaluate_m7(units, cfg, agg, **kw)
        else:
            evaluate_units(units, plans(models), agg)

    if a.nab_dir:
        files = parse_pairs(a.nab_score)
        run(nab_units(a.nab_dir, files, a.cal_days), list(files))
    for ds, root in (("smd", a.smd_root), ("psm", a.psm_root)):
        if root:
            models = [m for m in models_all if m != "awsrcf" or ds == "psm" or m7]
            if m7 and ds == "psm":
                models = held
            kw = {"alt": "smd8"} if m7 and ds == "smd" else {}  # caster scores of 8 servers
            run(smd_psm_units(ds, root, a.bench_out, models, a.cal_days), models, **kw)
    if a.boom_root:
        kw = {"alt": "boomB", "alt_hold": True, "hold_base": False} if m7 else {}
        run(boom_units(a.boom_root, a.boom_cache, held, a.boom_max_days, a.cal_days), held, **kw)
    if a.qa_dumps:
        run(qa_units(a.qa_dumps, a.qa_cache, held, a.cal_days), held)
    for item in a.lab_dir:  # the same name more than once pools the runs into one dataset
        name, _, d = item.partition("=")
        d = Path(d)
        run(lab_units(name, d, held, a.cal_lab_days), held)
    out = {
        "config": {k: str(v) for k, v in vars(cfg).items()},
        "results": agg.results(),
        "periods": agg.period_summary(),
    }
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(out, indent=1))
    print("done", flush=True)
    return 0


def _f(x: float, nd: int = 3) -> str:
    return "n/a" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:.{nd}f}"


def _avg(results: dict, datasets: list[str], spec: str, stage: str, key: str) -> float:
    """Mean over the datasets that have the spec, NaN when a value is missing."""
    v = [results[d][spec][stage][key] for d in datasets if spec in results[d]]
    return sum(v) / len(v) if v and not any(math.isnan(x) for x in v) else math.nan


def summary(results: dict) -> str:
    """Macro average over the datasets: F1 and detection on labelled ones, pooled false alarms
    per unit day and the share of units within the budget on unlabelled ones."""
    top = [d for d in results if "/" not in d]  # size parts are not datasets of their own
    lab = [d for d in top if "recall" in next(iter(next(iter(results[d].values())).values()))]
    unl = [d for d in top if d not in lab]
    names = list(results[next(iter(results))])
    out = [f"\n### macro average (labelled: {', '.join(lab)}; unlabelled: {', '.join(unl)})\n"]
    for stage in STAGES:
        out += [
            f"\n{stage} stage\n",
            "| spec | F1 | detection | precision | FA/unit-day (labelled) "
            "| FA/unit-day (unlabelled) | within budget |\n|---|---|---|---|---|---|---|",
        ]
        for n in names:
            v = [
                _avg(results, lab, n, stage, "f1"),
                _avg(results, lab, n, stage, "recall"),
                _avg(results, lab, n, stage, "precision"),
                _avg(results, lab, n, stage, "fa_per_day"),
                _avg(results, unl, n, stage, "alerts_per_day"),
            ]
            budget = _avg(results, unl, n, stage, "within_budget")
            out.append(f"| {n} | " + " | ".join(_f(x) for x in v) + f" | {_f(budget, 2)} |")
    return "\n".join(out)


def render(doc: dict) -> str:
    lines = []
    for ds, specs in doc["results"].items():
        any_stage = next(iter(next(iter(specs.values())).values()))
        labelled = "recall" in any_stage
        lines.append(f"\n### {ds}\n")
        for stage in STAGES:
            lines.append(f"\n{stage} stage\n")
            if labelled:
                lines.append(
                    "| spec | events | detection | miss | precision | FA/unit-day | F1 | delay min "
                    "| silent |\n|---|---|---|---|---|---|---|---|---|"
                )
                for name, st in specs.items():
                    m = st[stage]
                    lines.append(
                        f"| {name} | {m['events']} | {_f(m['recall'])} | {_f(m['miss'])} "
                        f"| {_f(m['precision'])} | {_f(m['fa_per_day'])} | {_f(m['f1'])} "
                        f"| {_f(m['delay_median_min'], 1)} | {_f(m['silent_share'], 2)} |"
                    )
            else:
                lines.append(
                    "| spec | units | alerts | pooled/unit-day | mean/unit-day | p90 "
                    "| within budget | silent |\n|---|---|---|---|---|---|---|---|"
                )
                for name, st in specs.items():
                    m = st[stage]
                    lines.append(
                        f"| {name} | {m['units']} | {m['alerts']} | {_f(m['alerts_per_day'])} "
                        f"| {_f(m['fa_per_unit_day_mean'])} | {_f(m['fa_per_unit_day_p90'])} "
                        f"| {_f(m['within_budget'], 2)} | {_f(m['silent_share'], 2)} |"
                    )
    return "\n".join(lines) + "\n" + summary(doc["results"])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="anomaly-detection-ensemble", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--cal-days", type=float, default=3.0)
    r.add_argument("--cal-lab-days", type=float, default=2.0)
    r.add_argument("--budget-ai", type=float, default=1.0)
    r.add_argument("--budget-human", type=float, default=0.1)
    r.add_argument("--suite", choices=("m5", "m6", "m7"), default="m5")
    r.add_argument("--min-cal", type=int, default=100)
    r.add_argument("--nab-dir", type=Path)
    r.add_argument("--nab-score", action="append", default=[], metavar="MODEL=FILE")
    r.add_argument("--smd-root", type=Path)
    r.add_argument("--psm-root", type=Path)
    r.add_argument("--bench-out", type=Path)
    r.add_argument("--boom-root", type=Path)
    r.add_argument("--boom-cache", type=Path)
    r.add_argument("--boom-max-days", type=float, default=14.0)
    r.add_argument("--qa-dumps", type=Path)
    r.add_argument("--qa-cache", type=Path)
    r.add_argument("--lab-dir", action="append", default=[], metavar="NAME=DIR")
    q = sub.add_parser("qa-score")
    q.add_argument("--qa-dumps", type=Path, required=True)
    q.add_argument("--qa-cache", type=Path, required=True)
    q.add_argument("--models", default="fixed,seasonal,subpca,awsrcf-nab,awsrcf")
    q.add_argument("--workers", type=int, default=4)
    s = sub.add_parser("report")
    s.add_argument("json", type=Path, nargs="+", help="result files, merged")
    a = p.parse_args(argv)
    if a.cmd == "run":
        return cmd_run(a)
    if a.cmd == "qa-score":
        score_missing(a.qa_dumps, a.qa_cache, a.models.split(","), a.workers)
        return 0
    merged: dict = {"results": {}}
    for f in a.json:
        merged["results"].update(json.loads(f.read_text())["results"])
    print(render(merged))
    return 0


if __name__ == "__main__":
    sys.exit(main())
