"""Choose the final ensemble composition on every dataset with one objective and report it.

Input: result files of `anomaly-detection-ensemble run --suite m7` (merged). The candidates are
`final_specs()` (and the same with guarded scores, name suffix `|hold`). Nothing here is tuned
on a dataset: the objective below is fixed before the results are read.

Objective of a candidate on a set of datasets:
  mean over the labelled datasets of the mean of the two stage F1
  minus `PENALTY` times the mean over the unlabelled datasets of
  min(`PEN_CAP`, max(0, human stage alerts per unit day / `HUMAN_BUDGET` - 1)).

Pools (datasets every candidate of the pool has on the same units):
- `off`: candidates on plain scores. SMD is its 8 servers that have caster scores (`smd8`).
- `hold`: plain and guarded candidates on the datasets that have guarded scores.

Choice: the candidate with the highest objective on the training datasets (ties go to the
earlier, simpler name). Folds: every dataset left out alone, and the family of the same load
trace (`FAMILY`) left out together. Differences between candidates come with a bootstrap over
the units of a dataset (datasets with fewer than `MIN_UNITS` units are kept as they are).
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

import numpy as np

from ..ensemble.core import STAGES
from .ensemble_cli import HOLD_SUFFIX, _f, final_specs

POOLS = {
    "off": ("nab", "smd8", "psm", "azure", "subtle", "low", "boom", "qa"),
    "hold": ("nab", "psm", "azure", "subtle", "low", "boomB", "qa"),
}
FAMILY = ("azure", "subtle", "low")
HUMAN_BUDGET = 0.1
PENALTY = 0.05
PEN_CAP = 4.0
MIN_UNITS = 6
BOOT = 2000
REFS = {
    "mean3+rules": "nab/none/mean",
    "mean4@0.5": "nab/g0.5/mean",
    "seasonal": "ref:seasonal",
}


def candidates(hold: bool) -> list[str]:
    names = [s.name for s in final_specs()]
    return [*names, *(n + HOLD_SUFFIX for n in names)] if hold else names


def labelled(results: dict, d: str) -> bool:
    return "recall" in next(iter(next(iter(results[d].values())).values()))


def usable(results: dict, pool: str, specs: list[str]) -> tuple[list[str], list[str]]:
    """(datasets of the pool that have every spec on the same units, the dropped ones)."""
    keep, drop = [], []
    for d in POOLS[pool]:
        r = results.get(d, {})
        ok = all(s in r for s in specs) and len({r[s]["ai"]["units"] for s in specs}) == 1
        (keep if ok else drop).append(d)
    return keep, drop


def stage_f1(results: dict, d: str, spec: str) -> float:
    return sum(results[d][spec][s]["f1"] for s in STAGES) / len(STAGES)


def excess(results: dict, d: str, spec: str) -> float:
    return min(PEN_CAP, max(0.0, results[d][spec]["human"]["alerts_per_day"] / HUMAN_BUDGET - 1))


def objective(results: dict, spec: str, ds: list[str]) -> float:
    lab = [stage_f1(results, d, spec) for d in ds if labelled(results, d)]
    unl = [excess(results, d, spec) for d in ds if not labelled(results, d)]
    pen = PENALTY * sum(unl) / len(unl) if unl else 0.0
    return sum(lab) / len(lab) - pen if lab else math.nan


def choose(results: dict, specs: list[str], train: list[str]) -> tuple[str, float]:
    best, bo = specs[0], objective(results, specs[0], train)
    for s in specs[1:]:
        o = objective(results, s, train)
        if o > bo:
            best, bo = s, o
    return best, bo


def _mean(v: list[float]) -> float:
    return sum(v) / len(v) if v else math.nan


def fold_rows(results: dict, specs: list[str], ds: list[str], pool: str) -> list[str]:
    folds = [[d] for d in ds] + [[d for d in FAMILY if d in ds]]
    names = ["고른 것", *REFS]
    head = ["제외", "고른 구성", "학습 목적함수"]
    head += [f"{s} F1: " + " / ".join(names) for s in STAGES]
    out = ["| " + " | ".join(head) + " |", "|---" * len(head) + "|"]
    held = {n: {s: [] for s in STAGES} for n in names}
    for fold in folds:
        train = [d for d in ds if d not in fold]
        pick, o = choose(results, specs, train)
        lab = [d for d in fold if labelled(results, d)]
        cells = []
        for s in STAGES:
            vals = []
            for n, spec in zip(names, [pick, *REFS.values()], strict=True):
                v = _mean([results[d][spec][s]["f1"] for d in lab]) if lab else math.nan
                vals.append(v)
                if len(fold) == 1 and lab:
                    held[n][s].append(v)
            cells.append(" / ".join(_f(x) for x in vals))
        out.append(f"| {'+'.join(fold)} | {pick} | {_f(o)} | " + " | ".join(cells) + " |")
    out += ["", f"라벨 있는 데이터 하나씩 제외한 평균 F1 ({pool} 풀)", ""]
    out += ["| 단계 | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
    for s in STAGES:
        out.append(f"| {s} | " + " | ".join(_f(_mean(held[n][s])) for n in names) + " |")
    return out


def fold_unlabelled(results: dict, specs: list[str], ds: list[str]) -> list[str]:
    out = [
        "| 제외 | 고른 구성 | 단계 | 제외한 데이터 알림/단위일: 고른 것 / mean3+rules |",
        "|---|---|---|---|",
    ]
    for d in (x for x in ds if not labelled(results, x)):
        pick, _ = choose(results, specs, [x for x in ds if x != d])
        for s in STAGES:
            a = results[d][pick][s]["alerts_per_day"]
            b = results[d][REFS["mean3+rules"]][s]["alerts_per_day"]
            out.append(f"| {d} | {pick} | {s} | {_f(a)} / {_f(b)} |")
    return out


# ---- bootstrap -------------------------------------------------------------------------


def _f1(ev, det, al, fa) -> np.ndarray:
    with np.errstate(divide="ignore", invalid="ignore"):
        p = (al - fa) / al
        r = det / ev
        f = np.where(p + r > 0, 2 * p * r / (p + r), 0.0)
    return np.where(al > 0, f, 0.0)


def boot_objective(
    results: dict, specs: list[str], ds: list[str], rng: np.random.Generator, n: int = BOOT
) -> np.ndarray:
    """(spec, draw) objective. A draw resamples the units of every dataset (the same units for
    every spec, so differences are paired)."""
    out = np.zeros((len(specs), n))
    lab = [d for d in ds if labelled(results, d)]
    unl = [d for d in ds if not labelled(results, d)]
    for d in ds:
        units = len(results[d][specs[0]]["ai"]["unit_rec"])
        idx = rng.integers(0, units, (n, units)) if units >= MIN_UNITS else np.zeros((n, 0), int)
        for i, sp in enumerate(specs):
            for stage in STAGES:
                if d in unl and stage != "human":
                    continue
                rec = np.array(results[d][sp][stage]["unit_rec"], dtype=float)
                if len(rec) != units:
                    raise ValueError(f"{d} {sp}: units differ")
                s = rec[idx].sum(axis=1) if idx.shape[1] else np.tile(rec.sum(axis=0), (n, 1))
                if d in lab:
                    out[i] += _f1(s[:, 0], s[:, 1], s[:, 2], s[:, 3]) / len(STAGES) / len(lab)
                else:
                    ex = np.clip(s[:, 2] / s[:, 4] / HUMAN_BUDGET - 1, 0, PEN_CAP)
                    out[i] -= PENALTY * ex / len(unl)
    return out


def ci(v: np.ndarray) -> str:
    lo, hi = np.quantile(v, [0.025, 0.975])
    return f"[{lo:+.3f}, {hi:+.3f}]"


def ranking(results: dict, specs: list[str], ds: list[str], top: int = 5) -> list[str]:
    rank = sorted(specs, key=lambda s: -objective(results, s, ds))
    lab = [d for d in ds if labelled(results, d)]
    out = ["| 순위 | 구성 | 목적함수 | " + " | ".join(f"{d} F1" for d in lab) + " |"]
    out.append("|---" * (3 + len(lab)) + "|")
    for s in rank[:top] + [r for r in REFS.values() if r not in rank[:top]]:
        place = str(rank.index(s) + 1) if s in rank else "기준"
        out.append(
            f"| {place} | {s} | {_f(objective(results, s, ds))} | "
            + " | ".join(_f(stage_f1(results, d, s)) for d in lab)
            + " |"
        )
    top_s = rank[:top]
    b = boot_objective(results, top_s, ds, np.random.default_rng(0))
    out += ["", f"상위 {top}개의 목적함수 95% 구간과 쌍별 차이(행 빼기 열, 부트스트랩 {BOOT}회)\n"]
    out += [
        "| 구성 | 목적함수 구간 | " + " | ".join(s for s in top_s[1:]) + " |",
        "|---" * (2 + len(top_s) - 1) + "|",
    ]
    for i, s in enumerate(top_s[:-1]):
        cells = []
        for j, t in enumerate(top_s[1:], 1):
            cells.append(
                f"{objective(results, s, ds) - objective(results, t, ds):+.3f} {ci(b[i] - b[j])}"
                if j > i
                else ""
            )
        out.append(f"| {s} | {ci(b[i])} | " + " | ".join(cells) + " |")
    wins = [
        sum(stage_f1(results, d, top_s[0]) > stage_f1(results, d, t) for d in lab)
        for t in top_s[1:]
    ]
    out += [
        "",
        f"데이터별 비교(라벨 있는 {len(lab)}개 중 1위 구성이 더 높은 개수): "
        + ", ".join(f"{t} {w}" for t, w in zip(top_s[1:], wins, strict=True)),
    ]
    return out


def hold_pairs(results: dict, ds: list[str]) -> list[str]:
    base = [s.name for s in final_specs()]
    specs = [*base, *(n + HOLD_SUFFIX for n in base)]
    b = boot_objective(results, specs, ds, np.random.default_rng(1))
    k = len(base)
    out = ["| 구성 | hold 끔 | hold 켬 | 차이(켬 빼기 끔) | 95% 구간 |", "|---|---|---|---|---|"]
    for i, n in enumerate(base):
        off, on = objective(results, n, ds), objective(results, n + HOLD_SUFFIX, ds)
        out.append(f"| {n} | {_f(off)} | {_f(on)} | {on - off:+.3f} | {ci(b[k + i] - b[i])} |")
    return out


# ---- detail tables --------------------------------------------------------------------


def detail(results: dict, d: str, names: list[str]) -> list[str]:
    out = []
    if labelled(results, d):
        for s in STAGES:
            out += [
                f"\n{d} {s} 단계\n",
                "| 구성 | 이벤트 | 탐지율 | 정밀도 | 오탐/단위일 | F1 | 지연 중앙값(분) |",
                "|---|---|---|---|---|---|---|",
            ]
            for n in names:
                m = results[d][n][s]
                out.append(
                    f"| {n} | {m['events']} | {_f(m['recall'])} | {_f(m['precision'])} "
                    f"| {_f(m['fa_per_day'])} | {_f(m['f1'])} | {_f(m['delay_median_min'], 1)} |"
                )
    else:
        out += [
            f"\n{d}\n",
            "| 구성 | 단위 | AI 알림/단위일 | 사람 알림/단위일 | 사람 예산 충족 | 사람 침묵 |",
            "|---|---|---|---|---|---|",
        ]
        for n in names:
            a, h = results[d][n]["ai"], results[d][n]["human"]
            out.append(
                f"| {n} | {h['units']} | {_f(a['alerts_per_day'])} | {_f(h['alerts_per_day'])} "
                f"| {_f(h['within_budget'], 2)} | {_f(h['silent_share'], 2)} |"
            )
    return out


def matrix(results: dict, specs: list[str], ds: list[str]) -> list[str]:
    cols = [f"{d} F1" if labelled(results, d) else f"{d} 사람 알림/일" for d in ds]
    out = ["| 구성 | 목적함수 | " + " | ".join(cols) + " |", "|---" * (2 + len(ds)) + "|"]
    for s in sorted(specs, key=lambda x: -objective(results, x, ds)):
        cells = [
            _f(stage_f1(results, d, s))
            if labelled(results, d)
            else _f(results[d][s]["human"]["alerts_per_day"])
            for d in ds
        ]
        out.append(f"| {s} | {_f(objective(results, s, ds))} | " + " | ".join(cells) + " |")
    return out


def render(results: dict, focus: list[str] | None = None) -> str:
    out = ["## 풀 1: hold 끔, 후보 21개\n"]
    specs = candidates(False)
    ds, drop = usable(results, "off", specs + list(REFS.values()))
    unit_n = {d: results[d][specs[0]]["ai"]["units"] for d in ds}
    out += ["- 데이터와 단위 수: " + ", ".join(f"{d} {n}" for d, n in unit_n.items())]
    out += [f"- 후보가 모두 없어 뺀 데이터: {', '.join(drop) or '없음'}"]
    out += ["\n### 데이터 하나(와 계열) 제외 선택\n", *fold_rows(results, specs, ds, "off")]
    out += ["\n라벨 없는 데이터를 제외한 폴드의 알림\n", *fold_unlabelled(results, specs, ds)]
    pick, o = choose(results, specs, ds)
    out += [f"\n### 전체 데이터 기준 순위\n\n- 1위 {pick}, 목적함수 {_f(o)}\n"]
    out += ranking(results, specs, ds)
    every = list(dict.fromkeys([*specs, *REFS.values()]))
    out += ["\n### 후보별 데이터별 값\n", *matrix(results, every, ds)]
    top = sorted(specs, key=lambda s: -objective(results, s, ds))[:5]
    names = list(dict.fromkeys([*top, *REFS.values()]))
    out += ["\n### 상위 후보 상세(풀 1)"]
    for d in [*ds, "subtle/gross", "subtle/subtle", "low/gross", "low/subtle"]:
        if d in results and all(n in results[d] for n in names):
            out += detail(results, d, names)
    if "smd" in results:
        full = max(results["smd"][s]["ai"]["units"] for s in specs if s in results["smd"])
        sub = [s for s in specs if s in results["smd"] and results["smd"][s]["ai"]["units"] == full]
        show = list(
            dict.fromkeys(
                [pick, *REFS.values(), *sorted(sub, key=lambda x: -stage_f1(results, "smd", x))[:3]]
            )
        )
        out += [
            f"\n### SMD {full}대(caster 없는 후보만, 풀 밖 참고)\n",
            "| 구성 | ai F1 | human F1 |",
            "|---|---|---|",
        ]
        out += [
            f"| {s} | {_f(results['smd'][s]['ai']['f1'])} "
            f"| {_f(results['smd'][s]['human']['f1'])} |"
            for s in show
            if s in results["smd"]
        ]
    out += ["\n## 풀 2: hold 끔과 켬, 후보 42개\n"]
    specs2 = candidates(True)
    ds2, drop2 = usable(results, "hold", specs2)
    out += [f"- 데이터: {', '.join(ds2)}"]
    out += [f"- 후보가 모두 없어 뺀 데이터: {', '.join(drop2) or '없음'}"]
    if ds2:
        out += ["\n### 데이터 하나(와 계열) 제외 선택\n", *fold_rows(results, specs2, ds2, "hold")]
        pick2, o2 = choose(results, specs2, ds2)
        out += [f"\n### 전체 데이터 기준 순위\n\n- 1위 {pick2}, 목적함수 {_f(o2)}\n"]
        out += ranking(results, specs2, ds2)
        out += ["\n### hold 켬과 끔 짝 비교\n", *hold_pairs(results, ds2)]
        out += ["\n### 후보별 데이터별 값\n", *matrix(results, specs2, ds2)]
    if focus:
        out += ["\n## 지정 후보 상세"]
        for d in [*results]:
            if "|" not in d and all(f in results[d] for f in focus):
                out += detail(results, d, focus)
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="final-select", description=__doc__)
    p.add_argument("json", type=Path, nargs="+", help="m7 suite result files, merged")
    p.add_argument("--focus", action="append", default=[], help="also detail this candidate")
    a = p.parse_args(argv)
    res: dict = {}
    for f in a.json:
        res.update(json.loads(f.read_text())["results"])
    # the recorded private metrics only appear as an aggregate under a neutral name
    text = re.sub(r"\bqa\b", "비공개재생", render(res, a.focus))
    print(text.replace(HOLD_SUFFIX, "+hold"))  # a pipe would split table cells
    return 0


if __name__ == "__main__":
    sys.exit(main())
