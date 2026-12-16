"""Replay a saved Prometheus query_range result locally through the live ensemble."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict
from pathlib import Path

from ..config import Defaults, DetectorConfig
from ..prom import LabelKey, QueryError, parse_matrix
from ..runner import DetectorState, build_pipeline


def read_matrix(path: Path) -> dict[LabelKey, list[tuple[float, float]]]:
    body = json.loads(path.read_text())
    if isinstance(body, dict) and body.get("status") == "success":
        body = body.get("data")
    if isinstance(body, list):
        body = {"resultType": "matrix", "result": body}
    return parse_matrix(body)


def replay(
    state: DetectorState,
    key: LabelKey,
    points: list[tuple[float, float]],
    times: dict[float, float] | None,
    end: float,
    details: bool,
) -> dict:
    step = state.interval
    if any(not math.isclose((end - ts) % step, 0, abs_tol=1e-5) for ts, _ in points if ts <= end):
        raise QueryError("samples are off the supplied evaluation grid, check --step and --end")
    required = 5 * max(1, round(86400 / step)) + 1
    report = {
        "finite_points": len(points),
        "accepted": 0,
        "resets": 0,
        "scored": 0,
        "warning_points": 0,
        "critical_points": 0,
        "latest": None,
    }
    if details:
        report["scores"] = []
    pipe = None
    try:
        for ts, value, observed in state.observations(points, times, -math.inf, end):
            if pipe is not None and ts - pipe.last_timestamp > state.stale_after:
                pipe.close()
                pipe = None
                report["resets"] += 1
            if pipe is None:
                pipe = build_pipeline(state.cfg, key, step)
            report["accepted"] += 1
            result = pipe.update(ts, value)
            if result is None:
                continue
            report["scored"] += 1
            report["warning_points"] += int(result.tier == 1)
            report["critical_points"] += int(result.tier == 2)
            if details or ts == end:
                row = {**asdict(result), "sample_timestamp_seconds": observed}
                if ts == end:
                    report["latest"] = row
                if details:
                    report["scores"].append(row)
        report["components"] = pipe.components() if pipe else {}
        report["samples_to_first_score"] = max(0, required - (pipe.samples if pipe else 0))
        if pipe is None:
            status = "no_valid_samples"
        elif pipe.last_timestamp < end:
            status = "missing_at_end"
        elif report["latest"] is None:
            status = "warming_up"
        else:
            status = "scored"
        report["status"] = status
        return report
    finally:
        if pipe is not None:
            pipe.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("matrix", type=Path)
    parser.add_argument("--timestamps", type=Path, help="optional timestamp_query matrix")
    parser.add_argument("--step", type=int, default=60)
    parser.add_argument("--end", type=float, help="last evaluation tick in Unix seconds")
    parser.add_argument("--name", default="queue_depth")
    parser.add_argument("--metric-kind", default="resource")
    parser.add_argument("--direction", choices=("both", "above", "below"), default="above")
    parser.add_argument("--confirm-samples", type=int, default=1)
    parser.add_argument("--sustained-shift", action="store_true")
    parser.add_argument(
        "--sustained-min-delta", type=float, help="absolute shift band in metric units"
    )
    parser.add_argument(
        "--flat-rise-delta", type=float, help="upward step threshold after constant training"
    )
    parser.add_argument("--details", action="store_true", help="include individual scores")
    parser.add_argument("--include-labels", action="store_true")
    args = parser.parse_args()
    if args.end is not None and not math.isfinite(args.end):
        parser.error("--end must be finite")
    model = {
        "kind": "ensemble",
        "metric_kind": args.metric_kind,
        "sustained_shift": args.sustained_shift,
    }
    if args.sustained_min_delta is not None:
        if not args.sustained_shift:
            parser.error("--sustained-min-delta requires --sustained-shift")
        if not math.isfinite(args.sustained_min_delta) or args.sustained_min_delta <= 0:
            parser.error("--sustained-min-delta must be finite and positive")
        model["sustained_min_delta"] = args.sustained_min_delta
    if args.flat_rise_delta is not None:
        if args.confirm_samples < 2:
            parser.error("--flat-rise-delta requires --confirm-samples of 2 or more")
        if (
            args.sustained_min_delta is None
            or not math.isfinite(args.flat_rise_delta)
            or args.flat_rise_delta <= args.sustained_min_delta
        ):
            parser.error("--flat-rise-delta must be finite and exceed --sustained-min-delta")
        model["flat_rise_delta"] = args.flat_rise_delta
    detector = DetectorConfig(
        name=args.name,
        query="offline",
        interval=args.step,
        direction=args.direction,
        confirm_samples=args.confirm_samples,
        model=model,
    )
    state = DetectorState(detector, args.step, 0, 1, args.step * Defaults().stale_after_intervals)
    try:
        data = read_matrix(args.matrix)
        clocks = read_matrix(args.timestamps) if args.timestamps else None
        end = args.end
        if end is None:
            end = max((v[-1][0] for v in data.values() if v), default=0)
        rows = []
        for key, points in sorted(data.items()):
            times = dict(clocks.get(key, [])) if clocks is not None else None
            report = replay(state, key, points, times, end, args.details)
            if args.include_labels:
                report["labels"] = dict(key)
            rows.append(report)
    except (QueryError, OSError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    print(json.dumps({"end": end, "step": args.step, "series": rows}, allow_nan=False))


if __name__ == "__main__":
    main()
