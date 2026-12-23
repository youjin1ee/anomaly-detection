"""`validate --check`: ask the configured store what `run` would find there, without serving."""

from __future__ import annotations

import math
import socket
import ssl
import time
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit

import httpx

from .config import Config, DatasourceConfig
from .prom import PromClient, QueryError
from .runner import DetectorState, Runner, build_pipeline


def _public_url(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2], query="", fragment=""))


def _chain(exc: BaseException | None) -> Iterator[BaseException]:
    while exc is not None:
        yield exc
        exc = exc.__cause__ or exc.__context__


def _explain(exc: QueryError, ds: DatasourceConfig) -> str:
    """Why a query failed, in plain words."""
    text = str(exc)
    host = urlsplit(ds.url).hostname or ""
    where = _public_url(ds.url)
    causes = list(_chain(exc))
    if any(isinstance(c, socket.gaierror) for c in causes):
        return f"store not reachable: cannot resolve the host name {host!r} (DNS)"
    if any(isinstance(c, ConnectionRefusedError) for c in causes):
        hint = ""
        if host in ("localhost", "127.0.0.1", "::1"):
            hint = ". Inside a container, localhost is the container itself"
        return f"store not reachable: connection refused at {where}{hint}"
    if any(isinstance(c, ssl.SSLError) for c in causes):
        reason = next(str(c) for c in causes if isinstance(c, ssl.SSLError))
        return (
            f"store not reachable: TLS failed ({reason}). For a private CA set "
            "datasource.tls.ca_file"
        )
    if any(isinstance(c, httpx.TimeoutException) for c in causes):
        return f"store not reachable: no answer from {where} within {ds.timeout:g}s"
    status = text.split(":", 1)[0].removeprefix("metrics ").removeprefix("HTTP ")
    if status in ("401", "403"):
        return f"store answered HTTP {status}: check datasource.auth and datasource.headers"
    lower = text.lower()
    wrong_path = status in ("404", "200") or "unsupported path" in lower or "missing route" in lower
    if wrong_path and ds.protocol == "prometheus":
        return (
            f"store answered HTTP {status}, but there is no Prometheus API at "
            f"{_public_url(ds.api_base)}: check datasource.url and datasource.path_prefix"
        )
    return f"query failed: {' '.join(text.split())[:300]}"


def _span(seconds: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds / size:.1f}".removesuffix(".0") + unit
    return f"{seconds:g}s"


def samples_needed(st: DetectorState) -> int | None:
    """Gapless samples to the first score, asked of the model itself. None: not within 30 days."""
    pipe = build_pipeline(st.cfg, (), st.interval)
    try:
        remaining = pipe.training_samples_remaining
        if remaining is not None:  # ensemble: known without replaying
            return max(remaining + 1, st.cfg.warmup_samples or 0)
        for i in range(1, int(30 * 86400 / st.interval) + 2):
            # any non-flat signal will do: readiness depends on the count, not the values
            if pipe.update(i * st.interval, float(i % 17)) is not None:
                return i
        return None
    finally:
        pipe.close()


def _inactive(st: DetectorState) -> list[str]:
    pipe = build_pipeline(st.cfg, (), st.interval)
    try:
        return [name for name, on in pipe.components().items() if not on and name != "seasonal"]
    finally:
        pipe.close()


