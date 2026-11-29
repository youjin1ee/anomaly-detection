"""How strongly a series repeats day by day, measured on the part the model may already see.

`daily_strength` is the correlation between the series and itself one day later, after
averaging into at most `BINS_PER_DAY` bins per day (so sample noise does not hide the pattern)
and removing the slow level (so a trend or level shift does not pass for a daily cycle).
Missing samples are skipped pairwise. Where the value cannot be trusted (under two days of
data, fewer than half a day of finite pairs, a flat series) the result is NaN, and every gate
treats NaN as not periodic.
"""

from __future__ import annotations

import numpy as np

BINS_PER_DAY = 48
MIN_BIN_SHARE = 0.5  # a bin needs this share of finite samples


def _bin_means(x: np.ndarray, block: int) -> np.ndarray:
    n = len(x) // block * block
    a = x[:n].reshape(-1, block)
    ok = np.isfinite(a)
    cnt = ok.sum(axis=1)
    out = np.where(ok, a, 0.0).sum(axis=1) / np.maximum(cnt, 1)
    return np.where(cnt >= max(1, MIN_BIN_SHARE * block), out, np.nan)


def _remove_level(b: np.ndarray, w: int) -> np.ndarray:
    """Subtract the trailing mean of the last `w` bins (one day), NaN where it has none."""
    ok = np.isfinite(b)
    cs = np.concatenate([[0.0], np.cumsum(np.where(ok, b, 0.0))])
    cn = np.concatenate([[0], np.cumsum(ok)])
    lo = np.maximum(np.arange(1, len(b) + 1) - w, 0)
    cnt = cn[1:] - cn[lo]
    mean = np.where(cnt > 0, (cs[1:] - cs[lo]) / np.maximum(cnt, 1), np.nan)
    return b - mean


def daily_strength(values: np.ndarray, spd: int, end: int | None = None, detrend: bool = True):
    """Day-lag correlation of `values[:end]` (samples per day `spd`), in [-1, 1] or NaN."""
    x = np.asarray(values[:end], dtype=float)
    block = max(1, spd // BINS_PER_DAY)
    lag = round(spd / block)
    if lag < 2 or len(x) < 2 * spd:
        return float("nan")
    b = _bin_means(x, block)
    if detrend:
        b = _remove_level(b, lag)[lag:]  # the first day has no level yet
    if len(b) <= lag:
        return float("nan")
    u, v = b[:-lag], b[lag:]
    ok = np.isfinite(u) & np.isfinite(v)
    if ok.sum() < lag // 2:  # at least half a day of pairs
        return float("nan")
    u, v = u[ok] - u[ok].mean(), v[ok] - v[ok].mean()
    den = float(np.sqrt((u * u).sum() * (v * v).sum()))
    if den <= 1e-12 * max(1.0, float(np.abs(x[np.isfinite(x)]).max(initial=0.0)) ** 2):
        return float("nan")
    return float((u * v).sum() / den)
