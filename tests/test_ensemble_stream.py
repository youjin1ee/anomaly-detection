import math

import numpy as np

from anomaly_detection.ensemble.alerts import fast_alert_spans
from anomaly_detection.ensemble.core import (
    EnsembleConfig,
    EnsembleSpec,
    prepare_series,
    score01,
    tier_of,
    unit_score,
)
from anomaly_detection.ensemble.rules import (
    SeriesInfo,
)
from anomaly_detection.harness.ensemble_eval import case_counts
from anomaly_detection.harness.metrics import AlertRule, evaluate_case
from anomaly_detection.models import create_model
from anomaly_detection.models.ensemble import fixed_limits


def test_case_counts_equal_evaluate_case():
    rng = np.random.default_rng(5)
    s = rng.random(400)
    rule = AlertRule(0.8, 3, 10, 5)
    events = [(50, 70), (200, 230)]
    ref = evaluate_case(s, tuple(events), 100, 60, rule)
    fires = [f for _, f, _ in fast_alert_spans(s, rule, 100)]
    det, matched, fa, delays = case_counts(fires, [(50, 70), (200, 230)], 60.0, rule)
    assert fires == ref.fires
    assert (det, matched, fa) == (ref.detected, ref.matched_alerts, ref.false_alarms)
    assert delays == ref.delays


def test_streaming_model_equals_the_array_path():
    spd, warm, cal_n = 48, 96, 144
    rng = np.random.default_rng(7)
    t = np.arange(spd * 10)
    v = 20 + 5 * np.sin(2 * np.pi * t / spd) + rng.normal(0, 0.4, len(t))
    v[400:410] += 12.0
    params = {
        "members": ["subpca", "seasonal", "fixed"],
        "combine": "max",
        "warmup": warm,
        "cal": cal_n,
        "metric_kind": "latency",
        "rules": True,
    }
    interval = 86400.0 / spd
    model = create_model("ensemble", params, interval)
    outs = [model.update(float(i) * interval, float(x)) for i, x in enumerate(v)]
    assert all(o is None for o in outs[: warm + cal_n])
    assert all(o is not None for o in outs[warm + cal_n :])

    raws = {}
    for name in ("subpca", "seasonal"):
        m = create_model(name, {}, interval)
        raws[name] = np.array(
            [
                math.nan if (o := m.update(float(i) * interval, float(x))) is None else o.score
                for i, x in enumerate(v)
            ]
        )
    lo, hi = fixed_limits(v[:warm])
    fixed = np.where((v < lo) | (v > hi), 1.0, 0.0)
    fixed[:warm] = np.nan
    raws["fixed"] = fixed
    cfg = EnsembleConfig()
    cal = (warm, warm + cal_n)
    prep = [prepare_series(raws, v, SeriesInfo("latency", spd), cal, cfg)]
    spec = EnsembleSpec("e", ("subpca", "seasonal", "fixed"), rules=True)
    sc = unit_score(prep, spec, cal, cfg)
    expected = [score01(x, *sc.thresholds) for x in sc.x[warm + cal_n :]]
    got = [o.score for o in outs[warm + cal_n :]]
    assert np.allclose(got, expected, atol=1e-9)
    assert [o.tier for o in outs[warm + cal_n :]] == [
        tier_of(x, *sc.thresholds) for x in sc.x[warm + cal_n :]
    ]
    assert max(got[400 - warm - cal_n :][:15]) > 0  # the injected rise is visible


def _gated_case(periodic: bool):
    spd, warm, cal_n = 48, 96, 144
    rng = np.random.default_rng(11 if periodic else 12)
    t = np.arange(spd * 9)
    base = 5 * np.sin(2 * np.pi * t / spd) if periodic else 0.0
    v = 20 + base + rng.normal(0, 0.4, len(t))
    v[330:340] -= 9.0
    return spd, warm, cal_n, v


