"""The quota snapshot shared by the terminal and the read-only Web API."""

from dataclasses import asdict, replace
from datetime import timedelta
import json

from ..timeutil import format_utc
from .collect import latest_balances, latest_credits, latest_quota
from .forecast import forecast, load_samples

_HISTORY_LIMIT = 60


def _latest_sources(conn) -> tuple[dict[str, dict], list[str]]:
    runs = conn.execute("""
        WITH ranked AS (
            SELECT *, row_number() OVER (PARTITION BY source ORDER BY started_at DESC, id DESC) AS rank
            FROM quota_runs
        )
        SELECT source, started_at, ok, error, warnings FROM ranked WHERE rank = 1 ORDER BY id
    """)
    sources = {}
    warnings = {}
    for row in runs:
        sources[row['source']] = {'at': row['started_at'], 'ok': bool(row['ok']), 'error': row['error']}
        warnings.update(dict.fromkeys(json.loads(row['warnings'])))
    return sources, list(warnings)


def read_snapshot(conn, accounts, rules, current, *, include_history=False):
    sources, warnings = _latest_sources(conn)
    today = current.astimezone().date()
    now = format_utc(current)
    cutoff = format_utc(current - timedelta(hours=rules.lookback_hours))
    paused = {account.id: f'account_paused:{account.id}' for account in accounts if account.is_paused(today)}
    warnings.extend(paused.values())
    rows = latest_quota(conn, accounts, now, rules.max_age_minutes)
    rows = [replace(row, flags=(*row.flags, 'paused')) if row.account in paused else row for row in rows]
    tracked_ids = {account.id for account in accounts if account.tracked}
    credits = [item for item in latest_credits(conn, rules.max_age_minutes) if item.account in tracked_ids]
    notes = [
        f'{account.id} subscription ends {account.expires.isoformat()}'
        for account in accounts
        if account.expires is not None and 0 <= (account.expires - today).days <= 30
    ]

    account_reasons = {}
    for warning in warnings:
        code, _, account = warning.partition(':')
        if code in ('agy_usage_error', 'agy_invalid_time', 'grok_inactive_untracked'):
            account_reasons[account] = code
    deepseek = sources.get('deepseek', {})
    for account in accounts:
        if account.agent == 'dsh' and deepseek.get('error'):
            account_reasons[account.id] = deepseek['error']

    readings = []
    for row in rows:
        samples = []
        if row.status == 'ok':
            samples = load_samples(conn, row.account, row.pool, row.period, cutoff, row.source, row.resets_at)
        basis = samples or ([(row.observed_at, row.used_percent)] if row.status == 'ok' else [])
        prediction = forecast(basis, row.resets_at, now, rules, period=row.period)
        reading = dict(
            asdict(row), forecast=asdict(prediction),
            remaining_percent=None if row.used_percent is None else round(100 - row.used_percent, 6),
            reason=account_reasons.get(row.account),
        )
        if include_history:
            reading['history'] = [point for point in samples if point[0] <= now][-_HISTORY_LIMIT:]
        readings.append(reading)

    return {
        'balances': latest_balances(conn, accounts, now, rules.max_age_minutes),
        'rows': readings,
        'reset_credits': [asdict(item) for item in credits],
        'sources': sources,
        'warnings': warnings,
        'notes': notes,
    }
