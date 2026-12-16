"""A causal test for sustained level shifts, independent of single-point tail scores."""

from __future__ import annotations

import math
from collections import deque
from statistics import median

import numpy as np

REFERENCE = 60
RECENT = 9
RUN = 12


class SustainedShift:
    """Calibrate absolute median contrasts, then keep a bounded observation window.

    The current sample participates in the recent window only. A single spike
    cannot dominate either median. Gaps break both windows, including during
    calibration. A warning also requires the current point to agree with the
    displacement, so recovery does not keep a high score on old evidence.

    Frequent short pulses may raise the median threshold above a long but
    modest change. Track the smallest signed displacement of a same-side run
    separately and compare its magnitude to the peak seen during calibration.
    Each residual uses its own causal reference, including on seasonal data.
    """

    def __init__(self, min_delta: float = 0, flat_rise_delta: float = 0):
        self._min_delta = min_delta
        self._flat_rise_delta = flat_rise_delta
        self._flat: float | None = None
        self._window: deque[float] = deque(maxlen=REFERENCE + RECENT)
        self._cal: list[float] | None = []
        self.limit = math.inf
        self._runs: deque[float] = deque(maxlen=RUN)
        self._peak = 0.0
        self._support = 0
        self._run_limit = math.inf

    def fit(self, min_cal: int) -> None:
        if self._cal is not None and len(self._cal) >= min_cal:
            self.limit = max(self._min_delta, float(np.quantile(self._cal, 0.9995)))
        if self._support >= min_cal:
            self._run_limit = max(self._min_delta, self._peak)
        self._cal = None

    def update(self, value: float, gap: bool, calibrating: bool, offset: float = 0) -> float | None:
        """For periodic series, measure residuals around a past-only slot estimate."""
        # Learn one exact level over the entire warm-up and calibration. A missing
        # slot, drift or a seasonal residual permanently disqualifies this path.
        if self._flat_rise_delta and self._cal is not None:
            if gap or offset != 0 or (self._flat is not None and value != self._flat):
                self._flat_rise_delta = 0
            self._flat = value
        if gap or not math.isfinite(offset):
            self._window.clear()
            self._runs.clear()
        if not math.isfinite(offset):
            return None
        self._window.append(value - offset)
        if len(self._window) != self._window.maxlen:
            return None
        values = list(self._window)
        reference = median(values[:REFERENCE])
        shift = median(values[REFERENCE:]) - reference
        current = value - offset - reference
        self._runs.append(current)
        floor = 0.0
        if len(self._runs) == RUN:
            # Mixed signs and returns to the reference both break a run.
            floor = max(0.0, min(self._runs), -max(self._runs))
        if self._cal is not None:
            if calibrating and len(self._runs) == RUN:
                self._peak = max(self._peak, floor)
                self._support += 1
            if calibrating:
                self._cal.append(abs(shift))
            return None
        # A nearly recovered sample cannot inherit a shift from its predecessors.
        if abs(current) <= self._min_delta:
            return None
        # A fast candidate must follow a full window at the learned level. Count
        # consecutive high readings separately from the 60 pre-rise observations.
        # A detector using this option also requires consecutive guarded scores.
        if (
            self._flat_rise_delta
            and math.isfinite(self.limit)
            and self._flat == reference
            and current > self._flat_rise_delta
        ):
            start = len(values)
            while start > REFERENCE and values[start - 1] - reference > self._flat_rise_delta:
                start -= 1
            if all(v == reference for v in values[start - REFERENCE : start]):
                return reference
        if floor > self._run_limit:
            return reference + offset
        if abs(shift) <= self.limit or current * shift <= 0:
            return None
        return reference + offset
