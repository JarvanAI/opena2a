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
    exhausted = set()
    periods = dict.fromkeys((*expected_periods, *readings))
    for period in periods:
        row = readings.get(period)
        points = samples.get(period, [])
        typical = median(points) if len(points) >= rules.capacity_min_samples else None
        remaining = None
        if row is not None and current_window(row, now):
            if row.used_percent == 100:
                exhausted.add(period)
                remaining = 0.0
            elif typical is not None:
                remaining = (100 - row.used_percent) / typical
        windows.append(WindowCapacity(period, len(points), typical, remaining))

    if exhausted:
        period = next(window.period for window in windows if window.period in exhausted)
        return PoolCapacity(0.0, 'exhausted', tuple(windows), period, ())
    if samples:
        attribution = ('shared_pool_unattributed',)
    else:
        attribution = ()
    required = [window for window in windows if window.period in expected_periods]
    if not required or any(window.tasks_remaining is None for window in required):
        return PoolCapacity(None, 'insufficient_samples', tuple(windows), None, ('insufficient_samples', *attribution))
    limiting = min(required, key=lambda window: window.tasks_remaining)
    return PoolCapacity(limiting.tasks_remaining, 'estimated', tuple(windows), limiting.period, attribution)
