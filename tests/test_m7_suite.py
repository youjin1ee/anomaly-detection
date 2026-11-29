import numpy as np

from anomaly_detection.ensemble.core import EnsembleConfig
from anomaly_detection.ensemble.rules import SeriesInfo
from anomaly_detection.harness.ensemble_cli import HOLD_SUFFIX, evaluate_m7, final_specs
from anomaly_detection.harness.ensemble_data import Unit, UnitSeries, hold_view
from anomaly_detection.harness.ensemble_eval import Aggregator

MODELS = ("fixed", "seasonal", "subpca", "awsrcf-nab", "awsrcf")


def test_final_specs_have_no_gate_with_vote():
    specs = final_specs()
    assert len(specs) == 21 and len({s.name for s in specs}) == 21
    assert all(s.gate is None or s.combine == "mean" for s in specs)
    assert all(s.rules for s in specs)
    mean3 = next(s for s in specs if s.name == "nab/none/mean")
    assert mean3.members == ("awsrcf-nab", "subpca", "fixed") and mean3.gate is None
    assert next(s for s in specs if s.name == "both/all/vote2").members[-1] == "seasonal"


def _unit(models, hold=(), n=1500, seed=0, ds="lab"):
    rng = np.random.default_rng(seed)
    raws = {m: rng.random(n) * 0.5 for m in (*models, *(h + "+hold" for h in hold))}
    for r in raws.values():
        r[1200:1220] = 0.99  # one event every model sees
    info = SeriesInfo("other", 100)
    return Unit(ds, f"u{seed}", 1.0, [UnitSeries(rng.random(n), info, raws)], (100, 600),
                [(1200, 1220)])


def test_hold_view_renames_guarded_scores_or_gives_none():
    u = _unit(MODELS, hold=("awsrcf-nab", "subpca", "seasonal"))
    v = hold_view(u)
    raws = v.series[0].raws
    assert not any(k.endswith("+hold") for k in raws)
    assert np.array_equal(raws["subpca"], u.series[0].raws["subpca+hold"])
    assert np.array_equal(raws["fixed"], u.series[0].raws["fixed"])
    assert hold_view(_unit(MODELS, hold=("subpca",))) is None


def test_evaluate_m7_skips_specs_without_models_and_fills_the_alt_dataset():
    cfg = EnsembleConfig(cal_days=1.0)
    agg = Aggregator(keep_units=True)
    full = [_unit(MODELS, ("awsrcf-nab", "subpca", "seasonal"), seed=i, ds="d") for i in range(2)]
    nocaster = [_unit(MODELS[:4], seed=5, ds="d")]
    evaluate_m7([*full, *nocaster], cfg, agg, alt="dB", alt_hold=True, hold_base=False)
    r = agg.results()
    assert r["d"]["cast/none/mean"]["ai"]["units"] == 2  # the unit without caster is skipped
    assert r["d"]["nab/none/mean"]["ai"]["units"] == 3
    assert not any(k.endswith(HOLD_SUFFIX) for k in r["d"])  # no guarded runs in the base
    assert len(r["dB"]) == 21 + 4 + 21 and r["dB"]["both/g0.5/mean|hold"]["ai"]["units"] == 2
    assert len(r["dB"]["nab/none/mean"]["ai"]["unit_rec"]) == 2
