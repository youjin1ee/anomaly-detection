"""Exercise the read-only, stateless query_metrics wire contract."""

import json

import httpx
import pytest
from pydantic import ValidationError

from anomaly_detection.config import Config, DatasourceConfig
from anomaly_detection.prom import PromClient, QueryError


def source(handler, **settings):
    cfg = DatasourceConfig(url="https://example.test/tools/metrics", protocol="mcp", **settings)
    return PromClient(cfg, transport=httpx.MockTransport(handler))


def frame(request, body, **changes):
    message = json.loads(request.content)
    result = {"content": [{"type": "text", "text": json.dumps(body)}]}
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": message["id"], "result": result, **changes}
    )


def data(points, labels=None):
    return {
        "result_type": "matrix",
        "series_total": 1,
        "step_sec": 60,
        "series": [
            {"metric": labels or {"service": "api"}, "samples": len(points), "points": points}
        ],
    }


def read(request):
    assert request.method == "POST"
    assert str(request.url) == "https://example.test/tools/metrics"
    msg = json.loads(request.content)
    assert msg["method"] == "tools/call"
    assert msg["params"]["name"] == "query_metrics"
    return msg["params"]["arguments"]


def test_minute_history_is_complete_and_one_point_tail_is_exact():
    calls = []

    def handler(request):
        args = read(request)
        assert args["query"] == "depth" and args["step"] == "60"
        a, b = int(args["start"]), int(args["end"])
        assert 0 < b - a <= 59 * 60
        calls.append((a, b))
        return frame(request, data([[i, i // 60] for i in range(a, b + 1, 60)]))

    src = source(handler)
    rows = src.query_range("depth", 600, 4200, 60)
    assert calls == [(600, 4140), (4140, 4200)]
    assert next(iter(rows.values())) == [(t, t // 60) for t in range(600, 4201, 60)]


def test_instant_asks_for_a_pair_and_never_falls_back_to_previous_point(tmp_path):
    path = tmp_path / "auth"
    path.write_text("first")
    values = [[[60, 2], [120, 0]], [[60, 3]]]
    tokens = []

    def handler(request):
        args = read(request)
        assert args == {"query": "depth", "start": "60", "end": "120", "step": "60"}
        tokens.append(request.headers["authorization"])
        return frame(request, data(values.pop(0)))

    src = source(handler, auth={"type": "bearer", "token_file": path})
    (first,) = src.query_instant("depth", 120)
    assert first.value == 0 and first.timestamp == 120
    path.write_text("rotated")
    assert src.query_instant("depth", 120) == []
    assert tokens == ["Bearer first", "Bearer rotated"]
    path.write_text("")
    with pytest.raises(QueryError):
        src.query_instant("depth", 120)
    assert len(tokens) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"series_total": 2},
        {"truncated": True},
        {"result_type": "vector"},
        {"no_series": True},
        {"step_sec": 30},
        {"series_total": True},
        {"series": [{"metric": {}, "samples": 720, "points": [[120, 2]]}]},
        {"series": [{"metric": {}, "samples": 1, "points": [[121, 1]]}]},
        {"series": [{"metric": {}, "samples": 1, "points": [[101, 1]]}]},
        {"series": [{"metric": {}, "samples": 1, "points": [[120, "NaN"]]}]},
        {"series": [{"metric": {}, "samples": 1, "points": [[120, 1]]}] * 2, "series_total": 2},
    ],
)
def test_incomplete_or_ambiguous_responses_are_never_scored(change):
    src = source(lambda req: frame(req, {**data([[120, 2]]), **change}))
    with pytest.raises(QueryError):
        src.query_instant("depth", 120)


@pytest.mark.parametrize(
    "change",
    [
        {"error": {"message": "private text"}},
        {"result": {"isError": True, "text": "private text"}},
        {"id": -1},
        {"jsonrpc": "1.0"},
        {"result": {"content": []}},
    ],
)
def test_response_errors_do_not_echo_the_payload_or_query(change):
    src = source(lambda req: frame(req, data([[120, 2]]), **change))
    with pytest.raises(QueryError) as info:
        src.query_instant("private query", 120)
    assert "private" not in str(info.value)


def test_structured_reply_and_no_series():
    def handler(req):
        msg = json.loads(req.content)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "structuredContent": {
                        "result_type": "matrix",
                        "series": [],
                        "series_total": 0,
                        "no_series": True,
                        "step_sec": 60,
                    }
                },
            },
        )

    assert source(handler).query_instant("empty", 120) == []


