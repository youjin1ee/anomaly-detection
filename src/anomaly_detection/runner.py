"""Detector scheduling: backfill at start, then one instant query per interval."""

from __future__ import annotations

import logging
import math
import threading
import time
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field

from .config import Config, DetectorConfig
from .models import create_model
from .pipeline import SeriesPipeline
from .prom import InstantSample, LabelKey, Matrix, PromClient, QueryError

log = logging.getLogger(__name__)


def build_pipeline(d: DetectorConfig, key: LabelKey, interval: float) -> SeriesPipeline:
    """Use the same guards and deterministic seed in live and offline runs."""
    seed = zlib.crc32(f"{d.name}|{key}".encode())
    model = create_model(d.model.kind, dict(d.model.params), interval, seed)
    return SeriesPipeline(
        model,
        direction=d.direction,
        warmup_samples=d.warmup_samples or 0,
        min_expected=d.min_expected,
        tolerance_amount=d.tolerance.amount,
        tolerance_ratio=d.tolerance.ratio,
        confirm_samples=d.confirm_samples,
        interval=interval,
    )


@dataclass
class DetectorState:
    cfg: DetectorConfig
    interval: float
    backfill: float
    max_series: int
    stale_after: float
    pipelines: dict[LabelKey, SeriesPipeline] = field(default_factory=dict)
    # Model time is the evaluation grid. Source observation time can lag it.
    last_seen: dict[LabelKey, float] = field(default_factory=dict)
    fresh: set[LabelKey] = field(default_factory=set)
    samples_rejected: int = 0
    # Series that were created from live data without any replayed history. They get a
    # backfill later, because the store may not have answered the startup backfill yet
    # (freshly seeded data is not searchable for a moment) or the series is new.
    cold: set[LabelKey] = field(default_factory=set)
    last_history_attempt: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)
    backfill_complete: bool = False
    backfill_samples: int = 0
    startup_end: float | None = None
    startup_catchup_samples: int = 0
    evaluations: int = 0
    query_failures: int = 0
    query_empty: int = 0
    series_dropped: int = 0
    last_evaluation_ts: float = 0.0
    evaluation_lag: float = 0.0
    evaluation_duration: float = 0.0
    thread_alive: bool = True

    def current(self, tick: float, observed: float) -> bool:
        return (
            0 <= tick - observed <= min(self.cfg.max_sample_age or self.interval, self.stale_after)
        )

    def observations(
        self,
        points: list[tuple[float, float]],
        times: dict[float, float] | None,
        start: float,
        end: float,
    ) -> Iterator[tuple[float, float, float]]:
        last = -math.inf
        for tick, value in points:
            observed = tick if times is None else times.get(tick, math.nan)
            if start <= tick <= end and observed > last and self.current(tick, observed):
                yield tick, value, observed
                last = observed


