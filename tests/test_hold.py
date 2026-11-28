import math

import numpy as np
import pytest

from anomaly_detection.harness.nab_runner import NAB_ALL_MODELS, model_params
from anomaly_detection.harness.runner import parse_model
from anomaly_detection.models import create_model
from anomaly_detection.models.hold import HoldGate


def drive(gate: HoldGate, scores, step: float = 60.0):
    """Held flags of a score sequence, the way a model uses the gate."""
    out = []
    for i, s in enumerate(scores):
        t = i * step
        held = s >= gate.limit(t)
        gate.observe(t, s, held)
        out.append(held)
    return out


def quiet(n: int = 500, seed: int = 0) -> list[float]:
    """Normal scores; the last 20 are low so that no run of held samples is open at the end."""
    x = list(np.random.default_rng(seed).uniform(0.0, 0.3, n))
    return x[:-20] + [0.05] * 20


def test_no_holding_before_the_reference_is_filled():
    gate = HoldGate(60.0)
    assert not any(drive(gate, [0.99] * 50))


def test_holds_a_clear_anomaly_and_not_the_normal_range():
    gate = HoldGate(60.0)
    held = drive(gate, quiet() + [0.9] * 20 + quiet(100, 1))
    assert sum(held[:500]) <= 10  # about 1 percent of normal samples is at the quantile
    assert all(held[500:520])
    assert sum(held[520:]) <= 3  # the 99th percentile of normal data holds about 1 percent


def test_a_lasting_run_is_accepted_and_learning_resumes():
    gate = HoldGate(60.0, max_hold=600.0)  # 10 samples
    held = drive(gate, quiet() + [0.9] * 60)[500:]
    assert all(held[:10]) and not any(held[11:])
    assert gate.accepted


def test_acceptance_ends_after_the_release_time_and_a_new_run_is_held_again():
    gate = HoldGate(60.0, max_hold=600.0, release=300.0)
    held = drive(gate, quiet() + [0.9] * 30 + quiet(10, 2) + [0.9] * 5)
    assert not gate.accepted
    assert all(held[-5:])


def test_a_short_gap_does_not_restart_the_budget():
    gate = HoldGate(60.0, max_hold=600.0, release=300.0)
    held = drive(gate, quiet() + ([0.9] * 4 + [0.1]) * 6)[500:]  # one quiet sample, not five
    assert not held[-1] or not held[-2]
    assert held.count(True) < 30  # the run ran out of budget although it never fully ended


def test_missing_scores_are_ignored():
    gate = HoldGate(60.0)
    gate.observe(0.0, math.nan, False)
    assert gate.limit(0.0) == math.inf


def test_rejects_bad_parameters():
    with pytest.raises(ValueError, match="hold_quantile"):
        HoldGate(60.0, quantile=1.0)


def level_shift(n: int = 3000):
    rng = np.random.default_rng(3)
    x = 10 + 2 * np.sin(2 * np.pi * np.arange(n) / 144) + rng.normal(0, 0.2, n)
    x[2000:2100] += 15.0  # 100 samples at 5 minutes: well inside the default 6 hours
    return x


@pytest.mark.parametrize("kind", ["rcf", "seasonal"])
def test_models_keep_reporting_a_failure_that_repeats(kind):
    x = level_shift()
    x[2400:2500] += 15.0
    params = {"seasonality": ["daily"]} if kind == "seasonal" else {"sample_size": 256}
    peak = {}
    for hold in (False, True):
        m = create_model(kind, {**params, "hold": hold}, 300.0, seed=1)
        outs = [m.update(300.0 * i, float(v)) for i, v in enumerate(x)]
        peak[hold] = max(o.score for o in outs[2400:2500] if o is not None)
    assert peak[True] >= peak[False]
    assert peak[True] > 0.5


def test_model_without_the_option_is_unchanged_by_its_existence():
    x = level_shift(1500)
    a = create_model("rcf", {"sample_size": 256}, 300.0, seed=1)
    b = create_model("rcf", {"sample_size": 256, "hold": False}, 300.0, seed=1)
    for i, v in enumerate(x):
        oa, ob = a.update(300.0 * i, float(v)), b.update(300.0 * i, float(v))
        assert (oa is None) == (ob is None)
        if oa is not None:
            assert oa.score == ob.score


def test_names_and_parameters_of_the_hold_variants():
    assert "awsrcf-nab+hold" in NAB_ALL_MODELS
    p = model_params("subpca+hold", 300.0, 4000)
    assert p == {"hold": True}
    assert model_params("rcf+hold", 300.0, 4000)["hold"] is True
    spec = parse_model("awsrcf-nab+hold")
    assert spec.kind == "awsrcf" and spec.params["hold"] is True and spec.params["mode"] == "rcf"
    assert parse_model("subpca").kind == "subpca"


def test_awsrcf_hold_needs_mode_rcf():
    with pytest.raises(ValueError, match="mode rcf"):
        create_model("awsrcf", {"mode": "caster", "hold": True}, 60.0)
