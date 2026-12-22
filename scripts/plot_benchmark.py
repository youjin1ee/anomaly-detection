#!/usr/bin/env python
"""Graphs of docs/benchmark.md from docs/benchmark/results.json.

    uv run --with matplotlib python scripts/plot_benchmark.py [--run-dir RUN]

The example series graph needs the replay output, so it is drawn only with `--run-dir` (the OUT
directory of scripts/benchmark.sh). PNGs have a white background, readable on light and dark
pages.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DATASETS = {"nab": "NAB", "smd": "SMD (6 machines)", "psm": "PSM"}
# Okabe-Ito colours and distinct markers, so colour is never the only cue
METHODS = {
    "ensemble": ("Ensemble (default)", "#d55e00", "o"),
    "awsrcf-nab": ("AWS RCF", "#0072b2", "s"),
    "rcf": ("rrcf", "#56b4e9", "D"),
    "subpca": ("Sub-PCA", "#009e73", "^"),
    "seasonal": ("Seasonal", "#cc79a7", "v"),
    "fixed": ("Static limits", "#000000", "X"),
}
STAGES = {"warning": "Warning alert", "critical": "Critical alert"}
plt.rcParams.update({"font.size": 14, "axes.titlesize": 15, "savefig.dpi": 110})


def save(fig, out: Path, name: str) -> None:
    fig.savefig(out / name, facecolor="white", bbox_inches="tight")
    plt.close(fig)


def f1_graph(data: dict, out: Path) -> None:
    fig, axes = plt.subplots(2, 3, figsize=(15, 9), sharex=True, sharey=True, layout="constrained")
    for row, (stage, stage_name) in enumerate(STAGES.items()):
        for col, (ds, ds_name) in enumerate(DATASETS.items()):
            ax, methods = axes[row, col], data[ds]["methods"]
            for y, (m, (_, colour, marker)) in enumerate(METHODS.items()):
                for suffix, dy, face in (("", -0.15, colour), ("+no-rules", 0.2, "white")):
                    r = methods[m + suffix][stage]
                    lo, hi = r.get("f1_ci", (r["f1"], r["f1"]))
                    ax.hlines(y + dy, lo, hi, color=colour, linewidth=2)
                    ax.plot(r["f1"], y + dy, marker, color=colour, markerfacecolor=face, ms=9)
            ax.set_title(f"{stage_name}: {ds_name}")
            ax.grid(axis="x", alpha=0.3)
            ax.set_xlim(0, 0.56)
    axes[0, 0].set_yticks(range(len(METHODS)), [v[0] for v in METHODS.values()])
    axes[0, 0].invert_yaxis()
    fig.supxlabel(
        "Event F1 with 95% bootstrap interval (PSM is one unit: no interval).\n"
        "Filled: with the rule layer. Hollow: without it."
    )
    save(fig, out, "benchmark-f1.png")


def tradeoff_graph(data: dict, out: Path) -> None:
    fig, axes = plt.subplots(2, 3, figsize=(15, 9), sharey=True, layout="constrained")
    for row, (stage, stage_name) in enumerate(STAGES.items()):
        for col, (ds, ds_name) in enumerate(DATASETS.items()):
            ax = axes[row, col]
            for m, (label, colour, marker) in METHODS.items():
                r = data[ds]["methods"][m][stage]
                size = 15 if m == "ensemble" else 10
                ax.plot(
                    r["false_per_unit_day"],
                    r["recall"],
                    marker,
                    color=colour,
                    ms=size,
                    label=label,
                    clip_on=False,  # points at zero false alerts stay whole
                )
            ax.set_title(f"{stage_name}: {ds_name}")
            ax.grid(alpha=0.3)
            ax.set_xlim(left=0)
            ax.set_ylim(-0.03, 1.03)
    fig.supxlabel("False alerts per unit per day (lower is better)")
    fig.supylabel("Share of labelled events detected")
    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="outside upper center", ncols=6, frameon=False)
    save(fig, out, "benchmark-tradeoff.png")


def example_graph(run_dir: Path, out: Path) -> None:
    for f in sorted((run_dir / "series" / "nab" / "seed0").glob("*.npz")):
        with np.load(f) as z:
            if "values" in z:
                meta = json.loads(str(z["meta"]))
                arrays = {k: z[k] for k in z.files if k != "meta"}
                break
    else:
        raise SystemExit(f"no example series under {run_dir}")
    start = meta["start"]
    days = (arrays["ts"] - arrays["ts"][0]) / 86400
    fig, axes = plt.subplots(3, 1, figsize=(15, 10), sharex=True, layout="constrained")
    axes[0].plot(days, arrays["values"], color="#333333", linewidth=0.8)
    axes[0].set_title(f"NAB {meta['unit']}: value and labelled windows")
    for ax, m in zip(axes[1:], ("ensemble", "awsrcf-nab"), strict=True):
        label, colour, _ = METHODS[m]
        score = arrays[f"score:{m}"].astype(float)
        score[:start] = np.nan
        ax.plot(days, score, color=colour, linewidth=0.8)
        for level, style in ((0.5, "--"), (0.9, ":")):
            ax.axhline(level, color="#555555", linestyle=style, linewidth=1.2)
        ax.set_ylim(-0.03, 1.05)
        ax.set_title(f"{label}: score (dashed: warning alert, dotted: critical alert)")
    for ax in axes:
        ax.axvspan(0, days[start], color="#bbbbbb", alpha=0.35)
        for a, b in meta["events"]:
            ax.axvspan(days[start + a], days[start + b], color="#e69f00", alpha=0.3)
    axes[2].set_xlabel("Days (grey: warm-up and calibration, orange: labelled anomaly window)")
    save(fig, out, "benchmark-example.png")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results", type=Path, default=ROOT / "docs/benchmark/results.json")
    p.add_argument("--out", type=Path, default=ROOT / "docs/assets")
    p.add_argument("--run-dir", type=Path)
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    data = json.loads(a.results.read_text())["datasets"]
    f1_graph(data, a.out)
    tradeoff_graph(data, a.out)
    if a.run_dir:
        example_graph(a.run_dir, a.out)


if __name__ == "__main__":
    main()
