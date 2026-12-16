"""A confirmed alert can end on a normal sample or lose its observation stream."""

import itertools
import json
import sys

from anomaly_detection.config import DetectorConfig
from anomaly_detection.harness import matrix_eval
from anomaly_detection.pipeline import Result
from anomaly_detection.runner import DetectorState

from .conftest import matrix


class Script:
    def __init__(self):
        self.samples = 0

    def update(self, timestamp, value):
        self.samples += 1
        self.last_timestamp = timestamp
        if value < 0:
            return None
        tier = int(value)
        return Result(timestamp, value, tier / 2, 0, None, None, tier, 1.0, 2)

    def components(self):
        return {}

    def close(self):
        pass


def replay(monkeypatch, tiers, *, times=None, end=None, episodes=True, details=False):
    monkeypatch.setattr(matrix_eval, "build_pipeline", lambda *_: Script())
    cfg = DetectorConfig(name="test", query="offline", model={"kind": "ensemble"})
    state = DetectorState(cfg, interval=60, backfill=0, max_series=1, stale_after=120)
    points = [(i * 60, tier) for i, tier in enumerate(tiers) if tier is not None]
    return matrix_eval.replay(
        state,
        (),
        points,
        times,
        (len(tiers) - 1) * 60 if end is None else end,
        details,
        episodes=episodes,
    )


def test_continuous_warnings_and_critical_escalations_form_one_episode(monkeypatch):
    tiers = [0, 1, 2, 1, 2, 1, 0, 0, 1, 1]
    result = replay(monkeypatch, tiers)
    first, second = result["episodes"]
    assert first == {
        "start": 60,
        "last": 300,
        "warning_points": 3,
        "critical_points": 2,
        "first_critical": 120,
        "last_critical": 240,
        "seconds_since_prior_critical": None,
        "end_reason": "normal",
    }
    assert second == {
        "start": 480,
        "last": 540,
        "warning_points": 2,
        "critical_points": 0,
        "first_critical": None,
        "last_critical": None,
        "seconds_since_prior_critical": 240,
        "end_reason": "open",
    }
    assert "scores" not in result
    detailed = replay(monkeypatch, tiers, details=True)
    assert detailed.pop("episodes") == result.pop("episodes")
    assert detailed == replay(monkeypatch, tiers, details=True, episodes=False)


def test_unscored_and_absent_samples_are_gaps_even_without_a_model_reset(monkeypatch):
    for gap in [[None], [-1], [None, None]]:
        row = replay(monkeypatch, [2, *gap, 1])
        assert row["resets"] == int(len(gap) > 1)
        first, second = row["episodes"]
        assert first["end_reason"] == "gap"
        assert second["seconds_since_prior_critical"] is None
    times = {0: 0, 60: 0, 120: 120}
    first, second = replay(monkeypatch, [2, 0, 1], times=times)["episodes"]
    assert first["end_reason"] == "gap"
    assert second["seconds_since_prior_critical"] is None
    assert (
        replay(monkeypatch, [2, 0, None, 1])["episodes"][1]["seconds_since_prior_critical"] is None
    )
    for tiers in ([1, None], [1, -1]):
        assert replay(monkeypatch, tiers)["episodes"][0]["end_reason"] == "gap"
    assert replay(monkeypatch, [None, -1, 0])["episodes"] == []


def test_segment_boundaries_match_the_confirmed_scores(monkeypatch):
    for tiers in itertools.product([None, 0, 1, 2], repeat=4):
        row = replay(monkeypatch, tiers)
        events = row["episodes"]
        assert sum(e["warning_points"] for e in events) == row["warning_points"]
        assert sum(e["critical_points"] for e in events) == row["critical_points"]
        assert [i for e in events for i in range(e["start"], e["last"] + 1, 60)] == [
            i * 60 for i, t in enumerate(tiers) if t
        ]
        for event in events:
            after = event["last"] // 60 + 1
            expected = "open" if after == 4 else ("gap" if tiers[after] is None else "normal")
            assert event["end_reason"] == expected
            assert after == 4 or not tiers[after]


def test_cli_keeps_episode_output_optional_and_hides_labels(tmp_path, monkeypatch, capsys):
    path = tmp_path / "example.json"
    points = [(i * 1800, str(100 if i < 240 or i >= 242 else 300)) for i in range(243)]
    path.write_text(json.dumps(matrix(({"node": "hidden-label"}, points))))
    args = [
        "matrix_eval",
        str(path),
        "--step",
        "1800",
        "--confirm-samples",
        "2",
        "--sustained-shift",
        "--sustained-min-delta",
        "20",
        "--flat-rise-delta",
        "100",
    ]
    control = None
    for flags in [[], ["--episodes"]]:
        monkeypatch.setattr(sys, "argv", [*args, *flags])
        matrix_eval.main()
        data = capsys.readouterr().out
        assert "hidden-label" not in data
        (row,) = json.loads(data)["series"]
        assert "scores" not in row
        if flags:
            (episode,) = row.pop("episodes")
            assert episode["start"] == episode["last"] == 241 * 1800
            assert episode["warning_points"] == 1
            assert episode["end_reason"] == "normal"
            assert row == control
        else:
            assert "episodes" not in row
            control = row
