"""Sub-PCA: reconstruction error of sliding subsequences against a PCA of recent normal ones.

Streaming version of the method that ranks first for univariate series in TSB-AD (see
docs/design.md, "Sub-PCA"). Written with numpy only; no TSB-AD code is copied.

Per sample: normalise with the trailing median and MAD of the training span, cut the last
`window` values into one subsequence, project it on the top principal components of recent
subsequences and take the root mean square of what the projection misses. That error is
divided by a high quantile of the training errors (r) and mapped into [0, 1) by
log(1+r) / (log(1+r) + log(1+mid)), which is 0.5 at r = mid.

The PCA is refitted every `retrain_every` samples on the last `train_size` subsequences.
With `hold` set (off by default), samples that score at or above the 0.99 quantile of the model's
own recent scores when they arrive are left out of the fit (together with every subsequence and
the median and MAD that would contain them), so an anomaly does not become the new normal. A run
of held samples that lasts `hold_max_seconds` is a level shift that lasts, not an anomaly, and is
learned after all (hold.py); so is everything if too few subsequences (`min_train`) would be left.

No band: `expected` is the PCA reconstruction of the newest value.
"""

from __future__ import annotations

from collections import deque
from typing import Any, ClassVar

import numpy as np

from .base import ModelOutput, check_params, register_model
from .hold import HOLD_PARAMS, HoldGate

_MAD_TO_SIGMA = 1.4826


class SubPCAModel:
    """Parameters:

    window             subsequence length N (default 16)
    n_components       int: components kept; float in (0, 1): smallest number explaining
                       that share of the variance (default 0.75)
    train_size         most recent subsequences used for a fit (default 1024)
    min_train          subsequences needed before the first fit (default 256)
    retrain_every      samples between fits (default 64)
    hold               leave samples that score at or above the 0.99 quantile of the model's own
                       recent scores out of the fit, for at most `hold_max_seconds` (default 6
                       hours) per run; see hold.py (default false)
    score_ref_quantile quantile of the training errors used as the reference (default 0.99)
    score_mid          error divided by the reference at which score is 0.5 (default 2.0)
    min_scale_ratio    floor of the normalisation scale as a fraction of the median
                       (default 0.02)
    """

    _ALLOWED: ClassVar[set[str]] = {
        "window",
        "n_components",
        "train_size",
        "min_train",
        "retrain_every",
        "score_ref_quantile",
        "score_mid",
        "min_scale_ratio",
        *HOLD_PARAMS,
    }
    _REF_FLOOR = 0.05  # in normalised units: a residual below this is never an anomaly

    def __init__(
        self,
        window: int = 16,
        n_components: float = 0.75,
        train_size: int = 1024,
        min_train: int = 256,
        retrain_every: int = 64,
        score_ref_quantile: float = 0.99,
        score_mid: float = 2.0,
        min_scale_ratio: float = 0.02,
        hold: bool = False,
        hold_max_seconds: float | None = None,
        hold_quantile: float | None = None,
        interval: float = 60.0,
    ):
        if window < 4 or retrain_every < 1 or min_train < 2 or train_size < min_train:
            raise ValueError("window >= 4, retrain_every >= 1, train_size >= min_train >= 2")
        if n_components <= 0 or (n_components >= 1 and int(n_components) != n_components):
            raise ValueError("n_components is a positive integer or a float in (0, 1)")
        self._w = window
        self._k = n_components
        self._min_train = min_train
        self._every = retrain_every
        self._gate = HoldGate.from_params(
            hold, interval, max_hold=hold_max_seconds, quantile=hold_quantile
        )
        self._q = score_ref_quantile
        self._mid = score_mid
        self._min_ratio = min_scale_ratio
        self._vals: deque[float] = deque(maxlen=train_size + window - 1)
        self._held: deque[bool] = deque(maxlen=train_size + window - 1)
        self._since_fit = 0
        self._fitted = False
        self.fits = 0

    def _fit(self) -> None:
        x = np.fromiter(self._vals, float, len(self._vals))
        held = np.fromiter(self._held, bool, len(self._held))
        # held samples take part in neither the normalisation nor a subsequence
        seen = x[~held] if (~held).sum() >= self._min_train else x
        loc = float(np.median(seen))
        scale = max(
            _MAD_TO_SIGMA * float(np.median(np.abs(seen - loc))),
            self._min_ratio * abs(loc),
            1e-12,
        )
        subs = np.lib.stride_tricks.sliding_window_view((x - loc) / scale, self._w)
        keep = ~np.lib.stride_tricks.sliding_window_view(held, self._w).any(axis=1)
        if keep.sum() >= self._min_train:
            subs = subs[keep]
        mean = subs.mean(axis=0)
        _, s, vt = np.linalg.svd(subs - mean, full_matrices=False)
        if self._k < 1:
            share = np.cumsum(s**2) / max(float((s**2).sum()), 1e-300)
            k = int(np.searchsorted(share, self._k) + 1)
        else:
            k = int(self._k)
        self._basis = vt[: min(k, len(s))]
        self._mean, self._loc, self._scale = mean, loc, scale
        err = self._error(subs)
        self._ref = max(float(np.quantile(err, self._q)), self._REF_FLOOR)
        self._fitted = True
        self.fits += 1

    def _error(self, subs: np.ndarray) -> np.ndarray:
        c = subs - self._mean
        resid = c - (c @ self._basis.T) @ self._basis
        return np.sqrt((resid**2).mean(axis=-1))

    def update(self, timestamp: float, value: float) -> ModelOutput | None:
        self._vals.append(value)
        held = False
        self._since_fit += 1
        n = len(self._vals)
        out = None
        if self._fitted and n >= self._w:
            sub = (np.fromiter(self._vals, float, n)[-self._w :] - self._loc) / self._scale
            c = sub - self._mean
            rec = (c @ self._basis.T) @ self._basis
            ratio = float(np.sqrt(((c - rec) ** 2).mean())) / self._ref
            # log scale: error ratios reach millions on NAB and a logistic or a rational map
            # would saturate at exactly 1.0, which ties records that a threshold must rank
            lr = np.log1p(ratio)
            score = float(lr / (lr + np.log1p(self._mid)))
            if self._gate is not None:
                held = score >= self._gate.limit(timestamp)
                self._gate.observe(timestamp, score, held)
            out = ModelOutput(score, float((rec[-1] + self._mean[-1]) * self._scale + self._loc))
        self._held.append(held)
        due = not self._fitted or self._since_fit >= self._every
        if n - self._w + 1 >= self._min_train and due:
            self._fit()
            self._since_fit = 0
        return out


def _factory(params: dict[str, Any], interval: float, seed: int) -> SubPCAModel:
    check_params("subpca", params, SubPCAModel._ALLOWED)
    return SubPCAModel(interval=interval, **params)


register_model("subpca", _factory)
