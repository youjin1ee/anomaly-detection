"""New-normal guard: pause learning while a sample is clearly anomalous, accept a lasting shift.

A model that keeps learning from a failure takes it for the new normal after a while and stops
reporting it (m4 and m5 fault injection results). A model that never learns from anomalies keeps
alerting on a level shift that is real (NAB, docs/results/m6-new-normal.md). `HoldGate` is the
rule between the two, shared by every model that has it (`hold=True`):

- A sample is held (not learned) when its score is at or above the `quantile` of the model's
  own scores of samples it learned over the last `ref_seconds`. That is the empirical body of
  the ensemble calibration (`ensemble/tail.py`): surprise -log10 p >= 2 for the default 0.99.
  The reference holds learned samples only, so a long anomaly does not raise its own threshold.
- A run of held samples that lasts `max_hold` seconds is accepted as the new normal: learning
  resumes, and stays on until the score has been below the threshold for `release` seconds.
- No holding until the reference has `MIN_REF` scores (the models' own warm-up).

All lengths are series time (seconds), so one setting fits every sampling interval.
"""

from __future__ import annotations

import math
from collections import deque
from typing import Any

import numpy as np

MAX_HOLD = 6 * 3600.0
QUANTILE = 0.99
REF_SECONDS = 3 * 86400.0  # the calibration window of the ensemble
RELEASE = 900.0
MIN_REF = 100  # the ensemble leaves a model out below this many calibration scores
MIN_REF_LEN = 300  # reference length floor for coarse series, as the ensemble calibration
REFRESH = 16  # samples between quantile updates

HOLD_PARAMS = {"hold", "hold_max_seconds", "hold_quantile"}


class HoldGate:
    """`limit(ts)` before a sample is learned, `observe(ts, score, held)` after."""

    def __init__(
        self,
        interval: float,
        max_hold: float = MAX_HOLD,
        quantile: float = QUANTILE,
        ref_seconds: float = REF_SECONDS,
        release: float = RELEASE,
    ):
        if interval <= 0 or max_hold <= 0 or not 0 < quantile < 1:
            raise ValueError("interval > 0, hold_max_seconds > 0 and 0 < hold_quantile < 1")
        self._max_hold = max_hold
        self._q = quantile
        self._release = max(1, round(release / interval))
        self._ref: deque[float] = deque(maxlen=max(MIN_REF_LEN, round(ref_seconds / interval)))
        self._thr = math.inf
        self._since = 0
        self._run_start: float | None = None
        self._below = 0
        self.accepted = False  # the current run was taken as the new normal
        self.held = 0  # samples held so far, for inspection

    @classmethod
    def from_params(cls, hold: bool, interval: float, **kw: Any) -> HoldGate | None:
        return cls(interval, **{k: v for k, v in kw.items() if v is not None}) if hold else None

    @property
    def threshold(self) -> float:
        return self._thr

    def limit(self, ts: float) -> float:
        """Scores at or above this are held. inf: learn everything (no reference yet, or the
        run of held samples reached `max_hold`)."""
        if self.accepted:
            return math.inf
        if self._run_start is not None and ts - self._run_start >= self._max_hold:
            self.accepted = True
            return math.inf
        return self._thr

    def observe(self, ts: float, score: float, held: bool) -> None:
        if not math.isfinite(score):
            return
        if score >= self._thr:
            self._below = 0
            if held and self._run_start is None:
                self._run_start = ts
        else:
            self._below += 1
            if self._below >= self._release:
                self._run_start, self.accepted = None, False
        if held:
            self.held += 1
            return
        self._ref.append(score)
        self._since += 1
        if len(self._ref) >= MIN_REF and (self._since >= REFRESH or math.isinf(self._thr)):
            q = float(np.quantile(np.fromiter(self._ref, float, len(self._ref)), self._q))
            self._thr = max(q, 1e-12)  # a flat zero reference must not hold everything
            self._since = 0
