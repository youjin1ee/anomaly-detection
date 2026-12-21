import urllib.error
import urllib.request

import pytest
from prometheus_client.parser import text_string_to_metric_families

from anomaly_detection.config import Config
from anomaly_detection.exporter import make_server, serve_in_thread
from anomaly_detection.prom import InstantSample, PromClient, QueryError
from anomaly_detection.runner import Runner

from .conftest import matrix, vector

STEP = 60


def make_config(url, **det):
    detector = {
        "name": "req",
        "query": "sum(rate(x[5m]))",
        "interval": STEP,
        "backfill": "3d",
        "model": {"kind": "seasonal", "seasonality": ["daily"]},
        **det,
    }
    return Config.model_validate({"datasource": {"url": url}, "detectors": [detector]})


def history(days=3, level=100.0, labels=None):
    n = days * 1440
    end = 1_700_000_000 // STEP * STEP
    return end, [((end - (n - 1 - i) * STEP), str(level + (i % 7))) for i in range(n)]


def build(fake, **det):
    cfg = make_config(fake.url, **det)
    runner = Runner(cfg, PromClient(cfg.datasource))
    return cfg, runner


def scrape(runner):
    server = make_server("127.0.0.1:0", runner)
    serve_in_thread(server)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    return server, base


def samples(text):
    out = {}
    for fam in text_string_to_metric_families(text):
        for s in fam.samples:
            out.setdefault(s.name, []).append(s)
    return out


def test_backfill_then_evaluate_exports_series(fake_prom, monkeypatch):
    end, vals = history()

    def handler(path, q):
        if path.endswith("/query_range"):
            return 200, matrix(({"model": "a"}, [(t, v) for t, v in vals]))
        return 200, vector(({"model": "a"}, float(q["time"]), "100"))

    fake_prom.handler = handler
    _cfg, runner = build(fake_prom)
    st = runner.states[0]
    runner.backfill(st, end + 1)
    assert st.backfill_complete and len(st.pipelines) == 1
    runner.evaluate(st, end + STEP)
    import time as _t

    monkeypatch.setattr(_t, "time", lambda: end + STEP + 1)
    server, base = scrape(runner)
    try:
        text = urllib.request.urlopen(base + "/metrics").read().decode()
    finally:
        server.shutdown()
    s = samples(text)
    assert s["anomaly_score"][0].labels == {"detector": "req", "model": "a"}
    assert 0.0 <= s["anomaly_score"][0].value <= 1.0
    assert "anomaly_upper_band" in s and "anomaly_lower_band" in s
    assert s["anomaly_detector_ready"][0].value == 1.0
    assert s["anomaly_detector_managed_series"][0].value == 1.0
    assert s["anomaly_detector_backfill_complete"][0].value == 1.0
    assert "anomaly_detector_training_samples_remaining" not in s  # no fixed training horizon


def test_ensemble_component_state_is_exported(fake_prom, monkeypatch):
    from anomaly_detection.models import awsrcf
    from anomaly_detection.models import ensemble as ens

    monkeypatch.delenv("ANOMALY_AWSRCF_HOME", raising=False)
    monkeypatch.setattr(ens, "_DOWN", {})
    monkeypatch.setattr(awsrcf, "_bridge", None)  # a bridge another test started would work
    end, vals = history()
    fake_prom.handler = lambda p, q: (200, matrix(({"model": "a"}, vals)))
    _cfg, runner = build(
        fake_prom, model={"kind": "ensemble", "warmup": 1440, "cal": 1440}, backfill="3d"
    )
    runner.backfill(runner.states[0], end + 1)
    server, base = scrape(runner)
    try:
        text = urllib.request.urlopen(base + "/metrics").read().decode()
    finally:
        server.shutdown()
    on = {s.labels["component"]: s.value for s in samples(text)["anomaly_component_active"]}
    assert on["awsrcf-nab"] == 0.0 and on["fixed"] == 1.0 and set(on) >= {"subpca", "seasonal"}


