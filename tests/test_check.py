import re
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
    path = config(tmp_path, fake_prom.url, model="seasonal", backfill="1d")
    code, out = check(path, capsys)
    assert code == 0, out
    assert "backfill 1d replays 1441 samples" in out
    assert "a longer backfill is enough" in out
    assert "short history: 0 of 1 series" in out  # with the backfill as it is


def test_series_over_the_cap(fake_prom, tmp_path, capsys):
    fake_prom.handler = store(8 * 86400, series=3)
    path = config(tmp_path, fake_prom.url, max_series=2, model={"kind": "static", "upper": 9})
    code, out = check(path, capsys)
    assert code == 0, out
    assert "3 series now, only 2 are kept" in out


def test_readiness_is_about_the_series_the_cap_keeps(fake_prom, tmp_path, capsys):
    short, long = store(3600, series=2), store(8 * 86400, series=2)

    def handler(path, q):
        status, body = long(path, q)
        if path.endswith("/query_range"):  # series 0 is new, series 1 is not
            body["data"]["result"][0] = short(path, q)[1]["data"]["result"][0]
        return status, body

    fake_prom.handler = handler
    code, out = check(config(tmp_path, fake_prom.url, max_series=1), capsys)
    assert code == 0, out
    assert "short history: 0 of 1 series" in out


def test_series_with_history_only_count_toward_the_total_cap(fake_prom, tmp_path, capsys):
    history = store(8 * 86400, series=2)
    fake_prom.handler = lambda p, q: history(p, q) if p.endswith("_range") else (200, vector())
    path = config(tmp_path, fake_prom.url)
    with open(path, "a") as f:
        f.write("defaults: {max_series_total: 1}\n")
    code, out = check(path, capsys)
    assert code == 0, out
    assert "2 series over all detectors, only 1 are kept" in out


def test_store_that_refuses_more_than_the_backfill_still_passes(fake_prom, tmp_path, capsys):
    history = store(8 * 86400)

    def handler(path, q):
        if path.endswith("_range") and float(q["end"]) - float(q["start"]) > 1.5 * 86400:
            return 400, {"status": "error", "error": "range too long"}
        return history(path, q)

    fake_prom.handler = handler
    code, out = check(config(tmp_path, fake_prom.url, backfill="1d"), capsys)
    assert code == 0, out
    assert "short history: 0 of 1 series" in out


def test_series_that_ended_before_the_backfill_window_is_not_counted(fake_prom, tmp_path, capsys):
    def handler(path, q):
        if path.endswith("/query"):
            return 200, vector()
        start, last = float(q["start"]), time.time() - 600
        ticks = [start + k * 60 for k in range(int((last - start) / 60) + 1)]
        return 200, matrix(({"i": "0"}, [(t, "1") for t in ticks]))

    fake_prom.handler = handler
    path = config(tmp_path, fake_prom.url, model="seasonal", backfill="5m")
    code, out = check(path, capsys)
    assert code == 1
    assert "returns no series" in out


def test_start_estimate_counts_only_what_the_backfill_replays(fake_prom, tmp_path, capsys):
    def handler(path, q):
        now = time.time()
        if path.endswith("/query"):
            return 200, vector(({"i": "0"}, float(q["time"]), "1"))
        start, end = float(q["start"]), float(q["end"])
        ticks = [start + k * 60 for k in range(int((end - start) / 60) + 1)]
        # one day of full history, then a sample every 20 minutes
        kept = [t for t in ticks if now - 2 * 86400 < t < now - 86400 - 60 or int(t / 60) % 20 == 0]
        return 200, matrix(({"i": "0"}, [(t, "1") for t in kept if t > now - 2 * 86400]))

    fake_prom.handler = handler
    code, out = check(config(tmp_path, fake_prom.url, model="seasonal", backfill="1d"), capsys)
    assert code == 0, out
    assert re.search(r"the next longest has 7[23]\.", out), out


def test_refused_backfill_range_blocks_even_if_a_wider_one_answers(fake_prom, tmp_path, capsys):
    history = store(8 * 86400)

    def handler(path, q):
        if path.endswith("_range") and float(q["end"]) - float(q["start"]) < 1.5 * 86400:
            return 400, {"status": "error", "error": "refused"}
        return history(path, q)

    fake_prom.handler = handler
    code, out = check(config(tmp_path, fake_prom.url, backfill="1d"), capsys)
    assert code == 1
    assert "history: query failed: HTTP 400: refused" in out


def test_series_only_a_longer_look_finds_do_not_count(fake_prom, tmp_path, capsys):
    def handler(path, q):
        wide = path.endswith("_range") and float(q["end"]) - float(q["start"]) > 1.5 * 86400
        if wide:
            return store(8 * 86400)(path, q)
        return 200, matrix() if path.endswith("_range") else vector()

    fake_prom.handler = handler
    code, out = check(config(tmp_path, fake_prom.url, backfill="1d"), capsys)
    assert code == 1
    assert "returns no series" in out


def test_live_series_without_history_is_not_ready(fake_prom, tmp_path, capsys):
    history = store(8 * 86400)
    live = store(0, series=2)
    fake_prom.handler = lambda p, q: history(p, q) if p.endswith("_range") else live(p, q)
    code, out = check(config(tmp_path, fake_prom.url), capsys)
    assert code == 0, out
    assert "short history: 1 of 2 series" in out


def test_longer_backfill_advice_follows_the_series_it_would_keep(fake_prom, tmp_path, capsys):
    history = store(8 * 86400, series=2)

    def handler(path, q):
        status, body = history(path, q)
        if path.endswith("_range"):
            first, second = body["data"]["result"]
            if float(q["end"]) - float(q["start"]) <= 1.5 * 86400:
                body["data"]["result"] = [second]
            else:  # a longer look also finds series 0, which sorts first and is nearly empty
                first["values"] = first["values"][-3:]
        return status, body

    fake_prom.handler = handler
    path = config(tmp_path, fake_prom.url, model="seasonal", backfill="1d", max_series=1)
    code, out = check(path, capsys)
    assert code == 0, out
    assert "a longer backfill is enough" not in out


def test_no_longer_backfill_advice_when_the_longer_look_finds_nothing(fake_prom, tmp_path, capsys):
    history = store(8 * 86400)

    def handler(path, q):
        if path.endswith("/query"):
            return 200, vector()
        if float(q["end"]) - float(q["start"]) > 1.5 * 86400:
            return 200, matrix()
        return history(path, q)

    fake_prom.handler = handler
    code, out = check(config(tmp_path, fake_prom.url, model="seasonal", backfill="1d"), capsys)
    assert code == 0, out
    assert "a longer backfill is enough" not in out


def test_stale_after_shorter_than_interval_blocks(fake_prom, tmp_path, capsys):
    fake_prom.handler = store(8 * 86400)
    code, out = check(config(tmp_path, fake_prom.url, stale_after="30s"), capsys)
    assert code == 1
    assert "stale_after is shorter than interval" in out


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
