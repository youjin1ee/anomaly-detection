import math

import numpy as np
import pytest

from anomaly_detection.ensemble.sustained import RECENT, REFERENCE, SustainedShift
from anomaly_detection.harness.sustained_eval import CONTROL, HISTORY, Event, measure, scenario
from anomaly_detection.models import create_model
from anomaly_detection.models.ensemble import _Ring
from anomaly_detection.pipeline import SeriesPipeline


def constant_pipe(**overrides):
    model = create_model(
        "ensemble",
        {
            "members": ["fixed"],
            "warmup": 80,
            "cal": 150,
            "seasonal_gate": None,
            "sustained_shift": True,
            **overrides,
        },
        60,
    )
    pipe = SeriesPipeline(model)
    for i in range(230):
        assert pipe.update(i * 60.0, 100.0) is None
    return pipe


def test_shift_requires_consistent_material_change_and_immediate_recovery():
    # A short calibration with normal budgets cannot reach the human stage.
    pipe = constant_pipe(budget_ai=10, budget_human=10)
    assert pipe.components()["sustained_shift"] == 1
    changes = [111, 100] + [104] * 12 + [110] * 9 + [100, 180]
    results = [pipe.update(t * 60, value) for t, value in enumerate(changes, 230)]
    assert all(r.tier == 0 for r in results[:14])
    assert results[-3].tier == 1 and results[-3].score == 0.5
    assert results[-3].expected == 100
    assert results[-2].tier == 0
    assert results[-1].tier == 2  # retain the higher stage


def test_shift_obeys_metric_kind_and_sparse_request_rules():
    for params in [
        {"metric_kind": "latency"},
        {"metric_kind": "error"},
        {"metric_kind": "request", "per_minute": 0.01},
        {"sustained_shift": False},
    ]:
        pipe = constant_pipe(**params)
        assert all(pipe.update(t * 60, 90).tier == 0 for t in range(230, 246))
    pipe = constant_pipe(metric_kind="resource")
    assert any(pipe.update(t * 60, 90).tier == 1 for t in range(230, 246))
    with pytest.raises(ValueError, match="boolean"):
        constant_pipe(sustained_shift="false")


def test_clock_gap_breaks_shift_support_but_keeps_memory_bounded():
    pipe = constant_pipe()
    for t in range(230, 234):
        assert pipe.update(t * 60, 110).tier == 0
    for t in range(235, 260):
        assert pipe.update(t * 60, 110).tier == 0
    shift = pipe._model._shift
    assert shift._cal is None
    for _ in range(10_000):
        shift.update(100.0, gap=False, calibrating=False)
    assert len(shift._window) == REFERENCE + RECENT
    assert pipe._model._values == [] and pipe._model._raws == {}


def test_insufficient_contiguous_calibration_disables_shift():
    shift = SustainedShift()
    for i in range(1200):
        shift.update(100, gap=i % 50 == 0, calibrating=True)
    shift.fit(min_cal=100)
    assert math.isinf(shift.limit)
    assert all(shift.update(120, gap=False, calibrating=False) is None for _ in range(500))


def test_slot_residuals_remove_a_rising_phase_and_recover_the_level():
    shift = SustainedShift()
    for i in range(250):
        assert shift.update(100 + i, False, True, offset=100 + i) is None
    shift.fit(min_cal=100)
    assert shift.limit == 0
    for i in range(250, 260):
        assert shift.update(100 + i, False, False, offset=100 + i) is None
    for i in range(260, 269):
        level = shift.update(110 + i, False, False, offset=100 + i)
    assert level == 368
    assert shift.update(380, False, False, offset=math.nan) is None
    assert shift.update(380, False, False, offset=370) is None


def test_periodic_ensemble_selects_the_residual_window():
    model = create_model("ensemble", {"members": ["fixed"], "sustained_shift": True}, interval=1800)
    residual = model._seasonal_shift
    for i in range(240):
        model.update(i * 1800, 100 + 20 * math.sin(2 * math.pi * i / 48))
    assert model.components()["seasonal"] == 1
    assert model._shift is residual and model._seasonal_shift is None
    assert model._shift._cal is None


def test_skipped_slots_do_not_move_yesterday_to_a_nearby_sample():
    ring = _Ring(5)
    for i in range(4):
        ring.push(i)
    ring.skip(2)
    assert math.isnan(ring.back(1)) and math.isnan(ring.back(2))
    assert ring.back(5) == 1 and ring.back(3) == 3
    ring.skip(10**8)
    assert math.isnan(ring.back(5)) and math.isnan(ring.back(1))


def test_real_zero_uses_the_same_clock_slot_one_day_earlier():
    # A constant 100 history makes any zero trip the fixed member too.
    # A warm-up minimum of 0 disables that member's lower bound.
    model = create_model(
        "ensemble",
        {
            "members": ["fixed"],
            "seasonal_gate": None,
            "metric_kind": "request",
            "zero_is_real": True,
        },
        interval=1800,
    )
    for i in range(240):
        if i != 193:
            model.update(i * 1800, 0 if i == 0 else 100)
    assert model.update(240 * 1800, 100) is None
    assert model.update(241 * 1800, 0).tier == 0  # slot 193 missing
    assert model.update(242 * 1800, 0).tier == 2  # slot 194 positive


