"""Persist routing decisions and capture per-pool readings before and after dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import json
import sqlite3
from typing import TYPE_CHECKING, Any

from ..quota.accounts import is_account_id
from ..quota.collect import SOURCES, QuotaRow
from ..quota.forecast import QuotaRules, load_quota_rules
from ..quota.model import PERIODS, POOLS, valid_percent
from ..timeutil import format_utc, utc_now
from .capacity import UNCERTAIN_FLAGS, TaskDelta
from .rules import ROLES, RouteRules, load_route_rules

if TYPE_CHECKING:
    from .recommend import Recommendation

FINISH_STATUSES = ('completed', 'failed', 'cancelled')
HUMAN_RATINGS = ('positive', 'neutral', 'negative')


class ReportError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ReportReceipt:
    route_id: str
    candidate_id: str
    phase: str
    status: str
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class StoredCandidate:
    target_role: str
    data: dict[str, Any]


def save_decision(conn, result: Recommendation, now: str, rules_version: int) -> None:
    payload = result.to_payload()
    with conn:
        conn.execute(
            'INSERT INTO decisions(route_id, created_at, role, task_kind, rules_version, payload) VALUES (?, ?, ?, ?, ?, ?)',
            (payload['route_id'], format_utc(now), payload['role'], payload['task_kind'], rules_version,
             json.dumps(payload, allow_nan=False)),
        )


def lookup_candidate(conn, route_id: str, candidate_id: str) -> StoredCandidate:
    row = conn.execute('SELECT role, payload FROM decisions WHERE route_id = ?', (route_id,)).fetchone()
    if row is None:
        raise ReportError('route_unknown')
    payload = json.loads(row['payload'])
    for candidate in (payload['primary'], *payload['fallbacks']):
        if candidate is None:
            continue
        if candidate['candidate_id'] == candidate_id and row['role'] in ROLES:
            return StoredCandidate(row['role'], candidate)
        worker = candidate['worker']
        if worker is not None and worker['candidate_id'] == candidate_id and row['role'] == 'suborc':
            return StoredCandidate('worker', worker)
    raise ReportError('candidate_unknown')


def _capture_windows(windows: list[QuotaRow], account: str | None, pool: str | None) -> list[dict]:
    readings = {}
    for row in windows:
        if (account is None or pool is None or (row.account, row.pool) != (account, pool)
                or row.period not in PERIODS or row.source not in SOURCES or row.observed_at is None
                or row.status != 'ok' or not valid_percent(row.used_percent)):
            continue
        observed_at = format_utc(row.observed_at)
        previous = readings.get(row.period)
        if previous is None or observed_at > previous['observed_at']:
            readings[row.period] = {
                'period': row.period, 'used_percent': row.used_percent, 'observed_at': observed_at,
                'resets_at': format_utc(row.resets_at) if row.resets_at is not None else None,
                'source': row.source, 'flags': [flag for flag in UNCERTAIN_FLAGS if flag in row.flags],
            }
    return [readings[period] for period in PERIODS if period in readings]


def _report_state(
    conn, route_id: str, candidate_id: str, phase: str, now: str, status: str | None, human_rating: str | None,
) -> tuple[StoredCandidate, sqlite3.Row | None]:
    candidate = lookup_candidate(conn, route_id, candidate_id)
    account, pool = candidate.data['account'], candidate.data['quota']['pool']
    if (account is not None and not is_account_id(account)) or (pool is not None and pool not in POOLS):
        raise ReportError('candidate_invalid')
    previous = conn.execute(
        'SELECT * FROM outcomes WHERE route_id = ? AND target_role = ?', (route_id, candidate.target_role),
    ).fetchone()
    if previous is not None and previous['candidate_id'] != candidate_id:
        raise ReportError('candidate_conflict')
    if phase == 'finish':
        if previous is None:
            raise ReportError('start_missing')
        if previous['finished_at'] is None:
            if now < previous['started_at']:
                raise ReportError('time_order')
        elif (previous['status'], previous['human_rating']) != (status, human_rating):
            raise ReportError('finish_conflict')
    return candidate, previous


def report_needs_windows(
    conn, route_id: str, candidate_id: str, phase: str, now: str, status: str | None, human_rating: str | None,
) -> bool:
    """Preflight a report before gathering quota facts for a new phase."""
    _, previous = _report_state(conn, route_id, candidate_id, phase, format_utc(now), status, human_rating)
    return previous is None or (phase == 'finish' and previous['finished_at'] is None)


def _report(
    conn, route_id: str, candidate_id: str, phase: str, now: str, windows: list[QuotaRow],
    status: str, human_rating: str | None,
) -> ReportReceipt:
    now = format_utc(now)
    try:
        conn.execute('BEGIN IMMEDIATE')
    except sqlite3.OperationalError as error:
        if (getattr(error, 'sqlite_errorcode', 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise ReportError('report_busy') from None
        raise

    with conn:
        candidate, previous = _report_state(conn, route_id, candidate_id, phase, now, status, human_rating)
        account, pool = candidate.data['account'], candidate.data['quota']['pool']
        key = (route_id, candidate.target_role)

        if phase == 'start':
            if previous is None:
                readings = _capture_windows(windows, account, pool)
                conn.execute(
                    'INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?)',
                    (*key, candidate_id, account, pool, now, status, json.dumps(readings), '[]'),
                )
            else:
                readings = json.loads(previous['start_windows'])
        else:
            if previous['finished_at'] is not None:
                readings = json.loads(previous['end_windows'])
            else:
                readings = _capture_windows(windows, account, pool)
                conn.execute(
                    'UPDATE outcomes SET finished_at = ?, status = ?, human_rating = ?, end_windows = ? '
                    'WHERE route_id = ? AND target_role = ?',
                    (now, status, human_rating, json.dumps(readings), *key),
                )
    warnings = tuple(flag for flag in UNCERTAIN_FLAGS if any(flag in row['flags'] for row in readings))
    return ReportReceipt(route_id, candidate_id, phase, status, warnings if readings else ('quota_no_data',))


def record_start(conn, route_id: str, candidate_id: str, now: str, windows: list[QuotaRow]) -> ReportReceipt:
    return _report(conn, route_id, candidate_id, 'start', now, windows, 'started', None)


def record_finish(
    conn, route_id: str, candidate_id: str, now: str, windows: list[QuotaRow], status: str,
    human_rating: str | None = None,
) -> ReportReceipt:
    if status not in FINISH_STATUSES or (human_rating is not None and human_rating not in HUMAN_RATINGS):
        raise ReportError('finish_invalid')
    return _report(conn, route_id, candidate_id, 'finish', now, windows, status, human_rating)


def _comparable_delta(start: dict, end: dict, row, rules: QuotaRules) -> TaskDelta | None:
    if (start['source'] != end['source'] or start['resets_at'] is None or end['resets_at'] is None
            or any(flag in start['flags'] or flag in end['flags'] for flag in UNCERTAIN_FLAGS)):
        return None
    start_observed, end_observed = utc_now(start['observed_at']), utc_now(end['observed_at'])
    started, finished = utc_now(row['started_at']), utc_now(row['finished_at'])
    if not (start_observed <= started <= end_observed <= finished and start_observed < end_observed):
        return None
    if max(started - start_observed, finished - end_observed) > timedelta(minutes=rules.max_age_minutes):
        return None
    start_reset, end_reset = utc_now(start['resets_at']), utc_now(end['resets_at'])
    if min(start_reset, end_reset) <= end_observed:
        return None
    if abs(end_reset - start_reset) > timedelta(minutes=rules.reset_match_minutes):
        return None
    points = end['used_percent'] - start['used_percent']
    return TaskDelta(start['period'], points) if points > 0 else None


def _open_outcome_cutoff(now: str, rules: RouteRules) -> str:
    return format_utc(utc_now(now) - timedelta(hours=rules.max_open_outcome_hours))


def count_open_outcomes(conn, account: str, pool: str, now: str, rules: RouteRules) -> tuple[int, bool]:
    count, oldest = conn.execute(
        'SELECT count(*), min(started_at) FROM outcomes '
        'WHERE account = ? AND pool = ? AND started_at <= ? AND finished_at IS NULL',
        (account, pool, now),
    ).fetchone()
    return count, oldest is not None and oldest < _open_outcome_cutoff(now, rules)


def load_task_deltas(
    conn, account: str, pool: str, since: str, now: str, *, quota_rules: QuotaRules | None = None,
    route_rules: RouteRules | None = None,
) -> list[TaskDelta]:
    rules = quota_rules if quota_rules is not None else load_quota_rules()
    earliest_start = conn.execute(
        "SELECT min(started_at) FROM outcomes WHERE account = ? AND pool = ? AND status = 'completed' "
        'AND finished_at BETWEEN ? AND ?',
        (account, pool, since, now),
    ).fetchone()[0]
    if earliest_start is None:
        return []
    cutoff = format_utc(utc_now(earliest_start) - timedelta(minutes=rules.max_age_minutes))
    open_cutoff = _open_outcome_cutoff(now, route_rules if route_rules is not None else load_route_rules())
    rows = conn.execute(
        'SELECT * FROM outcomes WHERE account = ? AND pool = ? AND started_at <= ? '
        'AND (finished_at >= ? OR (finished_at IS NULL AND started_at >= ?)) ORDER BY started_at',
        (account, pool, now, cutoff, open_cutoff),
    )

    deltas = []
    intervals = []
    for row in rows:
        start = {window['period']: window for window in json.loads(row['start_windows'])}
        end = {window['period']: window for window in json.loads(row['end_windows'])}
        # Include observations close enough to dispatch to bound the same task.
        started = row['started_at']
        finished = min(row['finished_at'] or now, now)
        minimum_observation = format_utc(utc_now(started) - timedelta(minutes=rules.max_age_minutes))
        observed_starts = [
            window['observed_at'] for window in start.values()
            if minimum_observation <= window['observed_at'] <= started
        ]
        left = min([started, *observed_starts])
        index = len(intervals)
        intervals.append((left, finished))
        if row['status'] != 'completed' or not since <= row['finished_at'] <= now:
            continue
        for period in (period for period in PERIODS if period in start and period in end):
            delta = _comparable_delta(start[period], end[period], row, rules)
            if delta is not None:
                deltas.append((index, start[period]['observed_at'], finished, delta))
    return [
        delta for index, left, right, delta in deltas
        if not any(other != index and left < stop and begin < right
                   for other, (begin, stop) in enumerate(intervals))
    ]
