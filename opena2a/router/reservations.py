"""Coordinate short-lived quota estimates across dispatching processes."""

from datetime import timedelta
from uuid import uuid4

from ..timeutil import format_utc, utc_now

_TTL_MINUTES = 15


class ReservationError(ValueError):
    pass


def active_reservations(conn, account, pool, *, now=None):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quota_reservations'").fetchone() is None:
        return 0, 0.0
    count, points = conn.execute(
        'SELECT COUNT(*), COALESCE(SUM(estimated_points), 0.0) FROM quota_reservations '
        'WHERE account = ? AND pool = ? AND released_at IS NULL AND expires_at > ?',
        (account, pool, format_utc(now)),
    ).fetchone()
    return count, points


def limiting_window(quota):
    period = quota.capacity.limiting_period
    return max(
        (window for window in quota.windows if window.row is not None and window.status == 'ok'
         and (period is None or window.estimate.period == period)),
        key=lambda window: window.row.used_percent, default=None,
    )


def acquire_reservation(conn, *, candidates, estimated_points_fn, holder=None, ttl_minutes=_TTL_MINUTES, now=None):
    """Reserve the first fitting candidate in the supplied live rank order."""
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        now = format_utc(now)
        expires = format_utc(utc_now(now) + timedelta(minutes=ttl_minutes))
        for candidate in candidates:
            account, pool = candidate.account, candidate.quota.pool
            window = limiting_window(candidate.quota)
            used = window.row.used_percent if window else 0.0
            _, reserved = active_reservations(conn, account, pool, now=now)
            estimated = estimated_points_fn(candidate)
            if (reserved == 0 and used < 100.0) or 100.0 - used - reserved >= estimated:
                reservation_id = uuid4().hex
                conn.execute(
                    'INSERT INTO quota_reservations '
                    '(reservation_id, account, pool, holder, estimated_points, created_at, expires_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (reservation_id, account, pool, holder, estimated, now, expires),
                )
                return reservation_id, candidate
        raise ReservationError('quota_pool_reserved')


def bind_reservation(conn, reservation_id, *, route_id, dispatch_id, now=None):
    """Bind a reservation within the caller's start transaction."""
    cap = format_utc(utc_now(now) + timedelta(minutes=_TTL_MINUTES))
    conn.execute(
        'UPDATE quota_reservations SET route_id = ?, dispatch_id = ?, expires_at = MIN(expires_at, ?) '
        'WHERE reservation_id = ? AND released_at IS NULL',
        (route_id, dispatch_id, cap, reservation_id),
    )


def release_reservation(conn, *, reservation_id=None, route_id=None, dispatch_id=None, now=None):
    """Release matching holds within the caller's transaction."""
    filters = []
    values = [format_utc(now)]
    for column, value in (('reservation_id', reservation_id), ('route_id', route_id), ('dispatch_id', dispatch_id)):
        if value is not None:
            filters.append(f'{column} = ?')
            values.append(value)
    if not filters:
        raise ValueError('reservation_identity_required')
    conn.execute(
        'UPDATE quota_reservations SET released_at = ? WHERE released_at IS NULL AND ' + ' AND '.join(filters),
        values,
    )
