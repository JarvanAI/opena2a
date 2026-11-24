"""Read archived session telemetry from agentsview into the private quota database."""

from datetime import timedelta
from hashlib import sha256
import json
import re
from statistics import median

from ..catalog.inventory import AGENTS
from ..runner import CommandError, run_command
from ..timeutil import format_utc, utc_now
from .model import QuotaSourceError

_SOURCE = 'agentsview'
_AGENT_ALIASES = {'antigravity-cli': 'antigravity', 'deepseek-harness': 'dsh'}
_TOKEN_FIELDS = (
    ('input_tokens', 'input_tokens'),
    ('output_tokens', 'output_tokens'),
    ('cache_read_tokens', 'cache_read_input_tokens'),
    ('cache_write_tokens', 'cache_creation_input_tokens'),
)
_MODEL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
_AGY_MODEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9. -]{0,100} \([A-Za-z0-9-]{1,24}\)')
_GET_CURSOR = 'SELECT active_since, synced_at FROM usage_cursor WHERE source = ?'


def _stamp(value) -> str:
    return value.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _digest(*values) -> str:
    return sha256(json.dumps(values).encode('ascii')).hexdigest()


def _read_json(runner, *args, **kwargs) -> dict:
    # Keep stdout and stderr (including error payloads) out of diagnostics.
    output = runner([_SOURCE, 'session', *args, '--json'], **kwargs)
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        raise QuotaSourceError('bad_json') from None
    if not isinstance(payload, dict) or 'error' in payload:
        raise QuotaSourceError('schema')
    return payload


def _sessions(runner, since):
    args = ['list', '--limit', '500', '--include-automated', '--include-one-shot']
    if since is not None:
        args.extend(['--active-since', since])
    page = []
    seen = set()
    while True:
        payload = _read_json(runner, *args, *page)
        sessions = payload.get('sessions')
        cursor = payload.get('next_cursor')
        if not isinstance(sessions, list) or (cursor is not None and not isinstance(cursor, str)):
            raise QuotaSourceError('schema')
        if cursor and (cursor in seen or cursor.startswith('-')):
            raise QuotaSourceError('schema')
        for session in sessions:
            if not isinstance(session, dict) or not isinstance(session.get('agent'), str):
                raise QuotaSourceError('schema')
            yield session
        if not cursor:
            return
        seen.add(cursor)
        page = ['--cursor', cursor]


def _session_times(session):
    started, ended = session.get('started_at'), session.get('ended_at')
    try:
        if not isinstance(started, str) or (ended is not None and not isinstance(ended, str)):
            raise ValueError
        return utc_now(started), utc_now(ended) if ended else None
    except (ValueError, OverflowError):
        raise QuotaSourceError('schema') from None


def _token_usage(runner, session_id, agent):
    # agentsview exits 3 with a valid usage document when token data is absent.
    payload = _read_json(runner, 'usage', session_id, '--no-sync', ok_exit_codes=(0, 3))
    breakdown = payload.get('breakdown')
    if payload.get('session_id') != session_id or not isinstance(breakdown, list):
        raise QuotaSourceError('schema')
    totals = {}
    for entry in breakdown:
        if not isinstance(entry, dict):
            raise QuotaSourceError('schema')
        model = entry.get('model')
        if not isinstance(model, str) or not (
            _MODEL_ID.fullmatch(model) or (agent == 'antigravity' and _AGY_MODEL.fullmatch(model))
        ):
            model = 'unknown'
        counts = totals.setdefault(model, [0] * len(_TOKEN_FIELDS))
        for index, (_, key) in enumerate(_TOKEN_FIELDS):
            count = entry.get(key)
            if type(count) is not int or not 0 <= count < 2**63 - counts[index]:
                raise QuotaSourceError('schema')
            counts[index] += count
    if not totals:
        has_tokens = payload.get('has_token_data')
        if has_tokens is True:
            # Older archive entries can have a session total with no model breakdown.
            output = payload.get('total_output_tokens')
            if type(output) is not int or not 0 <= output < 2**63:
                raise QuotaSourceError('schema')
            totals['unknown'] = [0, output, 0, 0]
        elif has_tokens is not False:
            raise QuotaSourceError('schema')
    return totals


