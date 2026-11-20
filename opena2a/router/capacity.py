"""Estimate remaining tasks from comparable changes in pool usage."""

from dataclasses import dataclass
from statistics import median

from ..quota.collect import QuotaRow
from ..quota.model import valid_percent
from .rules import RouteRules

UNCERTAIN_FLAGS = ('stale', 'reset_passed', 'refresh_failed')


@dataclass(frozen=True)
class TaskDelta:
    period: str
    points: float
    status: str = 'shared_pool_unattributed'


@dataclass(frozen=True)
class WindowCapacity:
    period: str
    sample_count: int
    median_points: float | None
    tasks_remaining: float | None


@dataclass(frozen=True)
class PoolCapacity:
    tasks_remaining: float | None
    quality: str
    windows: tuple[WindowCapacity, ...]
    limiting_period: str | None
    warnings: tuple[str, ...]


def current_window(row: QuotaRow, now: str) -> bool:
    return (
        row.status == 'ok' and row.observed_at is not None and row.observed_at <= now
        and (row.resets_at is None or row.resets_at > now)
        and valid_percent(row.used_percent) and not set(row.flags).intersection(UNCERTAIN_FLAGS)
    )


def _stale_window(row: QuotaRow, now: str) -> bool:
    return (
        row.status == 'ok' and 'stale' in row.flags and row.observed_at is not None and row.observed_at <= now
        and valid_percent(row.used_percent)
        and 'reset_passed' not in row.flags and 'refresh_failed' not in row.flags
    )


def estimate_capacity(
    rows: list[QuotaRow], deltas: list[TaskDelta], rules: RouteRules, now: str,
    *, expected_periods: tuple[str, ...] = (),
) -> PoolCapacity:
    readings = {row.period: row for row in rows if row.period is not None}
    samples = {}
    for delta in deltas:
        if delta.status == 'shared_pool_unattributed' and 0 < delta.points <= 100:
            samples.setdefault(delta.period, []).append(delta.points)

    windows = []
    exhausted = []
    nearly_exhausted = False
    periods = dict.fromkeys((*expected_periods, *readings))
    for period in periods:
        row = readings.get(period)
        points = samples.get(period, [])
        typical = median(points) if len(points) >= rules.capacity_min_samples else None
        remaining = None
        if row is not None:
            current = current_window(row, now)
            stale = _stale_window(row, now)
            if current or (stale and row.resets_at is not None and row.resets_at > now):
                points_left = 100 - row.used_percent
                if points_left == 0:
                    exhausted.append(('exhausted' if current else 'stale_exhausted', period))
                    remaining = 0.0
                elif current and typical is not None:
                    remaining = points_left / typical
                if points_left < rules.min_unknown_remaining_points:
                    nearly_exhausted = True
            elif stale and row.resets_at is None and row.used_percent == 100:
                nearly_exhausted = True
        windows.append(WindowCapacity(period, len(points), typical, remaining))

    if exhausted:
        quality, period = min(exhausted, key=lambda item: item[0] != 'exhausted')
        return PoolCapacity(0.0, quality, tuple(windows), period, ())
    if samples:
        attribution = ('shared_pool_unattributed',)
    else:
        attribution = ()
    required = [window for window in windows if window.period in expected_periods]
    if not required or any(window.tasks_remaining is None for window in required):
        quality = 'nearly_exhausted' if nearly_exhausted else 'insufficient_samples'
        warnings = (quality, 'insufficient_samples') if nearly_exhausted else ('insufficient_samples',)
        return PoolCapacity(None, quality, tuple(windows), None, (*warnings, *attribution))
    limiting = min(required, key=lambda window: window.tasks_remaining)
    return PoolCapacity(limiting.tasks_remaining, 'estimated', tuple(windows), limiting.period, attribution)
