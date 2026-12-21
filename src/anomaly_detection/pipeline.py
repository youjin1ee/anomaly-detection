"""Per-series pipeline: model plus the guards that apply to every model."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from .models import Model


@dataclass(frozen=True, slots=True)
class Result:
    timestamp: float
    value: float
    score: float
    expected: float
    lower: float | None
    upper: float | None
    tier: int | None = None
    instant_score: float | None = None
    instant_tier: int | None = None


def apply_guards(
    score: float,
    value: float,
    expected: float,
    direction: str = "both",
    min_expected: float = 0.0,
    tolerance_amount: float = 0.0,
    tolerance_ratio: float = 0.0,
) -> float:
    """Guards shared by every model: direction, low-traffic floor and tolerance.

    Pure function, so replays can apply different guard settings to stored model scores."""
    dev = value - expected
    if (direction == "above" and dev <= 0) or (direction == "below" and dev >= 0):
        return 0.0
    # Low traffic protection: a tiny expected value makes downward moves meaningless noise.
    # A fall from a large expected value to zero is not affected, because expected is large.
    if dev < 0 and expected < min_expected:
        return 0.0
    if abs(dev) <= tolerance_amount or abs(dev) <= tolerance_ratio * abs(expected):
        return 0.0
    return score


class SeriesPipeline:
    def __init__(
        self,
        model: Model,
        direction: str = "both",
        warmup_samples: int = 0,
        min_expected: float = 0.0,
        tolerance_amount: float = 0.0,
        tolerance_ratio: float = 0.0,
        confirm_samples: int = 1,
        interval: float | None = None,
    ):
        if confirm_samples < 1 or (confirm_samples > 1 and (interval is None or interval <= 0)):
            raise ValueError("confirmation needs a positive sample count and evaluation interval")
        self._interval = interval
        self._window: deque[tuple[float, int]] | None = (
            deque(maxlen=confirm_samples) if confirm_samples > 1 else None
        )
        self._model = model
        self._direction = direction
        self._warmup = warmup_samples
        self._min_expected = min_expected
        self._tol_amount = tolerance_amount
        self._tol_ratio = tolerance_ratio
        self.samples = 0
        self.last_timestamp = float("-inf")
        self.last_result: Result | None = None

    @property
    def training_samples_remaining(self) -> int | None:
        """Models without a known training horizon omit this estimate."""
        return getattr(self._model, "training_samples_remaining", None)

    def components(self) -> dict[str, int]:
        """Which parts of a composite model take part in the score (empty for single models)."""
        f = getattr(self._model, "components", None)
        return f() if f else {}

    def close(self) -> None:
        """Release model resources (the awsrcf forest lives in the bridge JVM). Safe to repeat."""
        f = getattr(self._model, "close", None)
        if f:
            f()

    @property
    def ready(self) -> bool:
        return self.last_result is not None

    def update(self, timestamp: float, value: float) -> Result | None:
        """Feed one sample. Returns None while warming up (no score exists yet).

        Out-of-order or repeated timestamps are ignored, so overlapping backfill and live
        evaluation cannot double count a sample.
        """
        if timestamp <= self.last_timestamp:
            return None
        if self._window and not math.isclose(timestamp - self.last_timestamp, self._interval):
            self._window.clear()
        self.last_timestamp = timestamp
        out = self._model.update(timestamp, value)
        self.samples += 1
        if out is None or self.samples < self._warmup:
            if self._window:
                self._window.clear()
            self.last_result = None
            return None

        score = apply_guards(
            out.score,
            value,
            out.expected,
            self._direction,
            self._min_expected,
            self._tol_amount,
            self._tol_ratio,
        )

        # The tier and score are two views of the same guarded observation.
        tier = 0 if score == 0 and out.tier is not None else out.tier
        instant_score = instant_tier = None
        if self._window is not None:
            # Minimum over the last N scores passes a threshold iff all N did.
            # Require a full window. A low current point ends a run immediately.
            instant_score, instant_tier = score, tier
            self._window.append((score, tier or 0))
            if len(self._window) == self._window.maxlen:
                score, confirmed = min(self._window)
            else:
                score, confirmed = 0.0, 0
            if tier is not None:
                tier = confirmed
        self.last_result = Result(
            timestamp,
            value,
            score,
            out.expected,
            out.lower,
            out.upper,
            tier,
            instant_score,
            instant_tier,
        )
        return self.last_result