def test_failed_and_empty_queries_are_not_zeros(fake_prom):
    end, vals = history()
    fake_prom.handler = lambda p, q: (
        (200, matrix(({"model": "a"}, vals)))
        if p.endswith("/query_range")
        else (500, {"status": "error", "error": "boom"})
    )
    _cfg, runner = build(fake_prom)
    st = runner.states[0]
    runner.backfill(st, end + 1)
    (pipe,) = st.pipelines.values()
    before = pipe.samples
    runner.evaluate(st, end + STEP)
    assert st.query_failures == 1 and pipe.samples == before  # nothing was fed

    fake_prom.handler = lambda p, q: (200, vector())
    runner.evaluate(st, end + 2 * STEP)
    assert st.query_empty == 1 and pipe.samples == before


def test_stale_results_stop_being_exported(fake_prom, monkeypatch):
    end, vals = history()
    fake_prom.handler = lambda p, q: (200, matrix(({"model": "a"}, vals)))
    _cfg, runner = build(fake_prom)
    st = runner.states[0]
    runner.backfill(st, end + 1)
    import time as _t

    monkeypatch.setattr(_t, "time", lambda: end + 10 * STEP)  # ten intervals without data
    server, base = scrape(runner)
    try:
        text = urllib.request.urlopen(base + "/metrics").read().decode()
    finally:
        server.shutdown()
    s = samples(text)
    assert "anomaly_score" not in s
    assert s["anomaly_detector_ready"][0].value == 0.0


def test_series_limit_drops_and_reports(fake_prom):
    end, vals = history(days=1)
    many = [({"i": str(i)}, vals) for i in range(5)]
    fake_prom.handler = lambda p, q: (200, matrix(*many))
    _cfg, runner = build(fake_prom, max_series=3)
    st = runner.states[0]
    runner.backfill(st, end + 1)
    assert len(st.pipelines) == 3 and st.series_dropped == 2


def test_backfill_failure_raises_and_readyz_stays_503(fake_prom):
    fake_prom.handler = lambda p, q: (500, {"status": "error", "error": "down"})
    _cfg, runner = build(fake_prom)
    with pytest.raises(QueryError):
        runner.backfill(runner.states[0], 1_700_000_000)
    server, base = scrape(runner)
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/readyz")
        assert e.value.code == 503
        assert urllib.request.urlopen(base + "/healthz").status == 200
    finally:
        server.shutdown()


def test_restart_recovers_from_backfill_only(fake_prom):
    """Two runners built from the same history reach the same scores: no local state."""
    end, vals = history()
    fake_prom.handler = lambda p, q: (200, matrix(({"model": "a"}, vals)))
    results = []
    for _ in range(2):
        _cfg, runner = build(fake_prom)
        runner.backfill(runner.states[0], end + 1)
        (pipe,) = runner.states[0].pipelines.values()
        results.append(pipe.last_result)
    assert results[0] is not None and results[0] == results[1]


def test_empty_startup_backfill_is_repaired_by_late_backfill(fake_prom):
    """The store may not serve history yet when the detector starts (just seeded data)."""
    end, vals = history()
    state = {"ready": False}

    def handler(path, q):
        if path.endswith("/query_range"):
            return 200, matrix(({"model": "a"}, vals)) if state["ready"] else matrix()
        return 200, vector(({"model": "a"}, float(q["time"]), "100"))

    fake_prom.handler = handler
    _cfg, runner = build(fake_prom)
    st = runner.states[0]
    runner.backfill(st, end + 1)
    assert st.backfill_complete and not st.pipelines

    runner.evaluate(st, end + STEP)  # live sample creates a cold series
    (pipe,) = st.pipelines.values()
    assert pipe.last_result is None and st.cold
    state["ready"] = True
    runner.evaluate(st, end + 3 * STEP)  # two intervals later the history is replayed
    (pipe,) = st.pipelines.values()
    assert pipe.last_result is not None and not st.cold


