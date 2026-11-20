"""Show subscription details and quota windows from the local cache."""

import argparse
from collections import defaultdict
from contextlib import closing, nullcontext
from datetime import timedelta
import json
import sqlite3
import sys

from .cli_quota import _percent, _table
from .paths import db_path
from .quota.accounts import AccountError, SINGLE_ACCOUNT_AGENTS, load_accounts
from .quota.collect import OBSERVATION_ORDER, latest_active, latest_credits, latest_quota
from .quota.forecast import load_quota_rules
from .quota.model import POOLS, period_for_minutes
from .store import open_db_readonly
from .timeutil import format_utc, utc_now

_RESET_HISTORY = """
    FROM quota_observations JOIN quota_runs ON quota_runs.id = run_id
    WHERE quota_runs.ok = 1 AND account = ? AND agent = ? AND pool = ? AND period = ?
      AND resets_at IS NOT NULL
"""
_PERIOD_LENGTHS = {'5h': timedelta(hours=5), 'weekly': timedelta(days=7)}


def _local_timestamp(value):
    if value is None:
        return '-'
    local = utc_now(value).astimezone()
    offset = local.strftime('%z')
    return f'{local:%Y-%m-%d %H:%M} {offset[:3]}:{offset[3:5]}'


def _reset_times(conn, row, now):
    key = (row.account, row.agent, row.pool, row.period)
    recorded = row.resets_at
    if recorded is None:
        latest = conn.execute(
            f'SELECT resets_at {_RESET_HISTORY} ORDER BY {OBSERVATION_ORDER} LIMIT 1', key,
        ).fetchone()
        if latest is None:
            return None, None, None
        recorded = latest['resets_at']
    reset = utc_now(recorded)
    if reset > now:
        return recorded, recorded, 'recorded'

    period = _PERIOD_LENGTHS.get(row.period)
    if row.period == 'monthly':
        previous = conn.execute(f'SELECT max(resets_at) {_RESET_HISTORY} AND resets_at < ?', (*key, recorded)).fetchone()[0]
        if previous is None:
            return recorded, None, None
        period = reset - utc_now(previous)
        if period_for_minutes(period.total_seconds() / 60) != 'monthly':
            return recorded, None, None
    next_reset = reset + period * ((now - reset) // period + 1)
    return recorded, format_utc(next_reset), 'projected'


def _subscriptions(conn, accounts, now):
    windows = defaultdict(list)
    active, credits = {}, {}
    if conn is not None:
        max_age = load_quota_rules().max_age_minutes
        at = format_utc(now)
        conn.execute('BEGIN')
        for row in latest_quota(conn, accounts, at, max_age):
            if row.pool not in POOLS:
                continue
            recorded, next_reset, source = _reset_times(conn, row, now)
            windows[row.account].append({
                'pool': row.pool, 'period': row.period, 'used_percent': row.used_percent,
                'observed_at': row.observed_at, 'stale': 'stale' in row.flags,
                'last_recorded_reset_at': recorded, 'next_reset_at': next_reset, 'next_reset_source': source,
            })
        active = {agent: entry.account for agent, entry in latest_active(conn, accounts, at, max_age).items()}
        credits = {item.account: {'available': item.available, 'expiries': item.expiries}
                   for item in latest_credits(conn, max_age)}

    today = now.astimezone().date()
    result = []
    for account in accounts:
        status = 'tracked' if account.tracked else 'untracked'
        if account.expires is not None and account.expires < today:
            status = 'expired'
        elif account.is_paused(today):
            status = 'paused'
        known_active = active.get(account.agent)
        is_active = None
        if account.tracked and known_active is not None:
            is_active = account.id == known_active
        elif account.agent in SINGLE_ACCOUNT_AGENTS and windows[account.id]:
            is_active = True
        result.append({
            'id': account.id, 'agent': account.agent, 'plan': account.plan,
            'status': status, 'active': is_active,
            'paused_until': account.paused_until.isoformat() if account.paused_until is not None else None,
            'expires': account.expires.isoformat() if account.expires is not None else None,
            'renews_on': account.renews_on.isoformat() if account.renews_on is not None else None,
            'windows': windows[account.id], 'reset_credits': credits.get(account.id) if account.tracked else None,
        })
    return result


def _print_subscriptions(accounts):
    _table(('account', 'agent', 'plan', 'status', 'active', 'paused_until', 'expires', 'renews_on'), [
        (account['id'], account['agent'], account['plan'] or '-', account['status'],
         {True: 'yes', False: 'no', None: 'unknown'}[account['active']], account['paused_until'] or '-',
         account['expires'] or '-', account['renews_on'] or '-')
        for account in accounts
    ])
    windows = []
    for account in accounts:
        for row in account['windows']:
            next_reset = _local_timestamp(row['next_reset_at'])
            if row['next_reset_source'] == 'projected':
                next_reset += ' (projected)'
            used = _percent(row['used_percent']) + (' (stale)' if row['stale'] else '')
            windows.append((account['id'], row['pool'], row['period'], used, _local_timestamp(row['observed_at']),
                            _local_timestamp(row['last_recorded_reset_at']), next_reset))
    if windows:
        print()
        _table(('account', 'pool', 'window', 'used', 'observed', 'recorded reset', 'next reset'), windows)
    for account in accounts:
        credits = account['reset_credits']
        if credits is not None:
            expiry_times = ', '.join(map(_local_timestamp, credits['expiries']))
            expiries = ', expires ' + expiry_times if expiry_times else ''
            print(f'{account["id"]} reset cards  {credits["available"]} available{expiries}')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='opena2a accounts', description='Show local subscription details')
    commands = parser.add_subparsers(dest='command', required=True)
    show = commands.add_parser('show', help='Display subscriptions and cached quota windows')
    show.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    try:
        accounts = load_accounts()
        path = db_path()
        database = closing(open_db_readonly(path)) if path.exists() else nullcontext()
        with database as conn:
            subscriptions = _subscriptions(conn, accounts, utc_now())
    except AccountError as error:
        print(error.cli_message(), file=sys.stderr)
        return 2
    except (OSError, ValueError, OverflowError, sqlite3.Error):
        print('accounts_io_error', file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({'accounts': subscriptions}, indent=2))
    else:
        _print_subscriptions(subscriptions)
    return 0