class Runner:
    def __init__(self, config: Config, client: PromClient):
        self._cfg = config
        self._client = client
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.states: list[DetectorState] = [
            DetectorState(
                cfg=d,
                interval=config.interval_of(d),
                backfill=config.backfill_of(d),
                max_series=config.max_series_of(d),
                stale_after=config.stale_after_of(d),
            )
            for d in config.detectors
        ]

    # ---- lifecycle -------------------------------------------------------------------

    def start(self) -> None:
        for st in self.states:
            t = threading.Thread(target=self._run, args=(st,), name=f"detector-{st.cfg.name}")
            t.daemon = True
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=5)

    @property
    def ready(self) -> bool:
        return all(s.backfill_complete for s in self.states)

    @property
    def healthy(self) -> bool:
        return all(t.is_alive() for t in self._threads)

    def total_series(self) -> int:
        return sum(len(s.pipelines) for s in self.states)

    # ---- per detector loop -----------------------------------------------------------

    def _run(self, st: DetectorState) -> None:
        try:
            self._backfill_until_done(st)
            self._loop(st)
        except Exception:  # a dead thread must be visible through /healthz
            log.exception("detector %s crashed", st.cfg.name)
            st.thread_alive = False
            raise

    def _backfill_until_done(self, st: DetectorState) -> None:
        delay = 5.0
        while not self._stop.is_set():
            try:
                self.backfill(st, time.time())
                return
            except QueryError as exc:
                log.warning("backfill of %s failed, retrying in %.0fs: %s", st.cfg.name, delay, exc)
                st.query_failures += 1
                self._stop.wait(delay)
                delay = min(delay * 2, 300.0)

    def _loop(self, st: DetectorState) -> None:
        while not self._stop.is_set():
            now = time.time()
            # Evaluate on the interval grid, so seasonal slots line up with the backfill.
            slot = math.floor(now / st.interval) + 1
            target = slot * st.interval
            if self._stop.wait(max(0.0, target - now)):
                return
            self.evaluate(st, target)

    # ---- work ------------------------------------------------------------------------

    def _new_pipeline(
        self, st: DetectorState, key: LabelKey, ignore_limits: bool = False
    ) -> SeriesPipeline | None:
        # ignore_limits is for rebuilding a model of a series that already holds a slot.
        if not ignore_limits:
            if len(st.pipelines) >= st.max_series:
                return None
            if self.total_series() >= self._cfg.defaults.max_series_total:
                return None
        return build_pipeline(st.cfg, key, st.interval)

    def _paired(self, st: DetectorState, start: float, end: float) -> tuple[Matrix, Matrix]:
        return self._client.query_pair(
            st.cfg.query, st.cfg.timestamp_query or "", start, end, st.interval
        )

    def _history(
        self, st: DetectorState, start: float, end: float
    ) -> dict[LabelKey, tuple[list[tuple[float, float]], float]]:
        if st.cfg.pair_queries:
            data, clocks = self._paired(st, start, end)
        else:
            data = self._client.query_range(st.cfg.query, start, end, st.interval)
            clocks = (
                self._client.query_range(st.cfg.timestamp_query, start, end, st.interval)
                if st.cfg.timestamp_query and data
                else None
            )
        history = {}
        for key, points in data.items():
            times = dict(clocks.get(key, [])) if clocks is not None else None
            valid = []
            for tick, value, observed in st.observations(points, times, start, end):
                if valid and tick - valid[-1][0] > st.stale_after:
                    valid.clear()  # live evaluation would have retired the model
                valid.append((tick, value))
                last = observed
            if valid:
                history[key] = (valid, last)
        return history

    def backfill(self, st: DetectorState, now: float) -> None:
        """Replay history into fresh models. Raises QueryError if the store cannot answer.

        State is rebuilt from the data source on every start, so no local state is needed.
        """
        end = math.floor(now / st.interval) * st.interval
        start = math.floor((now - st.backfill) / st.interval) * st.interval
        data = self._history(st, start, end)
        fed = 0
        dropped = 0
        with st.lock:
            for old in st.pipelines.values():
                old.close()
            st.pipelines.clear()
            st.last_seen.clear()
            st.fresh.clear()
            st.cold.clear()
            for key in sorted(data):
                points, last = data[key]
                if end - points[-1][0] > st.stale_after:
                    continue  # series is already gone, do not spend a model on it
                pipe = self._new_pipeline(st, key)
                if pipe is None:
                    dropped += 1
                    continue
                for ts, value in points:
                    pipe.update(ts, value)
                fed += len(points)
                st.pipelines[key] = pipe
                st.last_seen[key] = last
                if points[-1][0] == end:
                    st.fresh.add(key)
            st.series_dropped = dropped
            st.backfill_samples = fed
            st.startup_end = end if st.cfg.pair_queries and st.pipelines else None
            st.startup_catchup_samples = 0
            st.backfill_complete = True
            st.last_history_attempt = now
        log.info(
            "backfill of %s done: %d series, %d samples, %d dropped by series limit",
            st.cfg.name,
            len(st.pipelines),
            fed,
            dropped,
        )

    def _paired_current(self, st: DetectorState, ts: float) -> list[InstantSample]:
        """Bridge slow startup once, without substituting history for a live observation."""
        end, st.startup_end = st.startup_end, None
        start = ts
        if end is not None:
            # Even the smallest configured request fits ten points. An outage or
            # a longer pause must remain a gap rather than extend model lifetime.
            lag = ts - end
            if (
                st.interval < lag <= min(10 * st.interval, st.stale_after)
                and lag - st.interval <= 86400
                and lag % st.interval == 0
            ):
                start = end + st.interval
        data, clocks = self._paired(st, start, ts)
        live = []
        with st.lock:
            # A scrape between catch-up and _apply must not expose a past result.
            if start < ts:
                st.fresh.clear()
            for key, points in data.items():
                times = dict(clocks.get(key, []))
                pipe = st.pipelines.get(key)
                if start < ts and pipe is not None and ts - pipe.last_timestamp <= st.stale_after:
                    for tick, value, observed in st.observations(
                        points, times, start, ts - st.interval
                    ):
                        if tick > pipe.last_timestamp and observed > st.last_seen[key]:
                            pipe.update(tick, value)
                            st.last_seen[key] = observed
                            st.startup_catchup_samples += 1
                if points and points[-1][0] == ts:
                    live.append(InstantSample(key, times.get(ts, math.nan), points[-1][1]))
        return live

    def _current_samples(self, st: DetectorState, ts: float) -> list[InstantSample]:
        if st.cfg.pair_queries:
            return self._paired_current(st, ts)
        samples = self._client.query_instant(st.cfg.query, ts)
        if not samples or not st.cfg.timestamp_query:
            return samples
        times = {
            (s.labels, s.timestamp): s.value
            for s in self._client.query_instant(st.cfg.timestamp_query, ts)
            if st.current(ts, s.timestamp)
        }
        return [
            InstantSample(s.labels, times.get((s.labels, s.timestamp), math.nan), s.value)
            for s in samples
        ]

    def evaluate(self, st: DetectorState, ts: float) -> None:
        """One evaluation. A failed or empty query produces no values, never zeros."""
        started = time.monotonic()
        try:
            samples = self._current_samples(st, ts)
        except QueryError as exc:
            with st.lock:
                st.fresh.clear()
                self._expire(st, ts)
            st.query_failures += 1
            log.warning("query for %s failed: %s", st.cfg.name, exc)
            self._finish(st, ts, started)
            return
        if not samples:
            st.query_empty += 1
        self._apply(st, ts, samples)
        self._finish(st, ts, started)

    @staticmethod
    def _expire(st: DetectorState, ts: float) -> None:
        for key in [k for k, p in st.pipelines.items() if ts - p.last_timestamp > st.stale_after]:
            st.pipelines.pop(key).close()
            del st.last_seen[key]
            st.cold.discard(key)

    def _apply(self, st: DetectorState, ts: float, samples: list[InstantSample]) -> None:
        dropped = 0
        live = {}
        with st.lock:
            st.fresh.clear()
            self._expire(st, ts)
            for s in sorted(samples, key=lambda x: x.labels):
                if not st.current(ts, s.timestamp) or s.timestamp <= st.last_seen.get(
                    s.labels, -math.inf
                ):
                    st.samples_rejected += 1
                    continue
                pipe = st.pipelines.get(s.labels)
                if pipe is None:
                    pipe = self._new_pipeline(st, s.labels)
                    if pipe is None:
                        dropped += 1
                        continue
                    st.pipelines[s.labels] = pipe
                    st.cold.add(s.labels)
                if ts <= pipe.last_timestamp:
                    st.samples_rejected += 1
                    continue
                pipe.update(ts, s.value)
                st.last_seen[s.labels] = s.timestamp
                st.fresh.add(s.labels)
                live[s.labels] = s
            st.series_dropped = dropped
            st.last_evaluation_ts = ts
        self._backfill_cold(st, ts, live)

    def _backfill_cold(
        self, st: DetectorState, ts: float, live: dict[LabelKey, InstantSample]
    ) -> None:
        """Give series that started without history a replay of their past, at most once per
        two intervals. The model is rebuilt from the replay, so samples stay in time order."""
        if not st.cold or ts - st.last_history_attempt < 2 * st.interval:
            return
        st.last_history_attempt = ts
        end = math.floor(ts / st.interval) * st.interval
        start = math.floor((ts - st.backfill) / st.interval) * st.interval
        try:
            data = self._history(st, start, end)
        except QueryError as exc:
            log.warning("history for new series of %s failed, will retry: %s", st.cfg.name, exc)
            return
        with st.lock:
            for key in st.cold.intersection(live):
                st.cold.discard(key)
                if key not in data:
                    continue
                points, last = data[key]
                # Never rewind the live observation or replay an expired model.
                if ts - points[-1][0] > st.stale_after or last > live[key].timestamp:
                    continue
                if last == live[key].timestamp:
                    points.pop()  # use the live value exactly once, at this tick
                elif points[-1][0] == ts:
                    continue  # the two reads disagree about the latest observation
                old = st.pipelines[key]
                if len(points) + 1 <= old.samples:
                    continue
                pipe = self._new_pipeline(st, key, ignore_limits=True)
                if pipe is not None:
                    for t, v in points:
                        pipe.update(t, v)
                    pipe.update(ts, live[key].value)
                    old.close()
                    st.pipelines[key] = pipe
        log.info("late backfill of %s done for new series", st.cfg.name)

    def _finish(self, st: DetectorState, ts: float, started: float) -> None:
        st.evaluations += 1
        st.evaluation_duration = time.monotonic() - started
        st.evaluation_lag = max(0.0, time.time() - ts)
