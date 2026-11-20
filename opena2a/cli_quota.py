"""CLI for refreshing quota, displaying forecasts, and summarizing cache use."""

import argparse
from contextlib import closing
from dataclasses import asdict, replace
from datetime import timedelta
import json
import sqlite3
import sys

from .catalog.inventory import AGENTS
from .daemon.service import collect_scheduled
from .paths import data_dir
from .quota.accounts import AccountError, load_accounts
from .quota.cache_stats import collect_cache_stats, summarize
from .quota.collect import SOURCES, collect_quota, latest_credits, latest_quota, needs_refresh
from .quota.forecast import Forecast, forecast, load_quota_rules, load_samples
from .quota.model import QuotaSourceError
from .runner import CommandError, run_command
from .store import StoreError, open_db
from .timeutil import format_utc, utc_now

_CACHE_SOURCE = 'agentsview usage daily'


def _print_warnings(warnings: list[str]) -> None:
    for warning in warnings:
        print(f'warning: {warning}', file=sys.stderr)


def _table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    values = [headers, *rows]
    widths = [max(map(len, column)) for column in zip(*values)]
    for row in values:
        print('  '.join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())


def _local_time(value: str | None) -> str:
    return utc_now(value).astimezone().strftime('%m-%d %H:%M') if value is not None else '-'


def _percent(value: float | None) -> str:
    return f'{value:.0f}%' if value is not None else '-'


def _format_forecast(value: Forecast) -> str:
    if value.status in ('exhausts_before_reset', 'exhausts'):
        suffix = ' (before reset)' if value.status == 'exhausts_before_reset' else ''
        return f'out ~{_local_time(value.exhausts_at)}{suffix}'
    if value.status == 'lasts_to_reset':
        return f'~{_percent(value.unused_at_reset)} unused at reset'
    return {'idle': 'idle', 'exhausted': 'exhausted', 'reset_passed': 'reset passed'}.get(value.status, '-')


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


def _refresh(conn, accounts, args, rules) -> int:
    result = collect_scheduled(
        conn, root=data_dir(), collector=collect_quota, force=True, accounts=accounts,
        runner=run_command, sources=args.source,
        max_age_minutes=rules.max_age_minutes,
    )
    if result is None:
        return 2
    for source, status in result.statuses.items():
        count = f' ({result.counts[source]} observations)' if status == 'ok' else ''
        print(f'{source}: {status}{count}')
    _print_warnings(result.warnings)
    return 0 if 'ok' in result.statuses.values() else 2


def _show(conn, accounts, args, rules) -> int:
    if not args.cached and needs_refresh(conn, max_age_minutes=rules.max_age_minutes):
        collected = collect_scheduled(
            conn, root=data_dir(), collector=collect_quota, accounts=accounts, runner=run_command,
            schedule_minutes=rules.max_age_minutes, max_age_minutes=rules.max_age_minutes,
        )
        if collected is not None:
            print(f'refreshing quota (older than {rules.max_age_minutes} minutes)', file=sys.stderr)

    sources, warnings = _latest_sources(conn)
    current = utc_now()
    today = current.astimezone().date()
    now = format_utc(current)
    cutoff = format_utc(current - timedelta(hours=rules.lookback_hours))
    if args.agent:
        accounts = [account for account in accounts if account.agent in args.agent]
    paused = {account.id: f'account_paused:{account.id}' for account in accounts if account.is_paused(today)}
    warnings.extend(paused.values())
    rows = latest_quota(conn, accounts, now, rules.max_age_minutes)
    rows = [replace(row, flags=(*row.flags, 'paused')) if row.account in paused else row for row in rows]
    forecasts = []
    for row in rows:
        samples = []
        if row.status == 'ok':
            samples = load_samples(conn, row.account, row.pool, row.period, cutoff, row.source, row.resets_at)
            if not samples:
                samples = [(row.observed_at, row.used_percent)]
        forecasts.append(forecast(samples, row.resets_at, now, rules, period=row.period))

    tracked_ids = {account.id for account in accounts if account.tracked}
    credits = [item for item in latest_credits(conn, rules.max_age_minutes) if item.account in tracked_ids]
    notes = [
        f'{account.id} subscription ends {account.expires.isoformat()}'
        for account in accounts
        if account.expires is not None and 0 <= (account.expires - today).days <= 30
    ]
    if args.json:
        print(json.dumps({
            'rows': [dict(asdict(row), forecast=asdict(value)) for row, value in zip(rows, forecasts)],
            'reset_credits': [asdict(item) for item in credits],
            'sources': sources,
            'warnings': warnings,
            'notes': notes,
        }, indent=2))
        return 0

    _print_warnings(warnings)
    _print_warnings([
        f"source_{source.replace('-', '_')}_{status['error']}"
        for source, status in sources.items() if not status['ok']
    ])
    _table(
        ('account', 'agent', 'pool', 'period', 'used', 'reset', 'observed', 'source', 'forecast', 'flags'),
        [
            (
                row.account, row.agent, row.pool or '-', row.period or '-', _percent(row.used_percent),
                _local_time(row.resets_at), _local_time(row.observed_at), row.source or '-',
                _format_forecast(value),
                ','.join(row.flags if row.status == 'ok' else (row.status, *row.flags)) or '-',
            )
            for row, value in zip(rows, forecasts)
        ],
    )
    for item in credits:
        expiry = f', next expires {_local_time(item.expiries[0])}' if item.expiries else ''
        print(f'reset credits {item.account}: {item.available} available{expiry}')
    for note in notes:
        print(f'note: {note}')
    return 0


