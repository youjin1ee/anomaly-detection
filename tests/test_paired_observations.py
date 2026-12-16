"""Opt-in MCP matrix pairing, including the live identity and clock checks."""

import json

import httpx
import pytest
from pydantic import ValidationError

from anomaly_detection.config import Config
from anomaly_detection.prom import PromClient, QueryError
from anomaly_detection.runner import Runner

from .test_mcp_metrics import data, frame, read

MARK = "anomaly_sample_part"
KEY = (("service", "api"),)


def config(enabled=True, protocol="mcp", step=60):
    return Config.model_validate(
        {
            "datasource": {"protocol": protocol, "url": "https://example.test/tools/metrics"},
            "detectors": [
                {
                    "name": "depth",
                    "query": "max by (service) (depth)",
                    "timestamp_query": "min by (service) (timestamp(depth))",
                    "pair_queries": enabled,
                    "interval": step,
                    "backfill": 120,
                    "model": {"kind": "seasonal", "seasonality": ["daily"]},
                }
            ],
        }
    )


def client(handler, step=60):
    cfg = config(step=step)
    return Runner(cfg, PromClient(cfg.datasource, transport=httpx.MockTransport(handler)))


def matrix(values, clocks, step=60, tag="value", service="api"):
    payload = data(values, {"service": "api", MARK: tag})
    payload["series"].insert(0, data(clocks, {"service": service, MARK: "timestamp"})["series"][0])
    payload.update(series_total=2, step_sec=step)
    return payload


def test_mcp_only_and_explicit():
    assert config(False, "prometheus")
    with pytest.raises(ValidationError, match="requires MCP"):
        config(True, "prometheus")
    for v in [1, "true", None]:
        with pytest.raises(ValidationError):
            config(v)


@pytest.mark.parametrize("step", [15, 60, 120])
def test_one_request_per_range_and_evaluation_preserves_real_sample_time(step):
    sent = []

    def serve(req):
        args = read(req)
        sent.append(args)
        a, b = int(args["start"]), int(args["end"])
        assert args["step"] == str(step)
        assert args["query"].count("label_replace(") == 2
        assert "max by (service) (depth)" in args["query"]
        assert "min by (service) (timestamp(depth))" in args["query"]
        for tag in ("value", "timestamp"):
            assert f'"{MARK}", "{tag}$1", "{MARK}", "(.*)"' in args["query"]
        assert ") or label_replace(" in args["query"]
        ticks = range(a, b + 1, step)
        return frame(req, matrix([[t, 0] for t in ticks], [[t, t - 7] for t in ticks], step))

    app = client(serve, step)
    st = app.states[0]
    app.backfill(st, 1200)
    assert st.backfill_samples == 1 + 120 // step
    assert st.last_seen == {KEY: 1193}
    app.evaluate(st, 1200 + step)
    assert st.fresh == {KEY}
    assert st.last_seen == {KEY: 1193 + step}
    assert st.samples_rejected == 0 and st.query_failures == 0
    assert [(p["start"], p["end"]) for p in sent] == [("1080", "1200"), ("1200", str(1200 + step))]


@pytest.mark.parametrize(
    "clock,service",
    [
        ([[1140, 1139]], "api"),
        ([[1200, 1193]], "other"),
        ([[1200, 1139]], "api"),
        ([[1200, 1201]], "api"),
        ([], "api"),
    ],
)
def test_missing_mismatched_and_expired_clocks_never_fall_back(clock, service):
    app = client(lambda req: frame(req, matrix([[1200, 7]], clock, service=service)))
    st = app.states[0]
    app.backfill(st, 1200)
    assert st.backfill_samples == 0
    app.evaluate(st, 1200)
    assert not st.pipelines and not st.fresh and st.samples_rejected == 1
    assert st.query_failures == 0


@pytest.mark.parametrize("marker", ["", "valueCPU", "timestamp0", "unexpected", None])
def test_reserved_or_missing_marker_fails_the_whole_reply(marker):
    def handler(req):
        payload = matrix([[1200, 5]], [[1200, 1198]], tag=marker)
        if marker is None:
            del payload["series"][1]["metric"][MARK]
        return frame(req, payload)

    app = client(handler)
    st = app.states[0]
    with pytest.raises(QueryError):
        app.backfill(st, 1200)
    app.evaluate(st, 1200)
    assert st.query_failures == 1 and not st.fresh and not st.pipelines


def test_clipped_pair_does_not_retry_as_two_separate_calls():
    calls = []

    def handler(req):
        calls.append(json.loads(req.content)["id"])
        return frame(req, {**matrix([[1200, 9]], [[1200, 1198]]), "truncated": True})

    app = client(handler)
    st = app.states[0]
    app.evaluate(st, 1200)
    assert calls == [1] and st.query_failures == 1 and not st.fresh


def test_pairing_multiple_series_joins_by_labels_and_tick_across_chunk_boundaries():
    calls = []

    def handle(request):
        args = read(request)
        start, end = int(args["start"]), int(args["end"])
        calls.append((start, end))
        ticks = range(start, end + 1, 60)
        payload = matrix([[t, 8] for t in ticks], [[t, t - 2] for t in ticks])
        extra = matrix([[t, 12] for t in ticks], [[t, t - 9] for t in ticks if t != 2400])
        for row in extra["series"]:
            row["metric"]["service"] = "worker"
        payload["series"] = extra["series"][:1] + payload["series"] + extra["series"][1:]
        payload["series_total"] = 4
        return frame(request, payload)

    app = client(handle)
    points = app._history(app.states[0], 1200, 4800)
    assert calls == [(1200, 4740), (4740, 4800)]
    api = [(t, 8) for t in range(1200, 4801, 60)]
    job = [(t, 12) for t in range(1200, 4801, 60) if t != 2400]
    assert points == {KEY: (api, 4798), (("service", "worker"),): (job, 4791)}


def test_mcp_uses_separate_requests_by_default():
    cfg = config(False)
    seen = []

    def handle(req):
        expr = read(req)["query"]
        seen.append(expr)
        return frame(req, data([[1200, 1198 if "timestamp(" in expr else 7]]))

    detector = cfg.detectors[0]
    cfg = Config.model_validate(
        {
            "datasource": cfg.datasource,
            "detectors": [detector.model_dump(exclude={"pair_queries"})],
        }
    )
    app = Runner(cfg, PromClient(cfg.datasource, transport=httpx.MockTransport(handle)))
    st = app.states[0]
    app.backfill(st, 1200)
    assert st.last_seen == {KEY: 1198}
    assert seen == [detector.query, detector.timestamp_query]
