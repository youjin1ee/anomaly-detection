"""Ensemble model: several member models, one calibrated score, two alert stages.

By default, streams the same steps as `ensemble/core.py` (a test keeps them equal):

1. warm-up (`warmup` samples): members learn, nothing is scored (the model returns None).
2. calibration (`cal` samples): members score, the scores are kept, still None.
3. at the end of calibration the raw scores of every member are turned into surprise values
   (`ensemble/tail.py`), combined, and the thresholds of the two stages are taken from the
   budgets on that window.
4. after that every sample gets `score` (0.5 at the ai stage threshold, 0.9 at the human stage
   threshold, 1.0 for a forced alert) and `tier` (0 none, 1 ai, 2 human).

Optional `sustained_shift` adds a warning on a persistent change in the rolling median.
Optional `sustained_min_delta` uses native units for this warning only, in place of
the default 5% band. It applies to the window and the latest sample.
Optional `flat_rise_delta` admits fast upward candidates after strictly constant training.
The shift uses residuals when the daily gate selects the seasonal member. See
`docs/results/sustained-shift.md` for the calibration and synthetic benchmark. Consecutive
confirmation runs in the pipeline after the detector's own guards.

State is rebuilt from the backfill after a restart, which must therefore cover warm-up and
calibration (default 2 + 3 days). The member `fixed` is the data based range: half the minimum
and 1.5 times the maximum of the warm-up.

Defaults are the configuration chosen in docs/results/m7-final-select.md: members awsrcf-nab,
subpca and fixed, mean, rules on, and `seasonal` added to the mean only for a series whose daily
strength (`ensemble/periodicity.py`, same function as the array path) is at least
`seasonal_gate` (0.5). The strength is measured once, when calibration ends, and kept.

A member that cannot run (awsrcf-nab without a JVM or jars) is left out with a warning and shows
up as 0 in `components()` (exported as `anomaly_component_active`); the rest keep working.

Parameters: members (names, default awsrcf-nab, subpca, fixed), combine (max, mean, vote,
default mean), vote, route (members and combination by metric kind), metric_kind, rules, warmup,
cal, budget_ai, budget_human, seasonal_gate (null: off; ignored when `seasonal` is a member),
per_minute (events per minute per unit of value, for the sparse rule), zero_is_real. `members`
entries are names of a preset or {"kind": ..., "params": ...}.
"""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from typing import Any

import numpy as np

from ..ensemble.combine import ROUTES, combine, with_seasonal
from ..ensemble.core import (
    FORCED,
    EnsembleConfig,
    EnsembleSpec,
    fit_calibrators,
    prepare_series,
    score01,
    tier_of,
    unit_score,
)
from ..ensemble.rules import (
    DIRECTION,
    SeriesInfo,
    is_excluded,
    series_scale,
    stride_of,
    suppressed,
    zero_drop_now,
)
from ..ensemble.sustained import SustainedShift
from .awsrcf import AwsRcfUnavailable
from .base import ModelOutput, check_params, create_model, register_model

log = logging.getLogger(__name__)

PRESETS: dict[str, tuple[str, dict[str, Any]]] = {
    "awsrcf-nab": (
        "awsrcf",
        {
            "mode": "rcf",
            "shingle_size": 1,
            "num_trees": 100,
            "sample_size": 256,
            "time_decay": 1e-5,
            "score_div": 8.0,
        },
    ),
    "awsrcf": ("awsrcf", {"mode": "caster"}),
    "subpca": ("subpca", {}),
    "seasonal": ("seasonal", {}),
    "rcf": ("rcf", {}),
}
DEFAULT_MEMBERS = ("awsrcf-nab", "subpca", "fixed")
DEFAULT_SEASONAL_GATE = 0.5
_DOWN: dict[str, str] = {}  # member name -> reason, so one process starts a failing JVM once
FIXED_LOWER_RATIO = 0.5
FIXED_UPPER_RATIO = 1.5


