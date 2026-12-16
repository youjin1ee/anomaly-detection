import json
import sys

import pytest

from anomaly_detection.config import DetectorConfig
from anomaly_detection.harness.matrix_eval import main, read_matrix, replay
from anomaly_detection.prom import QueryError
from anomaly_detection.runner import DetectorState

from .conftest import matrix


def test_read_matrix_accepts_prometheus_and_unwrapped_results(tmp_path):
    path = tmp_path / "points.json"
    full = matrix(({"node": "n"}, [(120, "42"), (0, "NaN"), (60, "10")]))
    for obj in [full, full["data"], full["data"]["result"]]:
        path.write_text(json.dumps(obj))
        assert read_matrix(path) == {(("node", "n"),): [(60, 10), (120, 42)]}
    path.write_text(json.dumps({"status": "error"}))
    with pytest.raises(QueryError):
        read_matrix(path)


def test_replay_checks_source_clocks_and_resets_after_a_gap():
    cfg = DetectorConfig(name="requests", query="offline", model={"kind": "ensemble"})
    state = DetectorState(cfg, interval=60, backfill=0, max_series=1, stale_after=120)
    points = [(60, 10), (120, 12), (180, 15), (240, 8), (300, 10)]
    times = {60: 55, 120: 55, 180: 190, 300: 299}
    report = replay(state, (), points, times, 360, details=False)
    assert report["accepted"] == 2
    assert report["resets"] == 1
    assert report["samples_to_first_score"] == 7200
    assert report["status"] == "missing_at_end"
    assert report["latest"] is None
    assert replay(state, (), points, {}, 360, False)["status"] == "no_valid_samples"
    with pytest.raises(QueryError, match="grid"):
        replay(state, (), points, times, 361, False)


def test_cli_reports_scores_without_printing_input_labels(tmp_path, monkeypatch, capsys):
    path = tmp_path / "matrix.json"
    # At half-hour cadence the default model needs 240 points before scoring.
    values = [(i * 1800, str(100 + i % 3)) for i in range(240)]
    values.extend([(240 * 1800, "240"), (241 * 1800, "240")])
    path.write_text(json.dumps(matrix(({"node": "example"}, values))))
    monkeypatch.setattr(
        sys,
        "argv",
        ["matrix_eval", str(path), "--step", "1800", "--confirm-samples", "2", "--details"],
    )
    main()
    text = capsys.readouterr().out
    assert "example" not in text
    (series,) = json.loads(text)["series"]
    assert series["status"] == "scored"
    assert series["scored"] == 2 and series["accepted"] == 242
    assert series["scores"][0]["tier"] == 0
    assert series["latest"]["sample_timestamp_seconds"] == 241 * 1800
    assert series["samples_to_first_score"] == 0


def test_cli_replays_the_same_absolute_shift_guard(tmp_path, monkeypatch, capsys):
    path = tmp_path / "capacity.json"
    values = [(i * 1800, str(64000 if i < 240 else 64512)) for i in range(250)]
    path.write_text(json.dumps(matrix(({}, values))))
    base = ["matrix_eval", str(path), "--step", "1800", "--confirm-samples", "2", "--details"]
    for flags in (
        ["--sustained-min-delta", "2"],
        ["--sustained-shift", "--sustained-min-delta", "nan"],
    ):
        monkeypatch.setattr(sys, "argv", base + flags)
        with pytest.raises(SystemExit, match="2"):
            main()
    for args, last in [([], 0), (["--sustained-min-delta", "256"], 1)]:
        monkeypatch.setattr(sys, "argv", [*base, "--sustained-shift", *args])
        main()
        (series,) = json.loads(capsys.readouterr().out)["series"]
        assert [p["tier"] for p in series["scores"]] == [0] * 5 + [last] * 5


def test_replay_flat_rise_requires_explicit_guard_and_confirmation(tmp_path, monkeypatch, capsys):
    path = tmp_path / "flat.json"
    values = [(i * 1800, str(10000 if i < 240 or i >= 242 else 10200)) for i in range(243)]
    path.write_text(json.dumps(matrix(({}, values))))
    base = ["matrix_eval", str(path), "--step", "1800", "--details", "--sustained-shift"]
    absolute = ["--sustained-min-delta", "25"]
    confirmed = ["--confirm-samples", "2"]
    step = ["--flat-rise-delta", "100"]
    for flags in [
        [*absolute, *step],
        [*confirmed, *step],
        [*confirmed, *absolute, "--flat-rise-delta", "25"],
        [*confirmed, *absolute, "--flat-rise-delta", "inf"],
        [*confirmed, *absolute, "--flat-rise-delta", "nan"],
    ]:
        monkeypatch.setattr(sys, "argv", [*base, *flags])
        with pytest.raises(SystemExit, match="2"):
            main()
        assert "--flat-rise-delta" in capsys.readouterr().err
    for flags, expected in [([], 0), (step, 1)]:
        monkeypatch.setattr(sys, "argv", [*base, *confirmed, *absolute, *flags])
        main()
        (series,) = json.loads(capsys.readouterr().out)["series"]
        assert [r["tier"] for r in series["scores"]] == [0, expected, 0]
