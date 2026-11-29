"""Choose the periodic routing by leave-one-dataset-out and report the held-out results.

Input: result files of `anomaly-detection-ensemble run --suite m6` (merged). A candidate is a
spec named `pr-<mode>@<gate>`. For every fold the candidate is chosen on the other datasets and
looked up on the held-out ones, so the number reported for a dataset never saw its own labels.

Choice on the training datasets:
- objective: mean over the labelled datasets of the mean of the two stage F1.
- constraint: on every unlabelled dataset the pooled alerts per unit day of both stages stay
  within `FA_FACTOR` times those of the baseline, or within half the stage budget.
- the baseline wins unless a candidate is better by `MIN_GAIN` in the objective.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from ..ensemble.core import STAGES
from .ensemble_cli import _f

BASE = "mean3+rules"
SEASONAL = "seasonal"
FA_FACTOR = 1.5
MIN_GAIN = 0.005
BUDGETS = {"ai": 1.0, "human": 0.1}


def is_labelled(results: dict, d: str) -> bool:
    return "recall" in next(iter(next(iter(results[d].values())).values()))


def datasets(results: dict) -> list[str]:
    return [d for d in results if "/" not in d]


def objective(results: dict, spec: str, train: list[str]) -> float:
    v = [
        sum(results[d][spec][s]["f1"] for s in STAGES) / len(STAGES)
        for d in train
        if is_labelled(results, d)
    ]
    return sum(v) / len(v) if v else math.nan


def allowed(results: dict, spec: str, train: list[str]) -> bool:
    for d in train:
        if is_labelled(results, d):
            continue
        for s in STAGES:
            fa = results[d][spec][s]["alerts_per_day"]
            cap = max(FA_FACTOR * results[d][BASE][s]["alerts_per_day"], BUDGETS[s] / 2)
            if fa > cap:
                return False
    return True


def choose(results: dict, train: list[str]) -> tuple[str, float, float]:
    """(spec, its objective, the baseline objective) on the training datasets."""
    base = objective(results, BASE, train)
    cands = [s for s in next(iter(results.values())) if s.startswith("pr-")]
    cands = [c for c in cands if allowed(results, c, train)]
    best = max(cands, key=lambda c: objective(results, c, train), default=None)
    if best is None:
        return BASE, base, base
    o = objective(results, best, train)
    return (best, o, base) if o >= base + MIN_GAIN else (BASE, base, base)


def stage_row(m: dict, labelled: bool) -> str:
    if labelled:
        return (
            f"{m['events']} | {_f(m['recall'])} | {_f(m['miss'])} | {_f(m['precision'])} "
            f"| {_f(m['fa_per_day'])} | {_f(m['f1'])} | {_f(m['delay_median_min'], 1)}"
        )
    return (
        f"{m['units']} | {m['alerts']} | {_f(m['alerts_per_day'])} | {_f(m['fa_per_unit_day_mean'])} "
        f"| {_f(m['within_budget'], 2)} | {_f(m['silent_share'], 2)}"
    )


def detail(results: dict, d: str, chosen: str) -> list[str]:
    lab = is_labelled(results, d)
    head = (
        "| 구성 | 이벤트 | 탐지율 | 미탐 | 정밀도 | 오탐/단위일 | F1 | 지연 중앙값(분) |\n"
        "|---|---|---|---|---|---|---|---|"
        if lab
        else "| 구성 | 단위 | 알림 | 합계/단위일 | 평균/단위일 | 예산 충족 | 침묵 |\n|---|---|---|---|---|---|---|"
    )
    out = []
    for s in STAGES:
        out += [f"\n{s} 단계\n", head]
        for name in dict.fromkeys([chosen, BASE, SEASONAL]):
            out.append(f"| {name} | {stage_row(results[d][name][s], lab)} |")
    return out


def folds(results: dict) -> list[list[str]]:
    ds = datasets(results)
    f = [[d] for d in ds]
    if "azure" in ds and "subtle" in ds:
        f.append(["azure", "subtle"])  # both are the same kind of serving lab
    return f


def render(results: dict, periods: dict, final: str | None = None) -> str:
    ds = datasets(results)
    lab = [d for d in ds if is_labelled(results, d)]
    out = ["### 일 주기 강도(보정 이전 데이터, 시계열별)\n"]
    out += [
        "| 데이터 | 시계열 | 값 없음 | p10 | p25 | 중앙값 | p75 | p90 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for k, p in periods.items():
        out.append(
            f"| {k.replace('|', ' ')} | {p['series']} | {_f(p['nan_share'], 2)} | {_f(p['p10'], 2)} | {_f(p['p25'], 2)} "
            f"| {_f(p['median'], 2)} | {_f(p['p75'], 2)} | {_f(p['p90'], 2)} |"
        )
    out += ["\n### 후보 선택 요약(데이터 하나 제외)\n"]
    out += [
        "| 제외 | 고른 구성 | 학습 목적함수(고른 것) | 학습 목적함수(기준) | "
        + " | ".join(f"{s} F1: 고른 것 / 기준 / seasonal" for s in STAGES)
        + " |",
        "|---|---|---|---|---|---|",
    ]
    held: dict[str, dict[str, float]] = {
        n: {s: 0.0 for s in STAGES} for n in ("chosen", BASE, SEASONAL)
    }
    detail_blocks, nlab = [], 0
    for fold in folds(results):
        train = [d for d in ds if d not in fold]
        pick, o, ob = choose(results, train)
        cells = []
        for s in STAGES:
            vals = []
            for name in (pick, BASE, SEASONAL):
                v = [results[d][name][s]["f1"] for d in fold if d in lab]
                vals.append(sum(v) / len(v) if v else math.nan)
            cells.append(" / ".join(_f(x) for x in vals))
        out.append(
            f"| {'+'.join(fold)} | {pick} | {_f(o)} | {_f(ob)} | " + " | ".join(cells) + " |"
        )
        if len(fold) == 1 and fold[0] in lab:
            nlab += 1
            for name, key in ((pick, "chosen"), (BASE, BASE), (SEASONAL, SEASONAL)):
                for s in STAGES:
                    held[key][s] += results[fold[0]][name][s]["f1"]
        for d in fold:
            detail_blocks.append(f"\n#### 제외 {d}: {pick}\n")
            detail_blocks += detail(results, d, pick)
            for sub in (x for x in results if x.startswith(d + "/")):
                detail_blocks.append(f"\n#### 제외 {d}의 크기 부분 {sub}: {pick}\n")
                detail_blocks += detail(results, sub, pick)
    out += [
        "\n라벨 있는 데이터 하나씩 제외한 평균 F1 (고른 것 / 기준 / seasonal 단독)\n",
        "| 단계 | 고른 것 | 기준 | seasonal |",
        "|---|---|---|---|",
    ]
    for s in STAGES:
        out.append(
            f"| {s} | "
            + " | ".join(_f(held[k][s] / nlab) for k in ("chosen", BASE, SEASONAL))
            + " |"
        )
    out += ["\n### 제외한 데이터에서의 성능", *detail_blocks]
    pick, o, ob = choose(results, ds)
    out += [f"\n### 전체 데이터로 고른 구성\n\n- {pick}: 목적함수 {_f(o)}, 기준 {_f(ob)}"]
    out += ["\n전체 데이터 목적함수(행: 방식, 열: 일 주기 기준값, 제약 위반은 x 표시)\n"]
    gates = sorted({float(c.split("@")[1]) for c in results[ds[0]] if c.startswith("pr-")})
    modes = sorted({c[3:].split("@")[0] for c in results[ds[0]] if c.startswith("pr-")})
    out += [
        "| 방식 | " + " | ".join(f"{g:g}" for g in gates) + " |",
        "|---" * (len(gates) + 1) + "|",
    ]
    for m in modes:
        row = []
        for g in gates:
            c = f"pr-{m}@{g:g}"
            row.append(_f(objective(results, c, ds)) + ("" if allowed(results, c, ds) else " x"))
        out.append(f"| {m} | " + " | ".join(row) + " |")
    out += [
        "\n전체 후보의 데이터별 값(라벨 있는 데이터는 두 단계 F1 평균, 없는 데이터는 알림/단위일 ai / human)\n"
    ]
    cols = [f"{d} F1" if d in lab else f"{d} 알림/일" for d in ds]
    out += ["| 구성 | " + " | ".join(cols) + " |", "|---" * (len(ds) + 1) + "|"]
    for name in (BASE, SEASONAL, *(c for c in results[ds[0]] if c.startswith("pr-"))):
        cells = []
        for d in ds:
            r = results[d][name]
            if d in lab:
                cells.append(_f(sum(r[s]["f1"] for s in STAGES) / len(STAGES)))
            else:
                cells.append(" / ".join(_f(r[s]["alerts_per_day"]) for s in STAGES))
        out.append(f"| {name} | " + " | ".join(cells) + " |")
    out.append(
        f"\n기준 {BASE} {_f(objective(results, BASE, ds))}, seasonal 단독 {_f(objective(results, SEASONAL, ds))}"
    )
    if final:
        out += [f"\n### {final}의 데이터별 전체 결과(제외 없음)"]
        for d in results:
            out += [f"\n#### {d}", *detail(results, d, final)]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="routing-select", description=__doc__)
    p.add_argument("json", type=Path, nargs="+", help="m6 suite result files, merged")
    p.add_argument("--final", help="also print the whole results of this candidate")
    a = p.parse_args(argv)
    res: dict = {}
    periods: dict = {}
    for f in a.json:
        doc = json.loads(f.read_text())
        res.update(doc["results"])
        periods.update(doc.get("periods", {}))
    print(render(res, periods, a.final))
    return 0


if __name__ == "__main__":
    sys.exit(main())