def fixed_limits(warmup_values: np.ndarray) -> tuple[float, float]:
    """Half the minimum and 1.5 times the maximum of the warm-up (the evaluation's fixed limit)."""
    # shortcut: min <= 0 leaves the lower limit dead, metrics are >= 0; revisit for a signed metric
    return (
        FIXED_LOWER_RATIO * float(warmup_values.min()),
        FIXED_UPPER_RATIO * float(warmup_values.max()),
    )


class _Ring:
    """The last `size` values, `back(k)` being the value k samples before the newest (k=1)."""

    def __init__(self, size: int):
        self.buf = np.full(size, np.nan)
        self.count = 0

    def push(self, v: float) -> None:
        self.buf[self.count % len(self.buf)] = v
        self.count += 1

    def skip(self, missing: int) -> None:
        """Advance over missing slots in bounded time, even across a long outage."""
        if missing >= len(self.buf):
            self.buf.fill(np.nan)
        else:
            start = self.count % len(self.buf)
            end = start + missing
            self.buf[start:end] = np.nan
            if end > len(self.buf):
                self.buf[: end - len(self.buf)] = np.nan
        self.count += missing

    def back(self, k: int) -> float:
        if k > self.count or k > len(self.buf):
            return math.nan
        return float(self.buf[(self.count - k) % len(self.buf)])


def _positive_delta(params: dict[str, Any], key: str) -> float:
    if key not in params:
        return 0.0
    value = params[key]
    try:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError
        result = float(value)
        if not math.isfinite(result) or result <= 0:
            raise ValueError
        return result
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{key} must be finite and positive") from exc


