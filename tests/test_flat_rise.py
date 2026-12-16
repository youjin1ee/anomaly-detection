"""Fast warnings must stay opt-in, causal, and subject to the existing guards."""

import math

import pytest

from anomaly_detection.config import DetectorConfig
from anomaly_detection.ensemble.sustained import SustainedShift
from anomaly_detection.runner import build_pipeline

BASE = 10000
OPTIONS = dict(
    kind="ensemble",
    metric_kind="resource",
    members=["fixed"],
    warmup=80,
    cal=150,
    seasonal_gate=None,
    sustained_shift=True,
    sustained_min_delta=10,
    flat_rise_delta=100,
)


def series(*, change=None, gap=None, options=None, **guards):
    cfg = DetectorConfig(
        name="capacity",
        query="gauge",
        model=options or OPTIONS,
        direction="above",
        confirm_samples=2,
        **guards,
    )
    pipe = build_pipeline(cfg, (), 60)
    for i in range(230):
        value = BASE + int(i == change)
        assert pipe.update((i - int(gap is not None and i < gap)) * 60, value) is None
    return pipe


def read(pipe, offsets):
    return [pipe.update(t * 60, BASE + v) for t, v in enumerate(offsets, 230)]


def test_flat_rise_is_a_warning_on_the_second_independent_point():
    pipe = series()
    a, b, recovered = read(pipe, [105, 108, 0])
    assert a.instant_tier == 1 and a.tier == 0
    assert (b.tier, b.score, b.expected, b.value) == (1, 0.5, BASE, BASE + 108)
    assert recovered.tier == 0
    assert all(r.tier == 0 for r in read(series(), [150, 0, 0, 150, 0]))
    # The short fixture needs a budget that actually produces critical scores.
    critical = {**OPTIONS, "budget_ai": 10, "budget_human": 10}
    baseline = {k: v for k, v in critical.items() if k != "flat_rise_delta"}
    for options in (baseline, critical):
        assert [r.tier for r in read(series(options=options), [6000, 6000, 0])] == [0, 2, 0]


def test_flat_rise_respects_boundary_default_and_external_guards():
    normal = {k: v for k, v in OPTIONS.items() if k != "flat_rise_delta"}
    for pipe, delta in [
        (series(), 100),
        (series(), -150),
        (series(options=normal), 150),
        (series(tolerance={"amount": 200}), 150),
        (series(tolerance={"ratio": 0.02}), 150),
    ]:
        assert [r.tier for r in read(pipe, [delta, delta, 0])] == [0, 0, 0]
    # Ordinary, small but persistent increases still reach the median warning.
    assert [r.tier for r in read(series(), [25] * 6)] == [0, 0, 0, 0, 0, 1]


@pytest.mark.parametrize("point", [1, 79, 80, 100, 228])
def test_variance_or_gaps_in_training_disable_the_fast_path(point):
    for variant in (series(change=point), series(gap=point)):
        out = read(variant, [130] * 6)
        assert [r.tier for r in out[:2]] == [0, 0]


def test_gap_and_repeat_cannot_be_used_to_confirm():
    pipe = series()
    assert pipe.update(230 * 60, BASE + 140).tier == 0
    assert pipe.update(230 * 60, BASE + 160) is None
    assert pipe.update(232 * 60, BASE + 140).tier == 0
    assert pipe.update(233 * 60, BASE + 140).tier == 0
    for i in range(234, 305):
        pipe.update(i * 60, BASE)
    assert pipe.update(305 * 60, BASE + 150).tier == 0
    assert pipe.update(306 * 60, BASE + 140).tier == 1


def test_moving_reference_and_short_calibration_cannot_activate_the_fast_path():
    drift = series()
    out = read(drift, [2] * 80 + [140, 140])
    assert out[-1].tier == 0
    gate = SustainedShift(10, 100)
    for _ in range(80):
        gate.update(BASE, False, True)
    gate.fit(100)
    assert gate.update(BASE + 150, False, False) is None


def test_confirm_must_be_configured():
    with pytest.raises(ValueError, match="confirm_samples"):
        DetectorConfig(name="capacity", query="gauge", model=OPTIONS)


@pytest.mark.parametrize(
    "delta", [False, True, None, "3", 0, -3, 1, 10, math.inf, math.nan, 10**500]
)
def test_step_must_exceed_the_sustained_floor(delta):
    with pytest.raises(ValueError, match="flat_rise_delta"):
        series(options={**OPTIONS, "flat_rise_delta": delta})


def test_step_without_absolute_floor_rejected():
    with pytest.raises(ValueError, match="sustained_min_delta"):
        series(options={k: v for k, v in OPTIONS.items() if k != "sustained_min_delta"})
