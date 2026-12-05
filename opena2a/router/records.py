"""Persist routing decisions and capture per-pool readings before and after dispatch."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import timedelta
import json
import re
import sqlite3
from typing import TYPE_CHECKING, Any

from ..catalog.inventory import EFFORTS
from ..quota.accounts import is_account_id
from ..quota.collect import SOURCES, QuotaRow
from ..quota.forecast import QuotaRules, load_quota_rules
from ..quota.model import PERIODS, POOLS, valid_percent
from ..timeutil import format_utc, utc_now
from .capacity import UNCERTAIN_FLAGS, TaskDelta
from .launch import valid_model_id
from .reservations import bind_reservation, release_reservation
from .rules import ROLES, RouteRules, load_route_rules

if TYPE_CHECKING:
    from .recommend import Recommendation

FINISH_STATUSES = ('completed', 'failed', 'cancelled', 'rejected', 'rework')
HUMAN_RATINGS = ('positive', 'neutral', 'negative')
REASONING_VISIBILITY = ('separate', 'included_in_output', 'hidden', 'unknown')
_USAGE_TEXT = (
    'session_key', 'cli_version', 'requested_model', 'echoed_model', 'effort',
    'started_at', 'finished_at', 'eval_tag',
)
_USAGE_INT = ('input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'output_tokens', 'reasoning_tokens')
_USAGE_REAL = ('wall_seconds',)
_USAGE_KEYS = frozenset((*_USAGE_TEXT, *_USAGE_INT, *_USAGE_REAL, 'reasoning_visibility'))
_USAGE_COLUMNS = (
    'dispatch_id', 'route_id', 'session_key', 'cli_version', 'requested_model', 'echoed_model', 'effort',
    'started_at', 'finished_at', 'wall_seconds', 'input_tokens', 'cache_read_tokens', 'cache_write_tokens',
    'output_tokens', 'reasoning_tokens', 'reasoning_visibility', 'eval_tag',
)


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


@dataclass(frozen=True)
class Deviation:
    agent: str
    model: str
    effort: str
    reason: str

    def __post_init__(self):
        if (not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', self.agent)
                or not valid_model_id(self.model, allow_space=True, allow_params=True)
                or self.effort not in EFFORTS or not re.fullmatch(r'[a-z][a-z0-9_-]{0,47}', self.reason)):
            raise ReportError('deviation_invalid')


@dataclass(frozen=True)
class DispatchLink:
    dispatch_id: str
    run_id: str | None = None
    deviation: Deviation | None = None

    def __post_init__(self):
        if (not re.fullmatch(r'ctx_[A-Za-z0-9_-]{1,96}', self.dispatch_id)
                or self.run_id is not None and not re.fullmatch(r'run_[A-Za-z0-9_-]{1,96}', self.run_id)):
            raise ReportError('dispatch_identity_invalid')


def _usage_number(payload: dict, name: str, *, integer: bool):
    if name not in payload or payload[name] is None:
        return None
    value = payload[name]
    if isinstance(value, bool) or not isinstance(value, int if integer else (int, float)):
        raise ReportError('usage_invalid')
    return value


def parse_usage(payload: dict) -> dict:
    """Normalize a usage document. Missing numbers stay None so SQL stores NULL."""
    if not isinstance(payload, dict) or not set(payload).issubset(_USAGE_KEYS):
        raise ReportError('usage_invalid')
    visibility = payload.get('reasoning_visibility', 'unknown')
    if visibility is None:
        visibility = 'unknown'
    if visibility not in REASONING_VISIBILITY:
        raise ReportError('reasoning_visibility_invalid')
    parsed = {'reasoning_visibility': visibility}
    for name in _USAGE_TEXT:
        if name not in payload or payload[name] is None:
            continue
        if not isinstance(payload[name], str):
            raise ReportError('usage_invalid')
        parsed[name] = payload[name]
    for name in _USAGE_INT:
        parsed[name] = _usage_number(payload, name, integer=True)
    for name in _USAGE_REAL:
        parsed[name] = _usage_number(payload, name, integer=False)
    return parsed


def _usage_text(parsed: dict, name: str, fallback: str | None) -> str | None:
    return parsed[name] if name in parsed else fallback


def _upsert_dispatch_usage(conn, dispatch_id: str | None, usage: dict) -> None:
    if not dispatch_id:
        raise ReportError('dispatch_unknown')
    link = conn.execute(
        'SELECT route_id, target_role, model, effort FROM dispatch_links WHERE dispatch_id = ?',
        (dispatch_id,),
    ).fetchone()
    if link is None:
        raise ReportError('dispatch_unknown')
    outcome = conn.execute(
        'SELECT started_at, finished_at FROM outcomes WHERE route_id = ? AND target_role = ?',
        (link['route_id'], link['target_role']),
    ).fetchone()
    requested = _usage_text(usage, 'requested_model', link['model'])
    started = _usage_text(usage, 'started_at', outcome['started_at'] if outcome else None)
    if not requested or not started:
        raise ReportError('usage_invalid')
    values = (
        dispatch_id, link['route_id'], _usage_text(usage, 'session_key', None), _usage_text(usage, 'cli_version', None),
        requested, _usage_text(usage, 'echoed_model', None), _usage_text(usage, 'effort', link['effort']), started,
        _usage_text(usage, 'finished_at', outcome['finished_at'] if outcome else None), usage['wall_seconds'],
        usage['input_tokens'], usage['cache_read_tokens'], usage['cache_write_tokens'], usage['output_tokens'],
        usage['reasoning_tokens'], usage['reasoning_visibility'], _usage_text(usage, 'eval_tag', None),
    )
    assignments = ', '.join(f'{name}=excluded.{name}' for name in _USAGE_COLUMNS if name != 'dispatch_id')
    conn.execute(
        f'INSERT INTO dispatch_usage ({", ".join(_USAGE_COLUMNS)}) VALUES ({", ".join("?" * len(_USAGE_COLUMNS))}) '
        f'ON CONFLICT(dispatch_id) DO UPDATE SET {assignments}',
        values,
    )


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
    return decision_candidate(json.loads(row['payload']), row['role'], candidate_id)


def decision_candidate(payload, role, candidate_id):
    for candidate in (payload['primary'], *payload['fallbacks']):
        if candidate is None:
            continue
        if candidate['candidate_id'] == candidate_id and role in ROLES:
            return StoredCandidate(role, candidate)
        worker = candidate['worker']
        if worker is not None and worker['candidate_id'] == candidate_id and role == 'suborc':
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
    deviation: Deviation | None = None,
) -> tuple[StoredCandidate, sqlite3.Row | None]:
    if candidate_id == 'deviation':
        route = conn.execute('SELECT role FROM decisions WHERE route_id = ?', (route_id,)).fetchone()
        if route is None:
            raise ReportError('route_unknown')
        if phase == 'start' and deviation is None:
            raise ReportError('deviation_required')
        candidate = StoredCandidate(route['role'], {'account': None, 'quota': {'pool': None}})
    else:
        if deviation is not None:
            raise ReportError('deviation_candidate_conflict')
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
    deviation: Deviation | None = None,
) -> bool:
    """Preflight a report before gathering quota facts for a new phase."""
    _, previous = _report_state(conn, route_id, candidate_id, phase, format_utc(now), status, human_rating, deviation)
    return candidate_id != 'deviation' and (previous is None or (phase == 'finish' and previous['finished_at'] is None))


def _bind_dispatch(conn, key, candidate_id, data, link):
    deviation = link.deviation
    actual = (deviation.agent, deviation.model, deviation.effort, deviation.reason) if deviation else (
        data['agent'], data['model'], data['effort'], None,
    )
    row = conn.execute('SELECT * FROM dispatch_links WHERE route_id = ? AND target_role = ?', key).fetchone()
    if row is not None:
        if (row['dispatch_id'] != link.dispatch_id or row['candidate_id'] != candidate_id
                or (link.run_id and row['run_id'] not in (None, link.run_id))
                or tuple(row[field] for field in ('agent', 'model', 'effort', 'reason')) != actual):
            raise ReportError('dispatch_link_conflict')
        if link.run_id and not row['run_id']:
            conn.execute('UPDATE dispatch_links SET run_id = ? WHERE dispatch_id = ?', (link.run_id, link.dispatch_id))
        return
    try:
        conn.execute('INSERT INTO dispatch_links VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                     (link.dispatch_id, link.run_id, *key, candidate_id, *actual))
    except sqlite3.IntegrityError:
        raise ReportError('dispatch_link_conflict') from None


def _report(
    conn, route_id: str, candidate_id: str, phase: str, now: str, windows: list[QuotaRow],
    status: str, human_rating: str | None, link: DispatchLink | None = None, reservation_id: str | None = None,
    usage: dict | None = None, dispatch_id: str | None = None,
) -> ReportReceipt:
    now = format_utc(now)
    try:
        conn.execute('BEGIN IMMEDIATE')
    except sqlite3.OperationalError as error:
        if (getattr(error, 'sqlite_errorcode', 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise ReportError('report_busy') from None
        raise

    with conn:
        candidate, previous = _report_state(conn, route_id, candidate_id, phase, now, status, human_rating,
                                            link.deviation if link else None)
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
            if link is not None:
                _bind_dispatch(conn, key, candidate_id, candidate.data, link)
                if reservation_id is not None:
                    bind_reservation(conn, reservation_id, route_id=route_id, dispatch_id=link.dispatch_id, now=now)
                    if previous is not None and previous['finished_at'] is not None:
                        release_reservation(conn, reservation_id=reservation_id, now=now)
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
            dispatch = conn.execute(
                'SELECT dispatch_id FROM dispatch_links WHERE route_id = ? AND target_role = ?', key,
            ).fetchone()
            if dispatch is not None:
                release_reservation(conn, route_id=route_id, dispatch_id=dispatch['dispatch_id'], now=now)
        if usage is not None:
            _upsert_dispatch_usage(conn, dispatch_id, usage)
    warnings = tuple(flag for flag in UNCERTAIN_FLAGS if any(flag in row['flags'] for row in readings))
    return ReportReceipt(route_id, candidate_id, phase, status, warnings if readings else ('quota_no_data',))


def record_start(conn, route_id: str, candidate_id: str, now: str, windows: list[QuotaRow], *,
                 link: DispatchLink | None = None, reservation_id: str | None = None,
                 usage: dict | None = None) -> ReportReceipt:
    dispatch_id = link.dispatch_id if link is not None else None
    return _report(
        conn, route_id, candidate_id, 'start', now, windows, 'started', None, link, reservation_id, usage, dispatch_id,
    )


def record_finish(
    conn, route_id: str, candidate_id: str, now: str, windows: list[QuotaRow], status: str,
    human_rating: str | None = None, *, usage: dict | None = None, dispatch_id: str | None = None,
) -> ReportReceipt:
    if status not in FINISH_STATUSES or (human_rating is not None and human_rating not in HUMAN_RATINGS):
        raise ReportError('finish_invalid')
    return _report(
        conn, route_id, candidate_id, 'finish', now, windows, status, human_rating, None, None, usage, dispatch_id,
    )


def _comparable_delta(start: dict, end: dict, row, rules: QuotaRules) -> TaskDelta | None:
    if (start['source'] != end['source'] or start['resets_at'] is None or end['resets_at'] is None
            or any(flag in start['flags'] or flag in end['flags'] for flag in UNCERTAIN_FLAGS)):
        return None
    start_observed, end_observed = utc_now(start['observed_at']), utc_now(end['observed_at'])
    started, finished = utc_now(row['started_at']), utc_now(row['finished_at'])
    if not (start_observed <= started <= end_observed <= finished and start_observed < end_observed):
        return None
    if max(started - start_observed, finished - end_observed) > timedelta(minutes=rules.age_minutes(start['source'])):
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
    return [
        delta for _, delta in load_task_delta_samples(
            conn, account, pool, since, now, quota_rules=quota_rules, route_rules=route_rules,
        )
    ]


def load_task_delta_samples(
    conn, account: str, pool: str, since: str, now: str, *, quota_rules: QuotaRules | None = None,
    route_rules: RouteRules | None = None,
) -> list[tuple[sqlite3.Row, TaskDelta]]:
    """Pair each comparable, non-overlapping delta with its recorded outcome."""
    rules = quota_rules if quota_rules is not None else load_quota_rules()
    earliest_start = conn.execute(
        "SELECT min(started_at) FROM outcomes WHERE account = ? AND pool = ? AND status = 'completed' "
        'AND finished_at BETWEEN ? AND ?',
        (account, pool, since, now),
    ).fetchone()[0]
    if earliest_start is None:
        return []
    cutoff = format_utc(utc_now(earliest_start) - timedelta(minutes=max(map(rules.age_minutes, SOURCES))))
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
        at = utc_now(started)
        observed_starts = [
            window['observed_at'] for window in start.values()
            if at - timedelta(minutes=rules.age_minutes(window['source'])) <= utc_now(window['observed_at']) <= at
        ]
        left = min([started, *observed_starts])
        intervals.append((left, finished))
        if row['status'] != 'completed' or not since <= row['finished_at'] <= now:
            continue
        for period in (period for period in PERIODS if period in start and period in end):
            delta = _comparable_delta(start[period], end[period], row, rules)
            if delta is not None:
                deltas.append((start[period]['observed_at'], finished, row, delta))
    starts = sorted(begin for begin, _ in intervals)
    stops = sorted(stop for _, stop in intervals)
    # Starts before the sample ends minus stops at or before it starts.
    # Keep a sample only when its own outcome is the single overlap.
    return [
        (row, delta) for left, right, row, delta in deltas
        if bisect_left(starts, right) - bisect_right(stops, left) == 1
    ]
