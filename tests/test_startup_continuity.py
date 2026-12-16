"""Only bridge observed slots between a slow paired backfill and its first evaluation."""

import httpx
import pytest
from prometheus_client import generate_latest

from anomaly_detection.exporter import build_registry
from anomaly_detection.prom import PromClient
from anomaly_detection.runner import Runner

from .test_mcp_metrics import frame, read
from .test_paired_observations import KEY, config, matrix


def delayed(*, omit=None, bad_clock=None, failed_first=False, stale_after=1800, step=60):
    sent = []

    def serve(request):
        args = read(request)
        a, b = int(args["start"]), int(args["end"])
        sent.append((a, b))
        if failed_first and len(sent) == 2:
            return httpx.Response(503)
        ticks = [t for t in range(a, b + 1, step) if t != omit]
        clocks = [[t, (bad_clock or {}).get(t, t - 7)] for t in ticks]
        return frame(request, matrix([[t, 1] for t in ticks], clocks, step))

    cfg = config(step=step)
    cfg.detectors[0].stale_after = stale_after
    cfg.detectors[0].model.params["seasonality"] = ["weekly"]
    runner = Runner(cfg, PromClient(cfg.datasource, transport=httpx.MockTransport(serve)))
    st = runner.states[0]
    runner.backfill(st, 1200)
    return runner, st, sent


def test_slow_startup_uses_one_request_and_all_intervening_observations():
    runner, st, sent = delayed()
    runner.evaluate(st, 1380)
    assert sent == [(1080, 1200), (1260, 1380)]
    assert st.pipelines[KEY].samples == 6
    assert st.backfill_samples == 3
    assert st.evaluations == 1
    assert st.last_seen[KEY] == 1373
    assert st.fresh == {KEY}
    assert (
        'anomaly_detector_startup_catchup_samples{detector="depth"} 2.0'
        in generate_latest(build_registry(runner)).decode()
    )

    # A later pause is a real evaluation gap, not an invitation to replay skipped ticks.
    runner.evaluate(st, 1560)
    assert sent[-1] == (1500, 1560)
    assert st.pipelines[KEY].samples == 7
    assert st.startup_catchup_samples == 2


@pytest.mark.parametrize("missing", [1260, 1320])
def test_real_gap_is_not_imputed(missing):
    runner, st, _ = delayed(omit=missing)
    runner.evaluate(st, 1380)
    assert st.pipelines[KEY].samples == 5
    assert st.startup_catchup_samples == 1
    assert st.fresh == {KEY}


@pytest.mark.parametrize("clock", [1193, 1261, 1100])
def test_invalid_preceding_time_is_not_used(clock):
    runner, st, _ = delayed(bad_clock={1260: clock})
    runner.evaluate(st, 1380)
    assert st.pipelines[KEY].samples == 5
    assert st.last_seen[KEY] == 1373
    assert st.startup_catchup_samples == 1


@pytest.mark.parametrize("missing,clocks", [(1380, {}), (None, {1320: 1320, 1380: 1320})])
def test_earlier_point_does_not_count_as_a_live_score(missing, clocks):
    runner, st, _ = delayed(omit=missing, bad_clock=clocks)
    runner.evaluate(st, 1380)
    assert st.pipelines[KEY].samples == 5
    assert st.fresh == set()
    assert st.query_empty == int(missing is not None)
    assert st.samples_rejected == int(missing is None)
    assert st.last_seen[KEY] <= 1320


def test_failed_first_poll_is_not_retried_or_backdated():
    runner, st, sent = delayed(failed_first=True)
    runner.evaluate(st, 1380)
    assert not st.fresh and st.query_failures == 1
    runner.evaluate(st, 1440)
    assert sent == [(1080, 1200), (1260, 1380), (1380, 1440)]
    assert st.pipelines[KEY].samples == 4
    assert st.startup_catchup_samples == 0


def test_expired_model_is_not_kept_alive():
    runner, st, sent = delayed(stale_after=120)
    previous = st.pipelines[KEY]
    runner.evaluate(st, 1380)
    assert st.pipelines[KEY] is not previous
    assert st.startup_catchup_samples == 0
    assert sent[1] == (1320, 1380)


def test_more_than_one_request_is_not_allowed_to_fill_a_gap():
    runner, st, sent = delayed()
    runner.evaluate(st, 1860)
    assert sent[-1] == (1800, 1860)
    assert st.pipelines[KEY].samples == 4
    assert st.startup_catchup_samples == 0


def test_bound_is_inclusive_and_history_is_hidden_until_the_live_point(monkeypatch):
    runner, st, sent = delayed()
    apply = runner._apply

    def check_between(state, tick, samples):
        assert state.fresh == set()
        assert state.pipelines[KEY].last_timestamp == tick - 60
        assert len(samples) == 1 and samples[0].timestamp == tick - 7
        apply(state, tick, samples)

    monkeypatch.setattr(runner, "_apply", check_between)
    runner.evaluate(st, 1800)
    assert sent == [(1080, 1200), (1260, 1800)]
    assert st.startup_catchup_samples == 9
    assert st.pipelines[KEY].samples == 13
    assert st.fresh == {KEY}


def test_distant_grid_points_stay_in_one_day():
    step = 21600
    runner, st, sent = delayed(step=step, stale_after=7 * step)
    runner.evaluate(st, 6 * step)
    assert sent[-1] == (5 * step, 6 * step)
    assert len(sent) == 2
    assert st.startup_catchup_samples == 0


def test_missing_clock_and_repeated_clock_during_startup_are_gaps():
    def serve(request):
        args = read(request)
        ticks = list(range(int(args["start"]), int(args["end"]) + 1, 60))
        clocks = [[t, 1320 if t == 1380 else t] for t in ticks if t != 1260]
        return frame(request, matrix([[t, 2] for t in ticks], clocks))

    cfg = config()
    runner = Runner(cfg, PromClient(cfg.datasource, transport=httpx.MockTransport(serve)))
    st = runner.states[0]
    runner.backfill(st, 1200)
    runner.evaluate(st, 1440)
    assert st.startup_catchup_samples == 1
    assert st.last_seen == {KEY: 1440}
    assert st.pipelines[KEY].samples == 5
