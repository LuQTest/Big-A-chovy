"""Display-only net inflow windows from cumulative Eastmoney snapshots."""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
WINDOW_SECONDS = (30, 60, 180, 300)


def _session_key(epoch: float) -> tuple[str, str] | None:
    try:
        at = datetime.fromtimestamp(epoch, BEIJING)
    except (OverflowError, OSError, ValueError):
        return None
    second = at.hour * 3600 + at.minute * 60 + at.second
    if 9 * 3600 + 30 * 60 <= second <= 11 * 3600 + 30 * 60:
        return at.date().isoformat(), "morning"
    if 13 * 3600 <= second <= 15 * 3600:
        return at.date().isoformat(), "afternoon"
    return None


def _finite_number(value: object) -> bool:
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def calculate_windows(
    samples: Iterable[tuple[float, float | None]],
    *,
    as_of: float,
    max_age_seconds: float,
    tolerance_seconds: float,
    targets: tuple[int, ...] = WINDOW_SECONDS,
) -> dict[int, dict[str, float] | None]:
    """Calculate windows for one stock and one source.

    Samples are in observation order, with source timestamps and cumulative
    net inflow in yuan. Unavailable windows are None. Valid windows include
    their actual time span so the page can display approximation accurately.
    """
    windows: dict[int, dict[str, float] | None] = dict.fromkeys(targets)
    current_session = _session_key(as_of)
    if current_session is None:
        return windows

    accepted: list[tuple[float, float | None]] = []
    for timestamp, net in samples:
        if not _finite_number(timestamp) or timestamp > as_of:
            continue
        if _session_key(timestamp) != current_session:
            continue
        if accepted and timestamp <= accepted[-1][0]:
            continue
        accepted.append((timestamp, net if _finite_number(net) else None))

    if not accepted:
        return windows
    latest_at, latest_net = accepted[-1]
    if latest_net is None or as_of - latest_at > max_age_seconds:
        return windows

    for seconds in targets:
        target = latest_at - seconds
        tolerance = min(tolerance_seconds, seconds / 4)
        candidates = [
            (timestamp, net)
            for timestamp, net in accepted[:-1]
            if net is not None and abs(timestamp - target) <= tolerance
        ]
        if candidates:
            baseline_at, baseline_net = min(candidates, key=lambda sample: abs(sample[0] - target))
            windows[seconds] = {"net": latest_net - baseline_net, "span_seconds": latest_at - baseline_at}
    return windows
