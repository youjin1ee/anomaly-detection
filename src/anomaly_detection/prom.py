"""Minimal client for the Prometheus HTTP API (query and query_range)."""

from __future__ import annotations

import base64
import math
import ssl
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from .config import DatasourceConfig
from .mcp_metrics import MAX_POINTS, MetricsRpc, QueryError

LabelKey = tuple[tuple[str, str], ...]
Matrix = dict[LabelKey, list[tuple[float, float]]]


@dataclass(frozen=True)
class InstantSample:
    labels: LabelKey
    timestamp: float
    value: float


def label_key(metric: dict[str, str]) -> LabelKey:
    # __name__ cannot be a label in the output exposition, and aggregated queries rarely
    # have it anyway.
    return tuple(sorted((k, v) for k, v in metric.items() if k != "__name__"))


def _to_float(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return None
    try:
        v = float(raw)
    except (OverflowError, ValueError):
        return None
    # NaN and Inf are "no value" for our purposes: feeding them to a model would poison it.
    return v if math.isfinite(v) else None


def _items(data: dict, kind: str) -> Iterator[tuple[LabelKey, dict]]:
    if not isinstance(data, dict) or data.get("resultType") != kind:
        raise QueryError(f"expected a {kind} result")
    if not isinstance(data.get("result"), list):
        raise QueryError("missing query result")
    seen = set()
    for item in data["result"]:
        metric = item.get("metric") if isinstance(item, dict) else None
        if not isinstance(metric, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in metric.items()
        ):
            raise QueryError("malformed series labels")
        key = label_key(metric)
        if key in seen:
            raise QueryError("ambiguous series labels after removing __name__")
        seen.add(key)
        yield key, item


def _point(pair: object) -> tuple[float, float | None]:
    if not isinstance(pair, list) or len(pair) != 2:
        raise QueryError("expected a timestamp and a value")
    ts = _to_float(pair[0])
    if ts is None:
        raise QueryError("invalid sample timestamp")
    return ts, _to_float(pair[1])


def parse_matrix(data: dict) -> dict[LabelKey, list[tuple[float, float]]]:
    """Read a Prometheus matrix, shared by live queries and offline replays."""
    result = {}
    for key, item in _items(data, "matrix"):
        if not isinstance(item.get("values"), list):
            raise QueryError("missing range samples")
        points = {}
        for pair in item["values"]:
            ts, value = _point(pair)
            if ts in points:
                raise QueryError("ambiguous values for one timestamp")
            points[ts] = value
        result[key] = sorted((ts, v) for ts, v in points.items() if v is not None)
    return result


def _build_verify(cfg: DatasourceConfig) -> ssl.SSLContext | bool:
    tls = cfg.tls
    if tls.insecure_skip_verify:
        return False
    if tls.ca_file or tls.cert_file:
        ctx = ssl.create_default_context(cafile=str(tls.ca_file) if tls.ca_file else None)
        if tls.cert_file:
            ctx.load_cert_chain(str(tls.cert_file), str(tls.key_file) if tls.key_file else None)
        return ctx
    return True


class PromClient:
    def __init__(self, cfg: DatasourceConfig, transport: httpx.BaseTransport | None = None):
        self._cfg = cfg
        headers = dict(cfg.headers)
        auth: httpx.Auth | None = None
        # What a store might echo back in an error body.
        secrets = list(cfg.headers.values())
        for name, value in cfg.headers.items():
            if name.lower() == "authorization":  # a store may echo the credential alone
                secrets.append(value.split(None, 1)[-1] if value else "")
        basic: tuple[str, str] | None = None
        if cfg.auth.type == "bearer" and cfg.protocol != "mcp":
            secrets.append(cfg.auth.resolve_token())
            headers["Authorization"] = f"Bearer {secrets[-1]}"
        elif cfg.auth.type == "basic":
            basic = (cfg.auth.username or "", cfg.auth.resolve_password())
        # httpx logs every request URL, so credentials in it must travel as auth instead.
        parts = urlsplit(cfg.api_base)
        userinfo, _, host = parts.netloc.rpartition("@")
        self._base = urlunsplit(parts._replace(netloc=host))
        if userinfo:
            user, _, password = userinfo.partition(":")
            secrets.append(password)
            basic = basic or (unquote(user), unquote(password))
        if basic:
            auth = httpx.BasicAuth(*basic)
            # with no password the user name is the token
            secrets += [basic[1] or basic[0], base64.b64encode(":".join(basic).encode()).decode()]
        self._secrets = sorted(filter(None, secrets), key=len, reverse=True)
        self._http = httpx.Client(
            headers=headers,
            auth=auth,
            timeout=cfg.timeout,
            verify=_build_verify(cfg) if transport is None else True,
            transport=transport,
            trust_env=cfg.protocol != "mcp",
        )
        self._rpc = MetricsRpc(cfg, self._http) if cfg.protocol == "mcp" else None

    def _scrub(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def close(self) -> None:
        self._http.close()

    def _get(self, path: str, params: dict[str, str | float]) -> dict:
        url = f"{self._base}{path}"
        try:
            # POST would allow longer queries, but GET is accepted by every compatible store.
            resp = self._http.get(url, params=params)
        except httpx.HTTPError as exc:
            detail = self._scrub(str(exc))
            raise QueryError(f"request failed: {exc.__class__.__name__}: {detail}") from exc
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code != 200 or not isinstance(body, dict) or body.get("status") != "success":
            # raw text only when it is not JSON: in JSON a secret may be escaped
            if isinstance(body, dict):
                detail = body.get("error")
            else:
                detail = resp.text if body is None else None
            if not isinstance(detail, str):  # printed as an object, a secret is escaped
                detail = "no error message"
            # Mask before cutting, so that no half of a secret is left over.
            raise QueryError(f"HTTP {resp.status_code}: {self._scrub(str(detail))[:200]}")
        if not isinstance(body.get("data"), dict):
            raise QueryError("missing query response data")
        return body["data"]

    def query_instant(self, query: str, ts: float) -> list[InstantSample]:
        """Instant query at ts. An empty list means the query matched nothing."""
        if self._rpc is not None:
            matrix = self.query_range(query, ts, ts, 60)
            return [
                InstantSample(key, ts, points[0][1]) for key, points in matrix.items() if points
            ]
        data = self._get("/query", {"query": query, "time": ts})
        out: list[InstantSample] = []
        for key, item in _items(data, "vector"):
            ts, value = _point(item.get("value"))
            if value is None:
                continue
            out.append(InstantSample(key, ts, value))
        return out

    def query_pair(
        self, query: str, clock: str, start: float, end: float, step: float
    ) -> tuple[Matrix, Matrix]:
        """Return values and source times from the same MCP request per chunk."""
        if self._rpc is None or not clock:
            raise QueryError("paired queries need MCP and a source clock")
        marker = "anomaly_sample_part"

        def tag(expr: str, part: str) -> str:
            # Append the previous label value so a conflicting series cannot
            # silently collapse onto another one when adding/removing the tag.
            return f'label_replace(({expr}), "{marker}", "{part}$1", "{marker}", "(.*)")'

        expr = tag(query, "value") + " or " + tag(clock, "timestamp")
        values: Matrix = {}
        clocks: Matrix = {}
        for labels, points in self.query_range(expr, start, end, step).items():
            fields = dict(labels)
            part = fields.pop(marker, None)
            if part not in ("value", "timestamp"):
                raise QueryError("missing or conflicting paired query label")
            target = values if part == "value" else clocks
            target[label_key(fields)] = points
        return values, clocks

    def query_range(
        self, query: str, start: float, end: float, step: float
    ) -> dict[LabelKey, list[tuple[float, float]]]:
        """Range query split into chunks that respect the server's point limit.

        Points are returned sorted by time per series. Missing points stay missing.
        """
        if not math.isfinite(step) or step <= 0:
            raise QueryError("invalid query step")
        count = self._cfg.max_points_per_request
        if self._rpc is not None:
            if not 15 <= step <= 86400:
                raise QueryError("MCP step outside supported range")
            count = min(count, MAX_POINTS, math.floor(86400 / step) + 1)
        chunk_seconds = step * (count - 1)
        result: dict[LabelKey, list[tuple[float, float]]] = {}
        cursor = start
        while cursor <= end:
            chunk_end = min(end, cursor + chunk_seconds)
            if self._rpc is not None:
                data = self._rpc.query(query, cursor, chunk_end, step)
            else:
                data = self._get(
                    "/query_range",
                    {"query": query, "start": cursor, "end": chunk_end, "step": step},
                )
            for key, points in parse_matrix(data).items():
                result.setdefault(key, []).extend(points)
            cursor = chunk_end + step
        for points in result.values():
            points.sort()
        return result
