"""Read-only client for a stateless MCP query_metrics endpoint with bounded series replies."""

from __future__ import annotations

import json
import math
import threading
import time
from typing import Any

import httpx

from .config import DatasourceConfig

MAX_POINTS = 60
MAX_BYTES = 2 * 1024 * 1024


class QueryError(Exception):
    """The data source could not answer. Missing observations must never count as zero."""


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise QueryError("duplicate field in metrics response")
    return fields


def _failed(body: dict) -> bool:
    return (
        bool(body.get("isError") or body.get("error") or body.get("errors"))
        or body.get("success") is False
        or body.get("status") in ("error", "failed")
        or bool(body.get("tool_error") or body.get("query_errors"))
    )


def _payload(body: Any, request_id: int) -> dict:
    if (
        not isinstance(body, dict)
        or body.get("jsonrpc") != "2.0"
        or type(body.get("id")) is not int
        or body["id"] != request_id
        or "error" in body
    ):
        raise QueryError("bad metrics RPC reply")
    data = body.get("result")
    if not isinstance(data, dict) or _failed(data):
        raise QueryError("metrics tool failed")
    if data.get("structuredContent") is not None:
        data = data["structuredContent"]
    elif "content" in data:
        blocks = data["content"]
        if (
            not isinstance(blocks, list)
            or len(blocks) != 1
            or not isinstance(blocks[0], dict)
            or blocks[0].get("type") != "text"
            or not isinstance(blocks[0].get("text"), str)
        ):
            raise QueryError("expected one JSON metrics block")
        data = json.loads(blocks[0]["text"], object_pairs_hook=_unique_fields)
    if not isinstance(data, dict) or _failed(data):
        raise QueryError("malformed metrics payload")
    return data


def _matrix(data: dict, start: int, end: int, step: int, wanted: int) -> dict:
    series = data.get("series")
    if (
        data.get("result_type") != "matrix"
        or not isinstance(series, list)
        or data.get("truncated")
        or type(data.get("series_total")) is not int
        or data["series_total"] != len(series)
        or (data.get("no_series") and series)
        or data.get("step_sec") != step
    ):
        raise QueryError("partial or incompatible metrics result")
    rows = []
    for row in series:
        if not isinstance(row, dict) or _failed(row):
            raise QueryError("invalid metrics series")
        points = row.get("points")
        if points is None and "ts" in row and "value" in row:
            points = [[row["ts"], row["value"]]]
        if (
            not isinstance(points, list)
            or type(row.get("samples")) is not int
            or row["samples"] != len(points)
        ):
            raise QueryError("the tool summarized the requested points")
        keep = []
        seen = set()
        for point in points:
            if (
                not isinstance(point, list)
                or len(point) != 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in point)
                or not all(math.isfinite(v) for v in point)
            ):
                raise QueryError("invalid metrics point")
            tick = point[0]
            if not start <= tick <= end or (tick - start) % step or tick in seen:
                raise QueryError("ambiguous or off-grid timestamp")
            seen.add(tick)
            if tick >= wanted:
                keep.append(point)
        rows.append({"metric": row.get("metric"), "values": keep})
    return {"resultType": "matrix", "result": rows}


class MetricsRpc:
    """All detectors share one pace limit, including while loading history."""

    def __init__(self, cfg: DatasourceConfig, http: httpx.Client):
        self.cfg = cfg
        self.http = http
        self._lock = threading.Lock()
        self._next = 0.0
        self._seq = 0

    def _request_id(self) -> int:
        with self._lock:
            delay = self._next - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self._next = time.monotonic() + 0.5
            self._seq += 1
            return self._seq

    def query(self, expr: str, start: float, end: float, step: float) -> dict:
        # An instant request can ignore the end time. Ask for two grid points
        # on a one-point request, and discard the extra point unconditionally.
        if not all(math.isfinite(t) and t == int(t) for t in (start, end, step)):
            raise QueryError("MCP needs whole seconds")
        wanted = int(start)
        a, b, stride = int(start), int(end), int(step)
        if a == b:
            a -= stride
        if not 0 < b - a <= 86400 or stride < 15 or (b - a) % stride:
            raise QueryError("invalid MCP query window")
        request_id = self._request_id()
        arguments = {"query": expr, "start": str(a), "end": str(b), "step": str(stride)}
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": "query_metrics", "arguments": arguments},
        }
        headers = {}
        try:
            if self.cfg.auth.type == "bearer":
                token = self.cfg.auth.resolve_token()
                if not token:
                    raise QueryError("missing metrics token")
                headers["Authorization"] = f"Bearer {token}"
            with self.http.stream("POST", self.cfg.url, json=payload, headers=headers) as response:
                if response.status_code != 200:
                    raise QueryError(f"metrics HTTP {response.status_code}")
                buf = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(buf) + len(chunk) > MAX_BYTES:
                        raise QueryError("metrics response too large")
                    buf.extend(chunk)
            data = _payload(json.loads(buf, object_pairs_hook=_unique_fields), request_id)
            if data.get("query", expr) != expr:
                raise QueryError("metrics query mismatch")
            return _matrix(data, a, b, stride, wanted)
        except (ValueError, RecursionError, OverflowError, OSError, httpx.HTTPError):
            # Neither server errors, credentials nor filter expressions belong in logs.
            raise QueryError("metrics request failed") from None