def test_discarded_pipelines_are_closed(fake_prom, monkeypatch):
    """A dropped pipeline must release its forest: Runner -> pipeline -> ensemble -> bridge DEL."""
    from anomaly_detection.models import awsrcf
    from anomaly_detection.models import ensemble as ens

    class FakeBridge:
        def __init__(self):
            self.n, self.lines = 0, []

        def new_id(self):
            self.n += 1
            return f"s{self.n}"

        def call(self, line):
            self.lines.append(line)
            return "OK 0 0 1 nan nan nan 0 0" if line.startswith("U ") else "OK"

    bridge = FakeBridge()
    monkeypatch.setattr(awsrcf, "get_bridge", lambda: bridge)
    monkeypatch.setattr(ens, "_DOWN", {})

    def sid(pipe):
        return pipe._model.members["awsrcf-nab"]._sid

    def deleted():
        return {x.split()[1] for x in bridge.lines if x.startswith("DEL ")}

    end, vals = history()
    state = {"ready": False}

    def handler(path, q):
        if path.endswith("/query_range"):
            return 200, matrix(({"model": "a"}, vals)) if state["ready"] else matrix()
        return 200, vector(({"model": "a"}, float(q["time"]), "100"))

    fake_prom.handler = handler
    _cfg, runner = build(fake_prom, model={"kind": "ensemble", "warmup": 1440, "cal": 1440})
    st = runner.states[0]
    runner.backfill(st, end + 1)
    runner.evaluate(st, end + STEP)
    (cold,) = st.pipelines.values()
    cold_sid = sid(cold)
    assert deleted() == set()
    state["ready"] = True
    runner.evaluate(st, end + 3 * STEP)  # late backfill replaces the cold pipeline
    (warm,) = st.pipelines.values()
    assert deleted() == {cold_sid} and sid(warm) != cold_sid
    warm_sid = sid(warm)
    runner.backfill(st, end + 5 * STEP)  # clear() on rebuild
    (rebuilt,) = st.pipelines.values()
    assert deleted() == {cold_sid, warm_sid} and sid(rebuilt) not in deleted()
    runner._apply(st, end + 100 * STEP, [])  # nothing seen for a long time: stale removal
    assert not st.pipelines and deleted() == {cold_sid, warm_sid, sid(rebuilt)}


def read_export(runner, now):
    from unittest.mock import patch

    from prometheus_client import generate_latest

    from anomaly_detection.exporter import build_registry

    with patch("anomaly_detection.exporter.time.time", return_value=now):
        return samples(generate_latest(build_registry(runner)).decode())


def test_missing_failure_partial_and_recovery_change_readiness_immediately(fake_prom):
    end, _ = history()
    series = [{"node": s} for s in ("a", "b")]
    data = [(m, [(end, "2")]) for m in series]
    fake_prom.handler = lambda p, q: (200, matrix(*data))
    _, runner = build(fake_prom, model={"kind": "static", "upper": 1})
    st = runner.states[0]
    runner.backfill(st, end)
    assert len(read_export(runner, end)["anomaly_score"]) == 2

    tick = end + STEP
    fake_prom.handler = lambda p, q: (200, vector((series[0], tick - 2, "3")))
    runner.evaluate(st, tick)
    metrics = read_export(runner, tick)
    assert {s.labels["node"]: s.value for s in metrics["anomaly_detector_ready"]} == {
        "a": 1,
        "b": 0,
    }
    (score,) = metrics["anomaly_score"]
    (stamp,) = metrics["anomaly_sample_timestamp_seconds"]
    assert score.labels == stamp.labels == {"node": "a", "detector": "req"}
    assert stamp.value == tick - 2

    for status, response in [(503, {}), (200, vector())]:
        tick += STEP
        fake_prom.handler = lambda p, q, a=status, b=response: (a, b)
        runner.evaluate(st, tick)
        metrics = read_export(runner, tick)
        assert "anomaly_score" not in metrics
        assert "anomaly_sample_timestamp_seconds" not in metrics
        assert sum(s.value for s in metrics["anomaly_detector_ready"]) == 0
    assert st.query_failures == st.query_empty == 1
    tick += STEP
    fake_prom.handler = lambda p, q: (200, vector((series[1], tick, "3")))
    runner.evaluate(st, tick)
    assert read_export(runner, tick)["anomaly_score"][0].labels["node"] == "b"