def test_mcp_requires_timestamp_queries_and_valid_steps():
    c = {
        "datasource": {"protocol": "mcp", "url": "https://example.test/tools/metrics"},
        "detectors": [{"name": "depth", "query": "depth", "interval": 60}],
    }
    with pytest.raises(ValidationError, match="timestamp_query"):
        Config.model_validate(c)
    c["detectors"][0]["timestamp_query"] = "timestamp(depth)"
    assert Config.model_validate(c).datasource.protocol == "mcp"
    c["detectors"][0]["interval"] = 5
    with pytest.raises(ValidationError, match="interval"):
        Config.model_validate(c)


def test_metrics_range_rejects_substituted_queries_and_unreported_truncation():
    for extra in [
        {"query": "another_metric"},
        {"series_total": 0, "series": [], "truncated": "yes"},
    ]:

        def reply(req, extra=extra):
            return frame(req, {**data([[120, 1]]), **extra})

        with pytest.raises(QueryError):
            source(reply).query_instant("depth", 120)


def test_redirect_and_oversize_fail_without_sending_a_second_request():
    for response in [
        httpx.Response(307, headers={"Location": "https://example.invalid/"}),
        httpx.Response(200, content=b"x" * (2 * 1024 * 1024 + 1)),
    ]:
        requests = []

        def unexpected(req, response=response, requests=requests):
            requests.append(req)
            return response

        with pytest.raises(QueryError):
            source(unexpected).query_instant("depth", 120)
        assert len(requests) == 1


def test_insecure_mcp_configuration_fails_before_auth_is_read():
    for url, kwargs in [
        ("http://example.test/mcp", {"auth": {"type": "bearer", "token_file": "/no/such/path"}}),
        ("https://example.test/mcp", {"tls": {"insecure_skip_verify": True}}),
        ("https://example.test/mcp", {"path_prefix": "/wrong"}),
        ("https://example.test/mcp?query=wrong", {}),
        ("https://user:pass@example.test/mcp", {}),
        ("http://example.test/mcp", {"headers": {"Authorization": "private"}}),
    ]:
        with pytest.raises(ValidationError):
            DatasourceConfig(url=url, protocol="mcp", **kwargs)


def test_source_timestamp_is_checked_next_to_the_value():
    from anomaly_detection.runner import Runner

    cfg = Config.model_validate(
        {
            "datasource": {"url": "https://example.test/tools/metrics", "protocol": "mcp"},
            "detectors": [
                {
                    "name": "depth",
                    "query": "depth",
                    "interval": 60,
                    "timestamp_query": "timestamp(depth)",
                }
            ],
        }
    )

    def handler(req):
        q = read(req)
        return frame(req, data([[120, 5 if q["query"] == "depth" else 12]]))

    runner = Runner(cfg, source(handler))
    state = runner.states[0]
    runner.evaluate(state, 120)
    assert not state.pipelines and not state.fresh
    assert state.samples_rejected == 1


@pytest.mark.parametrize("where", ["outer", "data", "label"])
def test_duplicate_json_fields_do_not_override_observation_identity(where):
    def handler(request):
        rpc = json.loads(request.content)
        raw = json.dumps(data([[120, 5]]))
        if where == "label":
            raw = raw.replace('"service":', '"service": "other", "service":')
        elif where == "data":
            raw = raw.replace('"series_total":', '"series_total": 2, "series_total":')
        body = {"content": [{"type": "text", "text": raw}]}
        payload = json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": body})
        if where == "outer":
            payload = payload.replace('"id":', '"id": 0, "id":')
        return httpx.Response(200, content=payload)

    with pytest.raises(QueryError):
        source(handler).query_instant("depth", 120)
