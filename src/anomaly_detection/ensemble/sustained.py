"""A causal test for sustained level shifts, independent of single-point tail scores."""

from __future__ import annotations

import math
from collections import deque
from statistics import median

import numpy as np

REFERENCE = 60
RECENT = 9


class SustainedShift:
    """Calibrate absolute median contrasts, then keep a bounded observation window.

    The current sample participates in the recent window only. A single spike
    cannot dominate either median. Gaps break both windows, including during
    calibration. A warning also requires the current point to agree with the
    displacement, so recovery does not keep a high score on old evidence.
    """

    def __init__(self):
        self._window: deque[float] = deque(maxlen=REFERENCE + RECENT)
        self._cal: list[float] | None = []
        self.limit = math.inf

    def fit(self, min_cal: int) -> None:
        if self._cal is not None and len(self._cal) >= min_cal:
            self.limit = float(np.quantile(self._cal, 0.9995))
        self._cal = None

    def update(self, value: float, gap: bool, calibrating: bool, offset: float = 0) -> float | None:
        """For periodic series, measure residuals around a past-only slot estimate."""
        if gap or not math.isfinite(offset):
            self._window.clear()
        if not math.isfinite(offset):
            return None
        self._window.append(value - offset)
        if len(self._window) != self._window.maxlen:
            return None
        values = list(self._window)
        reference = median(values[:REFERENCE])
        shift = median(values[REFERENCE:]) - reference
        if self._cal is not None:
            if calibrating:
                self._cal.append(abs(shift))
            return None
        if abs(shift) <= self.limit or (value - offset - reference) * shift <= 0:
            return None
        return reference + offset
