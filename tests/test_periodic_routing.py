import math

import numpy as np
import pytest

from anomaly_detection.ensemble.combine import with_seasonal
from anomaly_detection.ensemble.core import (
    EnsembleConfig,
    EnsembleSpec,
    PreparedSeries,
    prepare_series,
    series_surprise,
)
from anomaly_detection.ensemble.periodicity import daily_strength
from anomaly_detection.ensemble.rules import SeriesInfo


def _daily(spd=288, days=5, noise=3.0, seed=0):
    t = np.arange(spd * days)
    rng = np.random.default_rng(seed)
    return 10 + 5 * np.sin(2 * np.pi * t / spd) + rng.normal(0, noise, len(t))


def test_daily_strength_separates_cycle_from_noise_and_trend():
    spd = 288
    rng = np.random.default_rng(1)
    assert daily_strength(_daily(), spd) > 0.7
    assert daily_strength(rng.normal(0, 1, spd * 5), spd) < 0.3
    # a rising level is not a daily cycle once the level is removed
    assert daily_strength(np.linspace(0, 100, spd * 5) + rng.normal(0, 1, spd * 5), spd) < 0.3


def test_daily_strength_survives_gaps_and_gives_nan_when_untrustworthy():
    spd = 288
    v = _daily()
    v[::3] = np.nan
    assert daily_strength(v, spd) > 0.6
    assert math.isnan(daily_strength(_daily(days=1), spd))  # under two days
    assert math.isnan(daily_strength(np.full(spd * 4, 7.0), spd))  # flat
    assert math.isnan(daily_strength(np.full(spd * 4, np.nan), spd))
    assert math.isnan(daily_strength(_daily(), spd, end=spd))  # only the data before `end`


def test_with_seasonal_modes():
    a, s = np.array([2.0, 2.0]), np.array([6.0, np.nan])
    assert with_seasonal([a, a], s, "mean4").tolist() == pytest.approx([10 / 3, 2.0])
    assert with_seasonal([a, a], s, "w3")[0] == pytest.approx(4.4)
    assert with_seasonal([a, a], s, "only") is s


def _prepared(period):
    n = 10
    x = {"fixed": np.full(n, 1.0), "subpca": np.full(n, 3.0), "seasonal": np.full(n, 8.0)}
    return PreparedSeries(x, x, np.zeros(n), SeriesInfo(), None, period)


def test_gate_routes_only_periodic_series():
    spec = EnsembleSpec("g", ("fixed", "subpca"), "mean", gate=0.5)
    assert series_surprise(_prepared(0.8), spec)[0][0] == pytest.approx(4.0)
    assert series_surprise(_prepared(0.3), spec)[0][0] == pytest.approx(2.0)
    assert series_surprise(_prepared(math.nan), spec)[0][0] == pytest.approx(2.0)
    only = EnsembleSpec("g", ("fixed", "subpca"), "mean", gate=0.5, gate_mode="only")
    assert series_surprise(_prepared(0.8), only)[0][0] == 8.0


def test_prepare_series_measures_period_before_the_evaluation_window():
    spd = 96
    v = _daily(spd, 6)
    raws = {"fixed": np.random.default_rng(2).random(len(v))}
    cfg = EnsembleConfig(min_cal=10)
    p = prepare_series(raws, v, SeriesInfo("other", spd), (spd, 3 * spd), cfg, True, True)
    assert p.period > 0.6
    assert math.isnan(prepare_series(raws, v, SeriesInfo("other", spd), (0, 3 * spd), cfg).period)