class EnsembleModel:
    def __init__(self, params: dict[str, Any], interval: float, seed: int):
        sustained = params.get("sustained_shift", False)
        if not isinstance(sustained, bool):
            raise ValueError("sustained_shift must be a boolean")
        delta = _positive_delta(params, "sustained_min_delta")
        if delta and not sustained:
            raise ValueError("sustained_min_delta requires sustained_shift")
        flat = _positive_delta(params, "flat_rise_delta")
        if flat and (not delta or flat <= delta):
            raise ValueError("flat_rise_delta must exceed an explicit sustained_min_delta")
        self._shift = SustainedShift(delta, flat) if sustained else None
        self._interval = interval
        self._last_slot: int | None = None
        self.cfg = EnsembleConfig(
            budgets=(params.get("budget_ai", 1.0), params.get("budget_human", 0.1))
        )
        self.spd = max(1, round(86400.0 / interval))
        self.warmup = int(params.get("warmup", 2 * self.spd))
        self.cal = int(params.get("cal", 3 * self.spd))
        entries = list(params.get("members", DEFAULT_MEMBERS))
        names = [e if isinstance(e, str) else e.get("name", e["kind"]) for e in entries]
        gate = params.get("seasonal_gate", DEFAULT_SEASONAL_GATE)
        self.gate = None if gate is None or "seasonal" in names else float(gate)
        # Calibrate both paths until the daily cycle gate selects one.
        self._seasonal_shift = (
            SustainedShift(delta) if sustained and self.gate is not None else None
        )
        self.spec = EnsembleSpec(
            "ensemble",
            tuple(names),
            params.get("combine", "mean"),
            int(params.get("vote", 2)),
            bool(params.get("route", False)),
            bool(params.get("rules", True)),
            gate=self.gate,
        )
        self.info = SeriesInfo(
            params.get("metric_kind", "other"),
            self.spd,
            params.get("per_minute"),
            bool(params.get("zero_is_real", False)),
        )
        self.members: dict[str, Any] = {}
        self._down: dict[str, str] = {}
        todo = [(e, n) for e, n in zip(entries, names, strict=True) if n != "fixed"]
        if self.gate is not None:
            todo.append(("seasonal", "seasonal"))
        for e, n in todo:
            kind, p = PRESETS[e] if isinstance(e, str) else (e["kind"], e.get("params", {}))
            try:
                if n in _DOWN:
                    raise AwsRcfUnavailable(_DOWN[n])
                self.members[n] = create_model(kind, dict(p), interval, seed)
            except AwsRcfUnavailable as exc:
                self._member_down(n, str(exc))
        rc = self.cfg.rules
        # The absolute floor is applied by SustainedShift, before pipeline guards.
        self._shift_rules = replace(rc, tol_frac=0, tol_ratio=0) if delta else rc
        self._stride = stride_of(self.spd, rc.points)
        self._ring = _Ring(max((rc.points - 1) * self._stride + 1, self.spd))
        self._n = 0
        self._values: list[float] = []
        keys = {*names, "fixed", *(["seasonal"] if self.gate is not None else [])}
        self._raws: dict[str, list[float]] = {m: [] for m in keys}
        self._lo = self._hi = math.nan
        self._cals: dict[str, Any] = {}
        self._thr = (math.inf, math.inf)
        self._scale = 0.0
        self._excluded = False
        self._final = False
        self._seasonal_on = False

    def _member_down(self, name: str, reason: str) -> None:
        self._down[name] = reason
        self.members.pop(name, None)
        if _DOWN.get(name) != reason:
            _DOWN[name] = reason
            log.warning("ensemble member %s is off, the rest keep scoring: %s", name, reason)

    def close(self) -> None:
        for m in self.members.values():
            f = getattr(m, "close", None)
            if f:
                f()

    @property
    def training_samples_remaining(self) -> int:
        """Observations still needed for warm-up and calibration, before scoring starts."""
        return max(0, self.warmup + self.cal - self._n)

    def components(self) -> dict[str, int]:
        """1 for a member that takes part in the score, else 0 (down, left out for too few
        calibration scores, or the seasonal member of a series that is not periodic). The
        gated seasonal member is listed once the calibration is done."""
        on = {
            n: int(n not in self._down and (not self._final or n in self._cals))
            for n in self.spec.members
        }
        if self.gate is not None and self._final:
            on["seasonal"] = int(self._seasonal_on)
        elif self.gate is not None and "seasonal" in self._down:
            on["seasonal"] = 0
        if self._shift is not None:
            on["sustained_shift"] = int(math.isfinite(self._shift.limit) and not self._excluded)
        return on

    def _expected(self) -> float:
        vals = [self._ring.back(1 + j * self._stride) for j in range(self.cfg.rules.points)]
        vals = [v for v in vals if math.isfinite(v)]
        return float(np.median(vals)) if vals else math.nan

    def _finalize(self) -> None:
        raws = {m: np.array(r) for m, r in self._raws.items() if np.isfinite(r).any()}
        values = np.array(self._values)
        cal = (self.warmup, self.warmup + self.cal)
        self._cals = fit_calibrators(raws, cal, self.cfg)
        prepared = prepare_series(
            raws, values, self.info, cal, self.cfg, self.spec.rules, self.gate is not None
        )
        self._thr = unit_score([prepared], self.spec, cal, self.cfg).thresholds
        # NaN (too short or flat) is not periodic, same as the array path
        self._seasonal_on = (
            self.gate is not None and prepared.period >= self.gate and "seasonal" in self._cals
        )
        if self.gate is not None and not self._seasonal_on:
            self.members.pop("seasonal", None)  # no use for it any more
        self._final = True
        self._scale = series_scale(values, cal)
        self._excluded = is_excluded(values, self.info, cal, self.cfg.rules)
        if self._seasonal_on:
            self._shift = self._seasonal_shift
        self._seasonal_shift = None
        if self._shift is not None:
            self._shift.fit(self.cfg.min_cal)
        self._raws, self._values = {}, []  # calibration is done, nothing is kept

    def update(self, timestamp: float, value: float) -> ModelOutput | None:
        i = self._n
        self._n += 1
        slot = round(timestamp / self._interval)
        missing = 0 if self._last_slot is None else max(0, slot - self._last_slot - 1)
        self._last_slot = slot
        if missing:
            self._ring.skip(missing)
        seasonal_expected = math.nan
        raw = {}
        for name, m in list(self.members.items()):
            try:
                out = m.update(timestamp, value)
            except AwsRcfUnavailable as exc:  # the JVM died while running
                self._member_down(name, str(exc))
                out = None
            raw[name] = math.nan if out is None else out.score
            if name == "seasonal" and out is not None:
                seasonal_expected = out.expected
        shifted = None
        if self._shift is not None:
            offset = seasonal_expected if self._seasonal_on else 0.0
            shifted = self._shift.update(value, bool(missing), i >= self.warmup, offset)
            if self._seasonal_shift is not None:
                self._seasonal_shift.update(
                    value, bool(missing), i >= self.warmup, seasonal_expected
                )
        for name in self._down:
            raw.setdefault(name, math.nan)
        if i == self.warmup - 1:
            self._lo, self._hi = fixed_limits(np.array([*self._values, value]))
        raw["fixed"] = (
            math.nan
            if i < self.warmup or math.isnan(self._lo)
            else float(value < self._lo or value > self._hi)
        )
        if i < self.warmup + self.cal:
            self._ring.push(value)
            self._values.append(value)
            for m, v in raw.items():
                self._raws[m].append(v)
            if i == self.warmup + self.cal - 1:
                self._finalize()
            return None
        expected, yesterday = self._expected(), self._ring.back(self.spd)
        self._ring.push(value)
        result = self._score(raw, value, expected, yesterday)
        # A sustained change can only add a warning. Retain every higher score.
        if shifted is not None and result.tier == 0 and not self._excluded:
            direction = DIRECTION.get(self.info.kind, "both")
            if not suppressed(value, shifted, direction, self._scale, self._shift_rules):
                return ModelOutput(0.5, shifted, tier=1)
        return result

    def _score(
        self, raw: dict[str, float], value: float, expected: float, yesterday: float
    ) -> ModelOutput:
        if self.spec.route:
            how, vote, names = ROUTES.get(self.info.kind, ROUTES["other"])
        else:
            how, vote, names = self.spec.combine, self.spec.vote, self.spec.members
        xs = [self._cals[m].surprise(np.array([raw[m]])) for m in names if m in self._cals]
        if self._seasonal_on and "seasonal" in raw:
            xsea = self._cals["seasonal"].surprise(np.array([raw["seasonal"]]))
            x = float(with_seasonal(xs, xsea, "mean4")[0])
        else:
            x = float(combine(xs, how, vote)[0]) if xs else math.nan
        if self.spec.rules:
            if self._excluded:
                x = math.nan
            else:
                direction = DIRECTION.get(self.info.kind, "both")
                if math.isfinite(x) and suppressed(
                    value, expected, direction, self._scale, self.cfg.rules
                ):
                    x = 0.0
                if (
                    self.info.kind == "request"
                    and self.info.zero_is_real
                    and zero_drop_now(value, yesterday)
                ):
                    x = FORCED
        ai, human = self._thr
        return ModelOutput(
            score01(x, ai, human),
            expected if math.isfinite(expected) else value,
            tier=tier_of(x, ai, human),
        )


def _factory(params: dict[str, Any], interval: float, seed: int) -> EnsembleModel:
    check_params(
        "ensemble",
        params,
        {
            "members",
            "combine",
            "vote",
            "route",
            "metric_kind",
            "rules",
            "warmup",
            "cal",
            "budget_ai",
            "budget_human",
            "seasonal_gate",
            "per_minute",
            "zero_is_real",
            "sustained_shift",
            "sustained_min_delta",
            "flat_rise_delta",
        },
    )
    return EnsembleModel(params, interval, seed)


register_model("ensemble", _factory)
