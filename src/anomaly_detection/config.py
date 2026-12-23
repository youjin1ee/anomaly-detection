"""YAML configuration: one data source, many detectors."""

from __future__ import annotations

import math
import os
import re
from difflib import get_close_matches
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

_DURATION_RE = re.compile(r"^(\d+)\s*(s|m|h|d|w)$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_LINE_BREAKS = "\r\n\0\v\f"  # what the HTTP library refuses in a header value


def parse_duration(value: Any) -> float:
    """Accept seconds as a number or strings such as 30s, 5m, 6h, 7d, 2w."""
    if isinstance(value, bool):
        raise ValueError("duration must be a number or a string such as '5m'")
    if isinstance(value, int | float):
        if value <= 0 or not math.isfinite(value):
            raise ValueError("duration must be positive")
        return float(value)
    if isinstance(value, str):
        match = _DURATION_RE.match(value.strip())
        if match and int(match.group(1)) > 0:
            return float(int(match.group(1)) * _UNIT_SECONDS[match.group(2)])
    raise ValueError("invalid duration; use seconds or forms like 30s, 5m, 6h, 7d")


def _expand_env(node: Any) -> Any:
    """Replace ${VAR} in strings. Only used for the datasource section, because PromQL
    queries may legitimately contain dollar signs."""
    if isinstance(node, str):

        def sub(m: re.Match[str]) -> str:
            name = m.group(1)
            if name not in os.environ:
                raise ValueError(f"environment variable {name} is not set")
            return os.environ[name]

        return _ENV_RE.sub(sub, node)
    if isinstance(node, dict):
        return {k: _expand_env(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_expand_env(v) for v in node]
    return node


def _read_secret(path: Path, field: str) -> str:
    try:
        return path.read_text().strip()
    except OSError as exc:  # the path is left out: it may be a token pasted into the wrong field
        raise OSError(f"cannot read datasource.auth.{field}: {exc.strerror}") from None


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AuthConfig(_Strict):
    type: Literal["none", "bearer", "basic"] = "none"
    token: str | None = None
    token_file: Path | None = None
    username: str | None = None
    password: str | None = None
    password_file: Path | None = None

    @model_validator(mode="after")
    def _check(self) -> AuthConfig:
        if self.type == "bearer" and not (self.token or self.token_file):
            raise ValueError("bearer auth needs token or token_file")
        if self.type == "basic" and not (
            self.username and (self.password is not None or self.password_file)
        ):
            raise ValueError("basic auth needs username and password or password_file")
        return self

    def resolve_token(self) -> str:
        if self.token_file:
            token = _read_secret(self.token_file, "token_file")
            # The HTTP library quotes a refused header in a form that masking does not match.
            if any(c in token for c in _LINE_BREAKS):
                raise ValueError("datasource.auth.token_file has a line break inside the token")
            return token
        return self.token or ""

    def resolve_password(self) -> str:
        if self.password_file:
            return _read_secret(self.password_file, "password_file")
        return self.password or ""


class TLSConfig(_Strict):
    ca_file: Path | None = None
    cert_file: Path | None = None
    key_file: Path | None = None
    insecure_skip_verify: bool = False


class DatasourceConfig(_Strict):
    url: str
    protocol: Literal["prometheus", "mcp"] = "prometheus"
    # Everything between the base URL and /api/v1, for example /select/0/prometheus for a
    # VictoriaMetrics cluster vmselect, or /prometheus for Mimir.
    path_prefix: str = ""
    auth: AuthConfig = Field(default_factory=AuthConfig)
    # Extra request headers, for example X-Scope-OrgID for Mimir or Cortex tenants.
    headers: dict[str, str] = Field(default_factory=dict)
    tls: TLSConfig = Field(default_factory=TLSConfig)
    timeout: float = 30.0
    # Upper bound of points per query_range request. Prometheus rejects more than 11000.
    max_points_per_request: int = Field(default=10000, ge=10, le=11000)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        # An unencoded / ? # in a password moves the rest of it into the path, where it is printed.
        bad = "url cannot be parsed: percent-encode special characters in user name and password"
        try:
            parts = urlsplit(v)
            _ = parts.port
        except ValueError:
            raise ValueError(bad) from None
        if "@" in parts.path + parts.query + parts.fragment:
            raise ValueError(bad)
        return v.rstrip("/")

    @field_validator("path_prefix")
    @classmethod
    def _prefix(cls, v: str) -> str:
        v = v.strip()
        if not v:
            return ""
        return "/" + v.strip("/")

    @model_validator(mode="after")
    def _transport(self) -> DatasourceConfig:
        # The HTTP library rejects these only when sending, and quotes the value in its error.
        values = {f"headers.{name}": value for name, value in self.headers.items()}
        if self.auth.type == "bearer" and self.auth.token:
            values["auth.token"] = self.auth.token
        for name, value in values.items():
            if value != value.strip() or any(c in value for c in _LINE_BREAKS):
                raise ValueError(f"{name} has a line break or surrounding white space")
        if self.protocol == "mcp":
            if self.path_prefix:
                raise ValueError("use the full MCP endpoint URL and omit path_prefix")
            if self.tls.insecure_skip_verify:
                raise ValueError("MCP requires TLS verification")
            parts = urlsplit(self.url)
            if not parts.hostname or parts.username is not None or parts.query or parts.fragment:
                raise ValueError("MCP needs an endpoint without user info, query or fragment")
            if parts.scheme != "https" and (self.auth.type != "none" or self.headers):
                raise ValueError("use https:// for authenticated MCP requests")
        return self

    @property
    def api_base(self) -> str:
        return f"{self.url}{self.path_prefix}/api/v1"


class ModelConfig(_Strict):
    kind: str = "seasonal"
    # Free-form parameters validated by the model implementation itself, so that new model
    # kinds can be added without touching this file.
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _shorthand(cls, v: Any) -> Any:
        # `model: rcf` and flat parameters next to `kind` are accepted.
        if isinstance(v, str):
            return {"kind": v}
        if isinstance(v, dict) and "params" not in v:
            return {
                "kind": v.get("kind", "seasonal"),
                "params": {k: x for k, x in v.items() if k != "kind"},
            }
        return v


class ToleranceConfig(_Strict):
    # Deviations from the expected value that are ignored: absolute amount and/or a ratio of
    # the expected value (same idea as ignoreNearExpected in AMP).
    amount: float = Field(default=0.0, ge=0)
    ratio: float = Field(default=0.0, ge=0)


class DetectorConfig(_Strict):
    name: str
    query: str
    # Optional query for the original observation time in Unix seconds. Use it
    # with stores that timestamp a lookback value at the time of evaluation.
    timestamp_query: str | None = Field(default=None, min_length=1)
    # One MCP request can carry both matrices when the endpoint supports label_replace.
    pair_queries: bool = Field(default=False, strict=True)
    max_sample_age: float | None = None
    interval: float | None = None
    direction: Literal["above", "below", "both"] = "both"
    # No model section: the ensemble chosen in docs/results/m7-final-select.md. A model section
    # with parameters but no kind keeps meaning seasonal.
    model: ModelConfig = Field(default_factory=lambda: ModelConfig(kind="ensemble"))
    warmup_samples: int | None = Field(default=None, ge=1)
    # Apply a consecutive-sample check after the guards, for instant-query consumers.
    confirm_samples: int = Field(default=1, strict=True, ge=1, le=60)
    # Absolute floor: when the expected value is below this, scores are suppressed
    # (low traffic protection). A drop from a large expected value to zero is still scored.
    min_expected: float = 0.0
    tolerance: ToleranceConfig = Field(default_factory=ToleranceConfig)
    backfill: float | None = None
    max_series: int | None = Field(default=None, ge=1)
    # Series that stop appearing are forgotten after this long.
    stale_after: float | None = None

    @model_validator(mode="after")
    def _flat_rise_confirmation(self) -> DetectorConfig:
        if (
            self.model.kind == "ensemble"
            and "flat_rise_delta" in self.model.params
            and self.confirm_samples < 2
        ):
            raise ValueError("flat_rise_delta requires confirm_samples >= 2")
        return self

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not re.match(r"^[A-Za-z0-9_.:-]+$", v):
            raise ValueError("detector name may only contain letters, digits and _ . : -")
        return v

    @field_validator("interval", "backfill", "stale_after", "max_sample_age", mode="before")
    @classmethod
    def _dur(cls, v: Any) -> float | None:
        return None if v is None else parse_duration(v)


class ServerConfig(_Strict):
    listen: str = "0.0.0.0:8080"


ENSEMBLE_BACKFILL = 7 * 86400.0  # warm-up 2 days + calibration 3 days + margin
SEASONAL_BACKFILL = 15 * 86400.0  # the weekly pattern needs 14 days + margin


class Defaults(_Strict):
    interval: float = 60.0
    # None: 7 days for an ensemble detector (it needs 5 days before its first score), 15 days
    # for seasonal (weekly pattern), 1 day for the rest.
    backfill: float | None = None
    max_series_per_detector: int = Field(default=100, ge=1)
    max_series_total: int = Field(default=500, ge=1)
    stale_after_intervals: int = Field(default=30, ge=1)

    @field_validator("interval", "backfill", mode="before")
    @classmethod
    def _dur(cls, v: Any) -> float | None:
        return None if v is None else parse_duration(v)


class Config(_Strict):
    datasource: DatasourceConfig
    server: ServerConfig = Field(default_factory=ServerConfig)
    defaults: Defaults = Field(default_factory=Defaults)
    detectors: list[DetectorConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> Config:
        if self.datasource.protocol == "mcp":
            for d in self.detectors:
                if not d.timestamp_query or not d.timestamp_query.strip():
                    raise ValueError("MCP metrics require timestamp_query")
                step = self.interval_of(d)
                if not 15 <= step <= 86400 or not step.is_integer():
                    raise ValueError("MCP interval must be 15 to 86400 whole seconds")
        elif any(d.pair_queries for d in self.detectors):
            raise ValueError("pair_queries requires MCP")
        names = [d.name for d in self.detectors]
        dup = {n for n in names if names.count(n) > 1}
        if dup:
            raise ValueError(f"duplicate detector names: {sorted(dup)}")
        return self

    # Resolved per-detector settings, so callers never deal with None defaults.
    def interval_of(self, d: DetectorConfig) -> float:
        return d.interval or self.defaults.interval

    def backfill_of(self, d: DetectorConfig) -> float:
        if d.backfill is not None:
            return d.backfill
        if self.defaults.backfill is not None:
            return self.defaults.backfill
        by_kind = {"ensemble": ENSEMBLE_BACKFILL, "seasonal": SEASONAL_BACKFILL}
        return by_kind.get(d.model.kind, 86400.0)

    def max_series_of(self, d: DetectorConfig) -> int:
        return d.max_series or self.defaults.max_series_per_detector

    def stale_after_of(self, d: DetectorConfig) -> float:
        return d.stale_after or self.interval_of(d) * self.defaults.stale_after_intervals


class ConfigError(ValueError):
    """Why the file is invalid. Never quotes it: it may hold tokens and passwords."""


def _key(part: int | str, parent: int | str) -> str:
    """One step of an error location. A secret can end up as a key (`{token:abc}`,
    `headers: {abc}`), so only field names and near misses of them are shown."""
    if isinstance(part, int):  # detectors is the only list; elsewhere an integer is a key
        return str(part) if parent == "detectors" else "<key>"
    name, colon, _ = part.partition(":")
    models = (Config, Defaults, ServerConfig, DatasourceConfig, AuthConfig, TLSConfig)
    models += (DetectorConfig, ModelConfig, ToleranceConfig)
    fields = {field for model in models for field in model.model_fields}
    if not (re.fullmatch(r"[a-z_]+", name) and get_close_matches(name, fields, 1, 0.8)):
        return "<key>"
    return name + ("..." if colon else "")


def _yaml_reason(exc: yaml.MarkedYAMLError, text: str) -> str:
    mark = exc.problem_mark or exc.context_mark
    if not mark:
        return "YAML error"
    # PyYAML quotes pieces of the file (tags, aliases) in some messages.
    problem = re.sub(r"'.*'|\".*\"", "...", exc.problem or "")
    known = {*DatasourceConfig.model_fields, *AuthConfig.model_fields, *TLSConfig.model_fields}
    start = exc.context_mark or mark
    lines = text.splitlines()
    field = re.match(r"\s*(\w+):", lines[start.line]) if start.line < len(lines) else None
    where = f" in {field[1]}" if field and field[1] in known else ""
    return f"YAML error at line {mark.line + 1}{where}: {problem}"


def load_config(path: str | Path) -> Config:
    text = Path(path).read_text()
    try:
        raw = yaml.safe_load(text)
    except yaml.MarkedYAMLError as exc:
        raise ConfigError(_yaml_reason(exc, text)) from None
    except Exception as exc:  # tags such as !!int raise errors that quote the value
        raise ConfigError(f"YAML error: {type(exc).__name__}") from None
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")
    if "datasource" in raw:
        raw["datasource"] = _expand_env(raw["datasource"])
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        reasons = []
        for error in exc.errors(include_input=False):
            loc = error["loc"]
            where = ".".join(map(_key, loc, ("", *loc)))
            reasons.append(f"{where}: {error['msg']}" if where else error["msg"])
        raise ConfigError("; ".join(reasons)) from None
