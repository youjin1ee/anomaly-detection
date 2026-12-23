import numpy as np
import pytest

from anomaly_detection.harness import public_bench
from anomaly_detection.harness.public_bench import replay, summarize_dataset, unit_counts
from anomaly_detection.models import create_model, ensemble
from anomaly_detection.pipeline import SeriesPipeline


def test_shared_members_give_the_same_tiers_as_a_model_of_its_own():
    rng = np.random.default_rng(0)
    values = 100 + 10 * np.sin(np.arange(1500) * 2 * np.pi / 96) + rng.normal(0, 1, 1500)
    values[1200:1215] = 300
    ts = np.arange(1500) * 900.0
    methods = ("subpca", "subpca+no-rules", "seasonal", "fixed", "rcf")
    shared = replay(methods, ts, values, 900.0, 0)
    # the 1024 sample forest of rrcf is not full in the 480 samples of warm-up and calibration
    assert shared["fixed"]["calibrated"] and not shared["rcf"]["calibrated"]
    for m in methods[:-1]:
        alone = create_model(
            "ensemble",
            {"members": [m.split("+")[0]], "seasonal_gate": None, "rules": "+" not in m},
            900.0,
            0,
        )
        pipe = SeriesPipeline(alone, direction="both")
        tiers = [pipe.update(t, v) for t, v in zip(ts, values, strict=True)]
        assert shared[m]["tier"].tolist() == [-1 if r is None else r.tier for r in tiers], m
    assert shared["fixed"]["tier"][1200:1215].max() == 2


def test_unit_counts_merges_series_and_stages():
    a, b = np.zeros(60, np.int8), np.zeros(60, np.int8)
    a[10:13] = 1  # one warning alert inside the event
    b[40:43] = 2  # one critical alert outside it
    events = [(10, 14)]
    assert unit_counts([a, b], events, 1)[:4] == (1, 1, 2, 1)
    assert unit_counts([a, b], events, 2)[:4] == (1, 0, 1, 1)


def test_summary_pairs_the_bootstrap_with_the_ensemble():
    hit, miss = np.zeros(60, np.int8), np.zeros(60, np.int8)
    hit[10:13] = 2
    unit = {"events": [(10, 14)], "days": 1.0, "interval": 60.0}
    unit["tiers"] = {"ensemble": [hit], "fixed": [miss]}
    out = summarize_dataset([[unit] * 6], ["ensemble", "fixed"], boot=20)
    assert out["ensemble"]["warning"]["f1_ci"] == [1.0, 1.0]
    assert out["fixed"]["warning"]["ensemble_minus_ci"] == [1.0, 1.0]


def test_cost_refuses_a_method_whose_member_is_off(monkeypatch):
    monkeypatch.setitem(ensemble._DOWN, "awsrcf-nab", "no JVM")
    monkeypatch.setattr(public_bench, "training_samples", lambda interval: 60)
    monkeypatch.setattr(public_bench, "_rss_with_children", lambda: 0.0)  # reads Linux /proc
    with pytest.raises(RuntimeError, match="members unavailable"):
        public_bench._cost(("awsrcf-nab", np.arange(100.0), 1))