def test_stale_repeated_and_future_points_cannot_train_or_keep_a_series_alive(fake_prom):
    end, _ = history()
    labels = {"node": "n"}
    fake_prom.handler = lambda p, q: (200, matrix((labels, [(end, "2")])))
    _, runner = build(fake_prom, model={"kind": "static", "upper": 1}, stale_after="4m")
    st = runner.states[0]
    runner.backfill(st, end)
    (pipe,) = st.pipelines.values()
    for i, stamp in enumerate([end, end + 5, end + 999, end - STEP, end], 1):
        tick = end + i * STEP
        fake_prom.handler = lambda p, q, t=stamp: (200, vector((labels, t, "42")))
        runner.evaluate(st, tick)
        assert pipe.samples == 1
        assert "anomaly_score" not in read_export(runner, tick)
    assert not st.pipelines
    assert st.samples_rejected == 5


def test_source_timestamp_query_filters_backfill_and_live_lookback(fake_prom):
    end, _ = history()
    labels = {"node": "n"}
    clock = "min by (node) (timestamp(queue_depth))"
    grid = [end - i * STEP for i in reversed(range(5))]
    # Same source sample twice, a missing observation and a stale source.
    times = [grid[0] - 1, grid[0] - 1, None, grid[0], end - 5]

    def backfill(p, q):
        values = times if q["query"] == clock else [2] * len(grid)
        return 200, matrix(
            (labels, [(t, str(v)) for t, v in zip(grid, values, strict=True) if v is not None])
        )

    fake_prom.handler = backfill
    _, runner = build(
        fake_prom,
        model={"kind": "static", "upper": 1},
        timestamp_query=clock,
        max_sample_age="90s",
    )
    st = runner.states[0]
    runner.backfill(st, end)
    (pipe,) = st.pipelines.values()
    assert st.backfill_samples == pipe.samples == 2
    assert read_export(runner, end)["anomaly_sample_timestamp_seconds"][0].value == end - 5
    for i, obs in enumerate([end - 5, end + 100, None, end + 241], 1):
        tick = end + STEP * i

        def live(p, q, observation=obs, t=tick):
            if q["query"] == clock:
                return 200, vector() if observation is None else vector(
                    (labels, t, str(observation))
                )
            return 200, vector((labels, t, "3"))

        fake_prom.handler = live
        runner.evaluate(st, tick)
        metrics = read_export(runner, tick)
        if i == 2:
            assert metrics["anomaly_sample_timestamp_seconds"][0].value == obs
        else:
            assert "anomaly_score" not in metrics
    assert pipe.samples == 3


def test_backfill_and_live_do_not_resurrect_a_model_after_expiry(fake_prom):
    end, _ = history()
    labels = {"node": "n"}
    old = [(end - 6 * STEP, "1"), (end - 5 * STEP, "1")]
    fake_prom.handler = lambda p, q: (200, matrix((labels, [*old, (end, "99")])))
    _, runner = build(
        fake_prom, model={"kind": "static", "upper": 1}, warmup_samples=2, stale_after="2m"
    )
    st = runner.states[0]
    runner.backfill(st, end)
    (pipe,) = st.pipelines.values()
    assert pipe.samples == 1
    assert "anomaly_score" not in read_export(runner, end)
    # Lose telemetry long enough to forget that series. Range reads still
    # return the pre-outage history on the next cold start.
    runner._apply(st, end + 3 * STEP, [])
    runner._apply(st, end + 4 * STEP, [InstantSample((("node", "n"),), end + 4 * STEP, 99.0)])
    (new,) = st.pipelines.values()
    assert new is not pipe and new.samples == 1
    assert "anomaly_score" not in read_export(runner, end + 4 * STEP)


def test_delayed_but_regular_observations_keep_the_model(fake_prom):
    end, _ = history()
    fake_prom.handler = lambda p, q: (200, matrix())
    _, runner = build(
        fake_prom, model={"kind": "static", "upper": 1}, warmup_samples=2, stale_after="60s"
    )
    st = runner.states[0]
    runner.backfill(st, end)
    for tick in [end + STEP, end + 2 * STEP]:
        runner._apply(st, tick, [InstantSample((), tick - 2, 99.0)])
    (pipe,) = st.pipelines.values()
    assert pipe.samples == 2
    assert read_export(runner, end + 2 * STEP)["anomaly_score"][0].value == 1.0


