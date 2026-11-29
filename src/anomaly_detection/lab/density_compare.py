"""Put the events.csv of two subtle fault labs side by side (a dense one and a sparse one).

Both files come from `lab.subtle_report --events-csv`. Per model and size the recall of the two
labs (Wilson 95 percent interval) and, to see whether a model learns the faults as normal, the
recall on injection day 0 against the later days. Tables are in Korean, like the report.

    python -m anomaly_detection.lab.density_compare --dense old/events.csv --sparse new/events.csv
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

from .azure_report import wilson


def load(path: Path) -> list[dict]:
    with path.open() as f:
        return list(csv.DictReader(f))


def _cell(rows: list[dict]) -> str:
    k, n = sum(int(r["detected"]) for r in rows), len(rows)
    if not n:
        return "n/a"
    lo, hi = wilson(k, n)
    return f"{k}/{n} = {k / n:.2f} [{lo:.2f}, {hi:.2f}]"


def render(dense: list[dict], sparse: list[dict], names: tuple[str, str]) -> str:
    models = list(dict.fromkeys(r["model"] for r in sparse))
    lab = {names[0]: dense, names[1]: sparse}
    out = ["", "### 밀도별 탐지율", "",
           f"| 크기 | 모델 | {names[0]} | {names[1]} |", "|---|---|---|---|"]  # fmt: skip
    for sev in ("gross", "subtle"):
        for m in models:
            cells = [
                _cell([r for r in rows if r["model"] == m and r["severity"] == sev])
                for rows in lab.values()
            ]
            out.append(f"| {sev} | {m} | {cells[0]} | {cells[1]} |")
    out += ["", "### 주입 일차별(일차 0과 이후)", "",
            f"| 크기 | 모델 | {names[0]} 일차 0 | {names[0]} 일차 1 이후 | "
            f"{names[1]} 일차 0 | {names[1]} 일차 1 이후 |",
            "|---|---|---|---|---|---|"]  # fmt: skip
    for sev in ("gross", "subtle"):
        for m in models:
            cells = []
            for rows in lab.values():
                mine = [r for r in rows if r["model"] == m and r["severity"] == sev]
                cells += [
                    _cell([r for r in mine if int(r["day"]) == 0]),
                    _cell([r for r in mine if int(r["day"]) > 0]),
                ]
            out.append(f"| {sev} | {m} | " + " | ".join(cells) + " |")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m anomaly_detection.lab.density_compare")
    p.add_argument("--dense", type=Path, required=True)
    p.add_argument("--sparse", type=Path, required=True)
    p.add_argument("--names", default="고밀도,저밀도", help="two labels, dense first")
    p.add_argument("--out", type=Path)
    a = p.parse_args(argv)
    text = render(load(a.dense), load(a.sparse), tuple(a.names.split(",", 1)))  # type: ignore[arg-type]
    print(text)
    if a.out:
        a.out.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