def check_detector(
    runner: Runner, st: DetectorState, client: PromClient, ds: DatasourceConfig, now: float
) -> tuple[list[tuple[str, str]], int]:
    """(lines to print, series that would be kept)."""
    end = math.floor(now / st.interval) * st.interval
    try:
        current = runner._current_samples(st, end)
    except QueryError as exc:
        return [("FAIL", _explain(exc, ds))], 0
    out = [("OK", "store reachable and the query is accepted")]

    need = samples_needed(st)
    if st.stale_after < st.interval and need != 1:
        why = "stale_after is shorter than interval: every model is dropped before its next sample"
        return [*out, ("FAIL", why)], 0
    replayed = math.floor(st.backfill / st.interval) + 1
    window = max(st.backfill, ((need or 1) - 1) * st.interval)

    def since(seconds: float) -> dict:
        return runner._history(st, math.floor((now - seconds) / st.interval) * st.interval, end)

    try:
        history = since(st.backfill)  # what `run` asks for
    except QueryError as exc:
        return [*out, ("FAIL", "history: " + _explain(exc, ds))], 0
    # A longer look only tells whether a longer backfill would help; a store may refuse it.
    longer = history
    if window > st.backfill:
        with suppress(QueryError):
            longer = since(window)

    def still_there(found: dict) -> dict:
        return {k: p for k, (p, _) in found.items() if end - p[-1][0] <= st.stale_after}

    alive = still_there(history)
    fresh = {s.labels for s in current if st.current(end, s.timestamp)}
    count = len(fresh)
    cap = st.max_series
    kept = min(len(fresh | alive.keys()), cap)  # backfill gives recent history a slot too
    if not count and not alive:
        why = "the query returns no series: check the metric and label names"
        if current:
            why = "every sample is older than max_sample_age: check timestamp_query"
        return [*out, ("FAIL", why)], 0
    if not count:
        out.append(("WARN", "no series has a fresh value right now"))
    elif count > cap:
        out.append(
            (
                "WARN",
                f"{count} series now, only {cap} are kept (max_series_per_detector): "
                "aggregate the query or raise the cap",
            )
        )
    else:
        out.append(("OK", f"{count} series now (cap {cap})"))
    for name in _inactive(st):
        out.append(("WARN", f"ensemble member {name} is off here (it needs a JVM)"))

    if need is None:
        out.append(("WARN", "this model gives no score within 30 days of samples"))
        return out, kept
    needed = f"{need} samples ({_span((need - 1) * st.interval)} at {_span(st.interval)})"
    if need > replayed:
        out.append(
            (
                "WARN",
                f"backfill {_span(st.backfill)} replays {replayed} samples, this model needs "
                f"{needed}: after every restart it gives no score until the rest arrives live. "
                f"Set backfill to more than {_span((need - 1) * st.interval)}",
            )
        )
    def replayable(found: dict) -> list[int]:
        # of the series `run` keeps: those with history first, then live ones without, by label
        keys = (sorted(found) + sorted(fresh - found.keys()))[:cap]
        return [len(found.get(key, ())) for key in keys]

    lengths = replayable(alive)
    ready = sum(n >= need for n in lengths)
    if lengths and ready == len(lengths):
        out.append(("OK", f"history covers the {needed} this model needs"))
        return out, kept
    wider = replayable(still_there(longer))
    if need > replayed and wider and all(n >= need for n in wider):
        out.append(("OK", "the store has that much history: a longer backfill is enough"))
    best = max((n for n in lengths if n < need), default=0)
    start = datetime.fromtimestamp(now + (need - best) * st.interval, UTC)
    out.append(
        (
            "WARN",
            f"short history: {ready} of {max(len(lengths), 1)} series have the {needed} this model "
            f"needs, the next longest has {best}. It starts scoring around "
            f"{start:%Y-%m-%d %H:%M} UTC if samples keep arriving",
        )
    )
    return out, kept


def check_store(config: Config) -> int:
    """Print one block per detector. 1 when something blocks `run` from ever scoring, else 0."""
    ds = config.datasource
    print(f"store: {_public_url(ds.url if ds.protocol == 'mcp' else ds.api_base)}")
    try:
        client = PromClient(ds)
    except (OSError, ValueError) as exc:  # unreadable token, password or certificate file
        print(f"  FAIL  cannot set up the client: {exc}")
        return 1
    runner = Runner(config, client)
    now = time.time()
    failed = warned = total = 0
    try:
        for st in runner.states:
            print(f"detector {st.cfg.name} ({st.cfg.model.kind})")
            lines, kept = check_detector(runner, st, client, ds, now)
            for level, message in lines:
                print(f"  {level:<4}  {message}")
            failed += any(level == "FAIL" for level, _ in lines)
            warned += any(level == "WARN" for level, _ in lines)
            total += kept
    finally:
        client.close()
    if total > config.defaults.max_series_total:
        warned += 1
        print(
            f"WARN  {total} series over all detectors, only {config.defaults.max_series_total} "
            "are kept (max_series_total)"
        )
    if failed:
        total = len(runner.states)
        print(f"check failed: {failed} of {total} detector(s) cannot work as set up")
        return 1
    print(f"check passed: {len(runner.states)} detector(s), {warned} warning(s)")
    return 0