def _cache(conn, args) -> int:
    try:
        data = summarize(collect_cache_stats(conn, runner=run_command, days=args.days))
    except (CommandError, QuotaSourceError) as error:
        print(f'agentsview_{error.code}', file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({'rows': data, 'source': _CACHE_SOURCE}, indent=2))
    else:
        _table(
            ('model', 'input', 'cache_read', 'cache_write', 'hit'),
            [
                (
                    row['model'], str(row['input_tokens']), str(row['cache_read_tokens']),
                    str(row['cache_write_tokens']),
                    f"{row['hit_rate']:.1%}" if row['hit_rate'] is not None else '-',
                )
                for row in data
            ],
        )
        print(f'source: {_CACHE_SOURCE}')
    return 0


def _days(value: str) -> int:
    days = int(value)
    if days < 1:
        raise argparse.ArgumentTypeError('days must be positive')
    return days


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='opena2a quota', description='Show local account quota and cache use')
    commands = parser.add_subparsers(dest='command', required=True)
    refresh = commands.add_parser('refresh', help='Collect and store fresh quota facts')
    refresh.add_argument(
        '--source', action='append', choices=SOURCES,
        help='--source orca alone cannot attribute quotas for agents with multiple accounts. '
             'Codex, Antigravity, and Grok require their matching switch-tool sources.',
    )
    show = commands.add_parser('show', help='Display current quota and forecasts')
    show.add_argument('--json', action='store_true')
    show.add_argument('--agent', action='append', choices=AGENTS)
    show.add_argument('--cached', action='store_true')
    cache = commands.add_parser('cache', help='Summarize agentsview cache hit rates')
    cache.add_argument('--days', type=_days, default=7)
    cache.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)

    try:
        if args.command == 'cache':
            with closing(open_db()) as conn:
                return _cache(conn, args)
        accounts = load_accounts()
        rules = load_quota_rules()
        with closing(open_db()) as conn:
            if args.command == 'refresh':
                return _refresh(conn, accounts, args, rules)
            return _show(conn, accounts, args, rules)
    except AccountError as error:
        if error.code == 'missing':
            print('accounts_missing: copy opena2a/data/accounts.example.toml to ~/.config/opena2a/accounts.toml and fill it',
                  file=sys.stderr)
        else:
            print(error.cli_message(), file=sys.stderr)
    except StoreError as error:
        print(f'store_{error.code}', file=sys.stderr)
    except (OSError, sqlite3.Error):
        print('quota_io_error', file=sys.stderr)
    return 2
