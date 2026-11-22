"""Durable source refreshes shared by the daemon and interactive commands."""

from datetime import timedelta
import json

from ..timeutil import format_utc, utc_now
from .accounts import is_account_id
from .collect import COLLECTABLE_SOURCES

_AGENT_SOURCES = {
    'antigravity': ('agy-auth', 'orca'),
    'claude': ('orca',),
    'codex': ('codex-auth', 'codex-log', 'orca'),
    'cursor': ('orca',),
    'dsh': ('deepseek',),
    'grok': ('grok-switch', 'orca'),
}
_KINDS = frozenset({'limit', 'auth', 'switch', 'recommend', 'claude_backup'})
_THROTTLE = timedelta(minutes=15)


def request_refresh(conn, kind, account, agent, now, *, sources=None):
    if kind not in _KINDS or not is_account_id(account):
        return False
    relevant = _AGENT_SOURCES.get(agent, ())
    source_set = tuple(source for source in relevant if sources is None or source in sources)
    if not source_set:
        return False
    now = format_utc(now)
    cutoff = format_utc(utc_now(now) - _THROTTLE)
    with conn:
        inserted = conn.execute('''
            INSERT INTO quota_refresh_requests VALUES (?, ?, ?, ?, NULL)
            ON CONFLICT(kind, account) DO UPDATE SET sources = excluded.sources,
                requested_at = excluded.requested_at, attempted_at = NULL
            WHERE attempted_at <= ?
        ''', (kind, account, json.dumps(source_set), now, cutoff))
    return inserted.rowcount > 0


def pending_sources(conn, now, *, claim=False):
    now = format_utc(now)
    rows = conn.execute('''
        SELECT kind, account, sources, requested_at FROM quota_refresh_requests
        WHERE attempted_at IS NULL AND requested_at <= ?
    ''', (now,)).fetchall()
    if claim:
        with conn:
            conn.executemany('''
                UPDATE quota_refresh_requests SET attempted_at = ?
                WHERE kind = ? AND account = ? AND requested_at = ? AND attempted_at IS NULL
            ''', ((now, row['kind'], row['account'], row['requested_at']) for row in rows))
    return {source for row in rows for source in json.loads(row['sources']) if source in COLLECTABLE_SOURCES}
