import numpy as np

from anomaly_detection.ensemble.core import EnsembleConfig, UnitScore
from anomaly_detection.ensemble.rules import SeriesInfo
from anomaly_detection.harness.ensemble_data import Unit, UnitSeries
from anomaly_detection.harness.ensemble_eval import Aggregator
from anomaly_detection.harness.routing_select import BASE, SEASONAL, choose


def test_size_parts_ignore_the_other_size():
    n = 400
    x = np.zeros(n)
    x[150:160] = 9.0  # hits the large event
    x[250:260] = 9.0  # hits the small event
    x[350:360] = 9.0  # hits nothing
    series = [UnitSeries(np.zeros(n), SeriesInfo("other", 100), {})]
    unit = Unit(
        "lab", "u", 1.0, series, (0, 100), [(148, 165), (248, 265)], sizes=["gross", "subtle"]
    )
    cfg = EnsembleConfig()
    agg = Aggregator()
    agg.add_unit(unit, "s", UnitScore(x, (1.0, 1.0), (False, False)), cfg)
    r = agg.results()
    assert r["lab"]["s"]["ai"]["alerts"] == 3 and r["lab"]["s"]["ai"]["detected"] == 2
    g = r["lab/gross"]["s"]["ai"]
    assert (g["events"], g["detected"], g["alerts"], g["false_alarms"]) == (1, 1, 2, 1)
    assert r["lab/subtle"]["s"]["ai"]["alerts"] == 2


def _res(f1, fa, name):
    def stage(v):
        return {"f1": v, "recall": 0.0}

    def unl(v):
        return {"alerts_per_day": v, "units": 1}

    return {
        "a": {
            BASE: {s: stage(0.3) for s in ("ai", "human")},
            name: {s: stage(f1) for s in ("ai", "human")},
            SEASONAL: {s: stage(0.1) for s in ("ai", "human")},
        },
        "u": {
            BASE: {s: unl(0.01) for s in ("ai", "human")},
            name: {s: unl(fa) for s in ("ai", "human")},
            SEASONAL: {s: unl(0.0) for s in ("ai", "human")},
        },
    }


def test_choose_needs_a_gain_and_respects_the_false_alarm_cap():
    assert choose(_res(0.5, 0.02, "pr-mean4@0.5"), ["a", "u"])[0] == "pr-mean4@0.5"
    assert choose(_res(0.301, 0.02, "pr-mean4@0.5"), ["a", "u"])[0] == BASE  # gain too small
    assert choose(_res(0.5, 0.9, "pr-mean4@0.5"), ["a", "u"])[0] == BASE  # too many alerts
    assert choose(_res(0.5, 0.9, "pr-mean4@0.5"), ["a"])[0] == "pr-mean4@0.5"
