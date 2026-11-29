"""Mean of the highest score inside each event, by injection day, from the events CSV of
`anomaly_detection.lab.subtle_report --events-csv`. Shows whether a model still reacts after the
first injection day (the models that learn failures fall to near zero from day 1).

    python scripts/m6_order.py subtle-events.csv fixed,awsrcf-nab,awsrcf-nab+hold
"""

import csv
import sys
from collections import defaultdict

import numpy as np

rows = list(csv.DictReader(open(sys.argv[1])))  # noqa: SIM115
models = sys.argv[2].split(",")
days = [f"일차 {d} {k}" for k in ("평균", "탐지") for d in range(3)]
print("| 크기 | 모델 | " + " | ".join(days) + " |")
print("|---|---|---|---|---|---|---|---|")
for sev in ("gross", "subtle"):
    for m in models:
        score, hit = defaultdict(list), defaultdict(list)
        for r in rows:
            if r["model"] == m and r["severity"] == sev:
                score[int(r["day"])].append(float(r["max_score"]))
                hit[int(r["day"])].append(int(r["detected"]))
        cells = [f"{np.nanmean(score[d]):.2f}" for d in range(3)]
        cells += [f"{sum(hit[d])}/{len(hit[d])}" for d in range(3)]
        print(f"| {sev} | {m} | " + " | ".join(cells) + " |")