def sync_usage(conn, *, runner=run_command) -> dict:
    """Import changed sessions and advance the activity watermark in one transaction."""
    cursor = conn.execute(_GET_CURSOR, (_SOURCE,)).fetchone()
    since = cursor[0] if cursor is not None else None
    watermark = since
    synced_at = _stamp(utc_now())
    changed = {}
    try:
        for session in _sessions(runner, since):
            started, ended = _session_times(session)
            # Keep the final second inclusive to catch ties and subsecond revisions.
            activity = format_utc(ended or started)
            watermark = max(watermark, activity) if watermark is not None else activity
            agent = _AGENT_ALIASES.get(session['agent'], session['agent'])
            if agent not in AGENTS:
                continue
            raw_id = session.get('id')
            if not isinstance(raw_id, str) or not raw_id or raw_id.startswith('-'):
                raise QuotaSourceError('schema')
            session_id = _digest(agent, raw_id)
            revision = _digest(session.get('transcript_revision'), session['started_at'], session.get('ended_at'))
            previous = conn.execute(
                'SELECT revision_digest FROM usage_sessions WHERE session_id = ? LIMIT 1', (session_id,)
            ).fetchone()
            if previous is not None and previous[0] == revision:
                continue
            totals = _token_usage(runner, raw_id, agent)
            duration = (ended - started).total_seconds() if ended is not None and ended >= started else None
            rows = []
            for model, counts in (totals or {'unknown': [0] * len(_TOKEN_FIELDS)}).items():
                _, output_tokens, _, _ = counts
                speed = output_tokens / duration if totals and duration else None
                rows.append((session_id, agent, model, _stamp(started), _stamp(ended) if ended else None,
                             *counts, duration, speed, _SOURCE, synced_at, revision))
            changed[session_id] = rows
    except CommandError as error:
        status = 'unavailable' if error.code == 'not_installed' else 'error'
        return {'status': status, 'error': error.code}
    except QuotaSourceError as error:
        return {'status': 'error', 'error': error.code}

    if changed or watermark != since:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute(_GET_CURSOR, (_SOURCE,)).fetchone() != cursor:
                return {'status': 'error', 'error': 'sync_conflict'}
            for session_id, rows in changed.items():
                conn.execute('DELETE FROM usage_sessions WHERE session_id = ?', (session_id,))
                conn.executemany("""
                    INSERT INTO usage_sessions (
                        session_id, agent, model, started_at, ended_at, input_tokens, output_tokens,
                        cache_read_tokens, cache_write_tokens, duration_seconds, tokens_per_second,
                        source, synced_at, revision_digest
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, rows)
            conn.execute("""
                INSERT INTO usage_cursor (source, active_since, synced_at) VALUES (?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    active_since = excluded.active_since, synced_at = excluded.synced_at
            """, (_SOURCE, watermark, synced_at))
    return {'status': 'ok', 'sessions': len(changed)}


def usage_summary(conn, *, days=30, agent=None, model=None, now=None) -> list[dict]:
    """Summarize sessions active in the requested trailing window by agent and model."""
    try:
        cutoff = _stamp(utc_now(now) - timedelta(days=days))
    except OverflowError:
        raise QuotaSourceError('invalid_days') from None
    if conn is None or conn.execute("""
        SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'usage_sessions'
    """).fetchone() is None:
        return []
    conditions = ['COALESCE(ended_at, started_at) >= ?']
    values = [cutoff]
    if agent is not None:
        conditions.append('agent = ?')
        values.append(agent)
    if model is not None:
        conditions.append('model = ?')
        values.append(model)
    rows = conn.execute(f"""
        SELECT agent, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, tokens_per_second
        FROM usage_sessions WHERE {' AND '.join(conditions)}
    """, values)
    groups = {}
    token_fields = [field for field, _ in _TOKEN_FIELDS]
    for row in rows:
        key = (row['agent'], row['model'])
        if key not in groups:
            groups[key] = ({'sessions': 0, **dict.fromkeys(token_fields, 0)}, [])
        counts, speeds = groups[key]
        counts['sessions'] += 1
        for field in token_fields:
            counts[field] += row[field]
        if row['tokens_per_second'] is not None:
            speeds.append(row['tokens_per_second'])

    summary = []
    for (agent, model), (counts, speeds) in sorted(groups.items()):
        denominator = counts['input_tokens'] + counts['cache_read_tokens']
        summary.append({
            'agent': agent, 'model': model, **counts,
            'cache_hit_ratio': counts['cache_read_tokens'] / denominator if denominator else None,
            'median_tokens_per_second': median(speeds) if speeds else None,
        })
    return summary