def test_confirmation_exposes_raw_but_holds_signal_across_scrapes(fake_prom):
    end, _ = history()
    fake_prom.handler = lambda p, q: (200, matrix())
    _, runner = build(fake_prom, model={"kind": "static", "upper": 1}, confirm_samples=2)
    st = runner.states[0]
    runner.backfill(st, end)
    for i, value, confirmed in [(1, 2, 0), (2, 3, 1), (3, None, None), (4, 2, 0), (5, 3, 1)]:
        tick = end + i * STEP
        runner._apply(st, tick, [] if value is None else [InstantSample((), tick, value)])
        for _ in range(2):
            metrics = read_export(runner, tick)
            if value is None:
                assert "anomaly_instant_score" not in metrics
                assert "anomaly_score" not in metrics
            else:
                assert metrics["anomaly_instant_score"][0].value == 1
                assert metrics["anomaly_score"][0].value == confirmed
                assert "anomaly_instant_tier" not in metrics


def test_source_clock_requires_matching_evaluation_time(fake_prom):
    end, _ = history()
    fake_prom.handler = lambda p, q: (200, matrix())
    _, runner = build(
        fake_prom, model={"kind": "static", "upper": 1}, timestamp_query="timestamp(q)"
    )
    st = runner.states[0]
    runner.backfill(st, end)
    tick = end + STEP

    def handler(path, q):
        if q["query"] == "timestamp(q)":
            return 200, vector(({}, tick, str(tick - 2)))
        return 200, vector(({}, tick - STEP, "25"))

    fake_prom.handler = handler
    runner.evaluate(st, tick)
    assert not st.pipelines and st.samples_rejected == 1


def test_reserved_source_labels_remain_distinct_on_every_metric():
    from anomaly_detection.exporter import _labels

    source = {
        "detector": "a",
        "exported_detector": "b",
        "component": "c",
        "exported_component": "d",
        "node": "e",
    }
    names, values = _labels("q", tuple(sorted(source.items())))
    assert dict(zip(names, values, strict=True)) == {
        "detector": "q",
        "exported_detector": "a",
        "exported_exported_detector": "b",
        "exported_component": "c",
        "exported_exported_component": "d",
        "node": "e",
    }


def test_remaining_training_samples_are_per_series_and_not_a_score(fake_prom):
    end, vals = history()
    full, short = {"gpu": "a"}, {"gpu": "b"}
    fake_prom.handler = lambda p, q: (200, matrix((full, vals), (short, vals[-2879:])))
    _, runner = build(
        fake_prom,
        model={
            "kind": "ensemble",
            "members": ["fixed"],
            "seasonal_gate": None,
            "warmup": 1440,
            "cal": 1440,
        },
    )
    state = runner.states[0]
    runner.backfill(state, end)
    metric = "anomaly_detector_training_samples_remaining"

    def remaining(tick):
        return {s.labels["gpu"]: s.value for s in read_export(runner, tick)[metric]}

    assert remaining(end) == {"a": 0, "b": 1}
    assert [s.labels["gpu"] for s in read_export(runner, end)["anomaly_score"]] == ["a"]
    # No sample and a repeated timestamp cannot advance training.
    fake_prom.handler = lambda p, q: (200, vector((short, end, "100")))
    runner.evaluate(state, end + STEP)
    assert remaining(end + STEP) == {"a": 0, "b": 1}
    for offset in (2, 3):
        tick = end + offset * STEP
        fake_prom.handler = lambda p, q, t=tick: (200, vector((short, t, "100")))
        runner.evaluate(state, tick)
        assert remaining(tick) == {"a": 0, "b": 0}
        exported = read_export(runner, tick)
        # The last calibration sample finishes training. Scoring starts on the next point.
        if offset == 2:
            assert "anomaly_score" not in exported
        else:
            assert [s.labels["gpu"] for s in exported["anomaly_score"]] == ["b"]
    fake_prom.handler = lambda p, q: (200, vector())
    runner.evaluate(state, end + 40 * STEP)
    assert metric not in read_export(runner, end + 40 * STEP)
