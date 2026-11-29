import numpy as np

from anomaly_detection.harness import final_select as fs


def _res(f1_a, f1_b, fa):
    def lab(v):
        return {
            s: {"f1": v, "recall": 0.0, "units": 3, "unit_rec": [[1, 1, 1, 0, 1.0]] * 3}
            for s in ("ai", "human")
        }

    def unl(v):
        return {
            s: {"alerts_per_day": v, "units": 3, "unit_rec": [[0, 0, 1, 1, 1.0]] * 3}
            for s in ("ai", "human")
        }

    return {"l": {"x": lab(f1_a), "y": lab(f1_b)}, "u": {"x": unl(fa), "y": unl(0.0)}}


def test_objective_penalises_the_human_budget_and_choose_takes_the_best():
    r = _res(0.6, 0.5, 0.2)  # x is 2x over the human budget: 0.05 off
    assert abs(fs.objective(r, "x", ["l", "u"]) - 0.55) < 1e-9
    assert abs(fs.objective(r, "y", ["l", "u"]) - 0.5) < 1e-9
    assert fs.choose(r, ["y", "x"], ["l", "u"])[0] == "x"
    assert fs.choose(_res(0.6, 0.5, 5.0), ["y", "x"], ["l", "u"])[0] == "y"  # capped penalty 0.2
    assert fs.choose(_res(0.5, 0.5, 0.0), ["y", "x"], ["l"])[0] == "y"  # tie: the earlier name


def test_bootstrap_of_identical_candidates_has_zero_difference():
    r = _res(0.6, 0.6, 0.0)
    for d in r:
        for sp in r[d]:
            r[d][sp] = {s: dict(v, unit_rec=[[2, 1, 2, 1, 1.0]] * 8) for s, v in r[d][sp].items()}
    b = fs.boot_objective(r, ["x", "y"], ["l", "u"], np.random.default_rng(0), 50)
    assert np.allclose(b[0], b[1]) and b.shape == (2, 50)
