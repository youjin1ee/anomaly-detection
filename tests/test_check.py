import time

import pytest
import yaml

from anomaly_detection.check import samples_needed
from anomaly_detection.cli import main
from anomaly_detection.config import Config
from anomaly_detection.runner import Runner

from .conftest import matrix, vector

SECRET = "s3cr3t-token-value"


def store(history_seconds, series=1):
    """A store that has `history_seconds` of one-minute samples for `series` series."""

    def handler(path, q):
        now = time.time()
        if path.endswith("/query"):
            ts = float(q["time"])
            return 200, vector(*[({"i": str(i)}, ts, "1") for i in range(series)])
        start, end, step = float(q["start"]), float(q["end"]), float(q["step"])
        first = max(start, now - history_seconds)
        ticks = [start + k * step for k in range(int((end - start) / step) + 1)]
        points = [(t, "1") for t in ticks if t >= first]
        return 200, matrix(*[({"i": str(i)}, points) for i in range(series)])

    return handler


def config(tmp_path, url, **detector):
    path = tmp_path / "config.yaml"
    data = {
        "datasource": {"url": url, "auth": {"type": "bearer", "token": SECRET}, "timeout": 2},
        "detectors": [{"name": "d", "query": "up", **detector}],
    }
    path.write_text(yaml.safe_dump(data))
    return str(path)


def check(path, capsys):
    code = main(["validate", "--config", path, "--check"])
    out = capsys.readouterr().out
    assert SECRET not in out
    return code, out


def test_validate_without_check_does_not_contact_the_store(tmp_path, capsys):
    assert main(["validate", "--config", config(tmp_path, "http://127.0.0.1:1")]) == 0
    assert capsys.readouterr().out == "ok: 1 detector(s)\n"


def test_enough_history(fake_prom, tmp_path, capsys):
    fake_prom.handler = store(8 * 86400)
    code, out = check(config(tmp_path, fake_prom.url), capsys)
    assert code == 0, out
    assert "1 series now (cap 100)" in out
    assert "history covers the 7201 samples (5d at 1m)" in out


def test_short_history_warns_with_a_start_time(fake_prom, tmp_path, capsys):
    fake_prom.handler = store(86400)
    code, out = check(config(tmp_path, fake_prom.url), capsys)
    assert code == 0, out
    assert "short history: 0 of 1 series" in out
    assert "starts scoring around 20" in out
    assert "backfill 7d replays" not in out  # the backfill is long enough, the store is not


def test_backfill_shorter_than_the_model_needs(fake_prom, tmp_path, capsys):
    fake_prom.handler = store(30 * 86400)
    path = config(tmp_path, fake_prom.url, model="seasonal")  # default backfill 1d
    code, out = check(path, capsys)
    assert code == 0, out
    assert "backfill 1d replays 1441 samples" in out
    assert "history covers" in out  # raising the backfill is enough


def test_series_over_the_cap(fake_prom, tmp_path, capsys):
    fake_prom.handler = store(8 * 86400, series=3)
    path = config(tmp_path, fake_prom.url, max_series=2, model={"kind": "static", "upper": 9})
    code, out = check(path, capsys)
    assert code == 0, out
    assert "3 series now, only 2 are kept" in out


def test_no_series_blocks(fake_prom, tmp_path, capsys):
    fake_prom.handler = lambda p, q: (200, vector() if p.endswith("/query") else matrix())
    code, out = check(config(tmp_path, fake_prom.url), capsys)
    assert code == 1
    assert "returns no series" in out


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        (401, f"bad token {SECRET}", "HTTP 401: check datasource.auth"),
        (403, "forbidden", "HTTP 403: check datasource.auth"),
        (404, "not found", "check datasource.url and datasource.path_prefix"),
        (400, "unsupported path requested", "datasource.path_prefix"),
        (400, f"parse error near {SECRET}", "query failed: HTTP 400: parse error near ***"),
    ],
)
def test_http_failures(fake_prom, tmp_path, capsys, status, error, expected):
    fake_prom.handler = lambda p, q: (status, {"status": "error", "error": error})
    code, out = check(config(tmp_path, fake_prom.url), capsys)
    assert code == 1
    assert expected in out


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:1", "connection refused"),
        ("http://no-such-host.invalid", "(DNS)"),
    ],
)
def test_unreachable(tmp_path, capsys, url, expected):
    code, out = check(config(tmp_path, url), capsys)
    assert code == 1
    assert expected in out


def test_tls_against_a_plain_port(fake_prom, tmp_path, capsys):
    code, out = check(config(tmp_path, fake_prom.url.replace("http:", "https:")), capsys)
    assert code == 1
    assert "TLS failed" in out


def test_invalid_config_with_check_does_not_quote_secrets(tmp_path, capsys):
    path = tmp_path / "bad.yaml"
    path.write_text(
        f"datasource: {{url: 'http://x', auth: {{type: basic, password: {SECRET}}}}}\n"
        "detectors: [{name: d, query: up}]\n"
    )
    assert main(["validate", "--config", str(path), "--check"]) == 2
    err = capsys.readouterr().err
    assert "needs username" in err and SECRET not in err


@pytest.mark.parametrize(
    ("model", "needed"),
    [
        ("ensemble", 7201),
        ("seasonal", 2873),
        ({"kind": "static", "upper": 1}, 1),
    ],
)
def test_samples_needed_at_one_minute(model, needed):
    detector = {"name": "d", "query": "up", "model": model}
    cfg = Config.model_validate({"datasource": {"url": "http://x"}, "detectors": [detector]})
    (st,) = Runner(cfg, client=None).states
    assert samples_needed(st) == needed