def test_scenarios_are_seeded_and_only_new_in_event_firings_count():
    values, events = scenario(1, "steady")
    assert np.array_equal(values, scenario(1, "steady")[0])
    assert min(e.start for e in events) >= CONTROL
    assert max(e.stop for e in events) <= len(values) - HISTORY
    tiers = np.zeros(CONTROL + 150)
    tiers[20] = 2
    tiers[40:42] = 1
    tiers[CONTROL + 9 : CONTROL + 11] = 2
    tiers[CONTROL + 54 : CONTROL + 56] = 1
    events = [Event("short", CONTROL + 9, CONTROL + 11), Event("weak", CONTROL + 50, CONTROL + 55)]
    result = measure(tiers, events, stage=1, confirm=2)
    assert result["control"] == 1
    assert result["outside"] == 1
    assert result["delays"]["short"] == [1]
    assert result["delays"]["weak"] == [None]


def pulsed_baseline():
    """Six-sample bursts can dominate the median but never fill a 12-sample run."""
    detector = SustainedShift()
    for i in range(1000):
        value = 130 if i % 90 < 6 else 100
        detector.update(value, False, True)
    detector.fit(min_cal=100)
    assert detector.limit == 30
    return detector


@pytest.mark.parametrize("delta", [8, -8])
def test_persistent_displacement_below_the_usual_pulse_limit(delta):
    detector = pulsed_baseline()
    assert all(detector.update(100, False, False) is None for _ in range(70))
    assert all(detector.update(100 + delta, False, False) is None for _ in range(11))
    assert detector.update(100 + delta, False, False) == 100
    assert detector.update(100, False, False) is None


def test_a_gap_or_a_return_cancels_persistent_support():
    detector = pulsed_baseline()
    for _ in range(70):
        detector.update(100, False, False)
    for i in range(20):
        assert detector.update(108 if i != 9 else 100, False, False) is None
    assert all(detector.update(108, i == 0, False) is None for i in range(24))


def test_persistent_check_requires_more_separation_than_during_calibration():
    detector = SustainedShift()
    for i in range(1100):
        # Learn both short bursts and small, persistent shifts.
        value = 140 if i % 160 < 6 else 109 if 65 <= i % 160 < 83 else 100
        detector.update(value, False, True)
    detector.fit(min_cal=100)
    for _ in range(75):
        detector.update(100, False, False)
    assert all(detector.update(109, False, False) is None for _ in range(15))
    assert all(detector.update(110, False, False) is None for _ in range(11))
    assert detector.update(110, False, False) == 100


def test_absolute_band_is_specific_to_sustained_warnings():
    default = constant_pipe(budget_ai=10, budget_human=10)
    custom = constant_pipe(sustained_min_delta=1, budget_ai=10, budget_human=10)
    changes = [101] * 11 + [103] + [100] * 9 + [102] * 9 + [100, 180]
    regular = [default.update(i * 60, v).tier for i, v in enumerate(changes, 230)]
    tiers = [custom.update(i * 60, v).tier for i, v in enumerate(changes, 230)]
    assert regular == [0] * (len(changes) - 1) + [2]
    assert tiers == [0] * 25 + [1] * 5 + [0, 2]


@pytest.mark.parametrize("delta", [False, True, None, "1", 0, -1, math.nan, math.inf, 10**500])
def test_absolute_threshold_must_be_explicitly_enabled_and_finite(delta):
    with pytest.raises(ValueError, match="sustained_min_delta"):
        constant_pipe(sustained_min_delta=delta)


def test_absolute_threshold_needs_shift_and_preserves_external_guards():
    with pytest.raises(ValueError, match="sustained_shift"):
        constant_pipe(sustained_shift=False, sustained_min_delta=2)
    latency = constant_pipe(metric_kind="latency", sustained_min_delta=1)
    sparse = constant_pipe(metric_kind="request", per_minute=0.01, sustained_min_delta=1)
    for t in range(230, 250):
        assert latency.update(t * 60, 97).tier == 0
        assert sparse.update(t * 60, 103).tier == 0
    pipe = SeriesPipeline(constant_pipe(sustained_min_delta=1)._model, tolerance_amount=3)
    assert all(pipe.update(t * 60, 102).tier == 0 for t in range(230, 250))


def test_absolute_band_still_requires_persistence_in_both_windows():
    detector = SustainedShift(min_delta=2)
    for i in range(1000):
        detector.update(130 if i % 90 < 6 else 100, False, True)
    detector.fit(min_cal=100)
    for _ in range(70):
        detector.update(100, False, False)
    assert all(detector.update(102, False, False) is None for _ in range(14))
    assert all(detector.update(103, False, False) is None for _ in range(11))
    assert detector.update(103, False, False) == 100
    assert detector.update(101, False, False) is None