def _array_path(v, spd, warm, cal_n, gate):
    interval = 86400.0 / spd
    names = ("subpca", "fixed")
    raws = {}
    for name in ("subpca", "seasonal"):
        m = create_model(name, {}, interval)
        raws[name] = np.array(
            [
                math.nan if (o := m.update(float(i) * interval, float(x))) is None else o.score
                for i, x in enumerate(v)
            ]
        )
    lo, hi = fixed_limits(v[:warm])
    fixed = np.where((v < lo) | (v > hi), 1.0, 0.0)
    fixed[:warm] = np.nan
    raws["fixed"] = fixed
    cfg = EnsembleConfig()
    cal = (warm, warm + cal_n)
    prep = [prepare_series(raws, v, SeriesInfo("other", spd), cal, cfg, True, True)]
    spec = EnsembleSpec("e", names, "mean", rules=True, gate=gate)
    return prep[0].period, unit_score(prep, spec, cal, cfg), cal


def test_streaming_seasonal_gate_equals_the_array_path():
    seen = {}
    for periodic in (True, False):
        spd, warm, cal_n, v = _gated_case(periodic)
        interval = 86400.0 / spd
        params = {"members": ["subpca", "fixed"], "warmup": warm, "cal": cal_n}
        model = create_model("ensemble", params, interval)  # seasonal_gate defaults to 0.5
        outs = [model.update(float(i) * interval, float(x)) for i, x in enumerate(v)]
        period, sc, cal = _array_path(v, spd, warm, cal_n, 0.5)
        seen[periodic] = period >= 0.5
        got = [o.score for o in outs[cal[1] :]]
        assert np.allclose(got, [score01(x, *sc.thresholds) for x in sc.x[cal[1] :]], atol=1e-9)
        assert [o.tier for o in outs[cal[1] :]] == [
            tier_of(x, *sc.thresholds) for x in sc.x[cal[1] :]
        ]
        assert model.components()["seasonal"] == int(period >= 0.5)
        assert ("seasonal" in model.members) == (period >= 0.5)  # dropped when not periodic
    assert seen == {True: True, False: False}  # the two series cover both branches


def test_default_ensemble_without_jvm_keeps_running_and_says_so(monkeypatch, caplog):
    from anomaly_detection.models import awsrcf
    from anomaly_detection.models import ensemble as ens

    monkeypatch.delenv("ANOMALY_AWSRCF_HOME", raising=False)
    monkeypatch.setattr(ens, "_DOWN", {})
    monkeypatch.setattr(awsrcf, "_bridge", None)  # a bridge another test started would work
    spd, warm, cal_n, v = _gated_case(True)
    interval = 86400.0 / spd
    with caplog.at_level("WARNING"):
        model = create_model("ensemble", {"warmup": warm, "cal": cal_n}, interval)
    assert "awsrcf-nab is off" in caplog.text
    outs = [model.update(float(i) * interval, float(x)) for i, x in enumerate(v)]
    assert outs[-1] is not None
    comps = model.components()
    assert comps["awsrcf-nab"] == 0 and comps["fixed"] == 1
    assert comps["seasonal"] == 1
    # a second series in the same process does not warn again
    caplog.clear()
    create_model("ensemble", {"warmup": warm, "cal": cal_n}, interval)
    assert "awsrcf-nab is off" not in caplog.text


def test_fixed_limits_are_ratios_of_the_warmup_extremes():
    lo, hi = fixed_limits(np.array([0.333, 2.0, 6.233]))
    assert (lo, hi) == (0.5 * 0.333, 1.5 * 6.233)  # 0.1665, 9.3495; lower stays positive


def test_runner_fixed_thresholds_are_the_ensemble_limits():
    from anomaly_detection.harness.runner import fixed_thresholds

    train = np.array([0.4, np.nan, 3.0, 6.2])
    lo, hi = fixed_limits(train[np.isfinite(train)])
    assert fixed_thresholds(train, "both") == {"lower": lo, "upper": hi}
    assert fixed_thresholds(train, "below") == {"lower": lo}
    assert fixed_thresholds(train, "above") == {"upper": hi}


def test_fixed_member_fires_on_a_drop_in_a_wide_swing_series():
    spd = 48
    interval = 86400.0 / spd
    t = np.arange(spd * 8)
    v = 3.5 + 3.0 * np.sin(2 * np.pi * t / spd)  # 0.5 .. 6.5, like a request rate
    v[300] = 0.03 * v[300 - spd]
    params = {"members": ["fixed"], "combine": "max", "rules": False, "seasonal_gate": None}
    model = create_model("ensemble", params, interval)
    outs = [model.update(float(i) * interval, float(x)) for i, x in enumerate(v)]
    assert model._lo > 0
    assert outs[300].tier > 0 and outs[299].tier == 0
