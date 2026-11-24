"""CLI for refreshing quota, displaying forecasts, and summarizing cache use."""

import argparse
from contextlib import closing, nullcontext
import json
import sqlite3
import sys

from .catalog.inventory import AGENTS
from .daemon.service import collect_scheduled, refresh_after_switch
from .paths import data_dir, db_path
from .quota.accounts import AccountError, load_accounts
from .quota.cache_stats import collect_cache_stats, summarize
from .quota.collect import COLLECTABLE_SOURCES, collect_quota
from .quota.forecast import load_quota_rules
from .quota.model import QuotaSourceError
from .quota.monthly_capacity import monthly_pool_capacity
from .quota.snapshot import read_snapshot
from .quota.usage import sync_usage, usage_summary
from .runner import CommandError, run_command
from .store import StoreError, open_db, open_db_readonly
from .timeutil import utc_now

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


def _format_forecast(value: dict) -> str:
    if value["status"] in ('exhausts_before_reset', 'exhausts'):
        suffix = ' (before reset)' if value["status"] == 'exhausts_before_reset' else ''
        return f'out ~{_local_time(value["exhausts_at"])}{suffix}'
    if value["status"] == 'lasts_to_reset':
        return f'~{_percent(value["unused_at_reset"])} unused at reset'
    return {'idle': 'idle', 'exhausted': 'exhausted', 'reset_passed': 'reset passed'}.get(value["status"], '-')


def _refresh(conn, accounts, args, rules) -> int:
    result = collect_scheduled(
        conn, root=data_dir(), collector=collect_quota, force=True, accounts=accounts,
        runner=run_command, sources=args.source,
        max_age_minutes=rules,
    )
    if result is None:
        return 2
    for source, status in result.statuses.items():
        count = f' ({result.counts[source]} observations)' if status == 'ok' else ''
        print(f'{source}: {status}{count}')
    _print_warnings(result.warnings)
    return 0 if 'ok' in result.statuses.values() else 2


def _balance_state(row, sources) -> str:
    error = sources.get('deepseek', {}).get('error')
    return ','.join(filter(None, (error, 'stale' if row['stale'] else None,
                                  None if row['is_available'] else 'unavailable'))) or 'ok'


def _show(conn, accounts, args, rules) -> int:
    if not args.cached:
        collected = collect_scheduled(
            conn, root=data_dir(), collector=collect_quota, accounts=accounts, runner=run_command,
            quota_rules=rules,
        )
        if collected is not None:
            print('refreshing due quota sources', file=sys.stderr)

    if args.agent:
        accounts = [account for account in accounts if account.agent in args.agent]
    snapshot = read_snapshot(conn, accounts, rules, utc_now())
    if args.json:
        print(json.dumps(snapshot, indent=2))
        return 0

    sources = snapshot['sources']
    rows = snapshot['rows']
    warnings = snapshot['warnings']
    _print_warnings(warnings)
    _print_warnings([
        f"source_{source.replace('-', '_')}_{status['error']}"
        for source, status in sources.items() if not status['ok']
    ])
    balances = snapshot['balances']
    if args.compact:
        balance_accounts = {row['account'] for row in balances}
        _table(
            ('account', 'agent', 'pool', 'window', 'left', 'reset', 'exhaustion', 'checked', 'state'),
            [
                (
                    row['account'], row['agent'], row['pool'] or '-', row['period'] or '-',
                    _percent(row['remaining_percent']), _local_time(row['resets_at']),
                    _format_forecast(row['forecast']), _local_time(row['observed_at']),
                    ','.join(filter(None, (row['reason'], *row['flags'])))
                    or ('-' if row['status'] == 'ok' else row['status']),
                )
                for row in rows if row['account'] not in balance_accounts or row['pool'] is not None
            ] + [
                (row['account'], 'dsh', 'balance', '-', f'{row["total_balance"]} {row["currency"]}',
                 '-', '-', _local_time(row['observed_at']), _balance_state(row, sources))
                for row in balances
            ],
        )
    else:
        _table(
            ('account', 'agent', 'pool', 'period', 'used', 'reset', 'observed', 'source', 'forecast', 'flags'),
            [
                (
                    row['account'], row['agent'], row['pool'] or '-', row['period'] or '-',
                    _percent(row['used_percent']), _local_time(row['resets_at']),
                    _local_time(row['observed_at']), row['source'] or '-', _format_forecast(row['forecast']),
                    ','.join(row['flags'] if row['status'] == 'ok' else (row['status'], *row['flags'])) or '-',
                )
                for row in rows
            ],
        )
    if not args.compact:
        for row in balances:
            state = _balance_state(row, sources)
            print(f'balance {row["account"]}: {row["total_balance"]} {row["currency"]}'
                  f', checked {_local_time(row["observed_at"])} ({state})')
    for item in snapshot['reset_credits']:
        expiry = f', next expires {_local_time(item["expiries"][0])}' if item['expiries'] else ''
        print(f'reset credits {item["account"]}: {item["available"]} available{expiry}')
    for note in snapshot['notes']:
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


def _capacity(conn, args) -> int:
    rows = [row for row in monthly_pool_capacity(conn, months=args.months, now=utc_now())
            if (args.account is None or row['account'] == args.account)
            and (args.model is None or row['model'] == args.model)]
    if args.json:
        print(json.dumps({'rows': rows}, indent=2, ensure_ascii=False))
    else:
        _table(
            ('MONTH', 'ACCOUNT', 'POOL', 'MODEL', 'EFFORT', 'PERIOD', 'SAMPLES', 'PTS/TASK', 'EST.TASKS', 'MOM_CHANGE'),
            [
                (row['month'], row['account'], row['pool'], row['model'] or '-', row['effort'] or '-', row['period'],
                 str(row['sample_count']), _number(row['median_points_per_task']),
                 _number(row['estimated_tasks_per_window']), _number(row['capacity_change_percent'], '+.1f', '%'))
                for row in rows
            ],
        )
    return 0


def _usage(args) -> int:
    path = db_path()
    if args.sync:
        database = closing(open_db(path))
    else:
        database = closing(open_db_readonly(path)) if path.is_file() else nullcontext()
    try:
        with database as conn:
            sync = sync_usage(conn, runner=run_command) if args.sync else None
            rows = usage_summary(conn, days=args.days, agent=args.agent, model=args.model)
    except QuotaSourceError as error:
        print(f'usage_{error.code}', file=sys.stderr)
        return 2
    failed = sync is not None and sync['status'] != 'ok'
    if args.json:
        payload = {'rows': rows}
        if sync is not None:
            payload['sync'] = sync
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        _table(
            ('AGENT', 'MODEL', 'SESSIONS', 'INPUT', 'OUTPUT', 'CACHE_READ', 'CACHE_HIT', 'TOK/S'),
            [
                (row['agent'], row['model'], str(row['sessions']), str(row['input_tokens']),
                 str(row['output_tokens']), str(row['cache_read_tokens']),
                 _number(row['cache_hit_ratio'], '.1%'), _number(row['median_tokens_per_second']))
                for row in rows
            ],
        )
        if failed:
            print(f'agentsview_{sync["error"]}', file=sys.stderr)
    return 2 if failed else 0


def _number(value, spec='.1f', suffix=''):
    return f'{value:{spec}}{suffix}' if value is not None else '-'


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
        '--source', action='append', choices=COLLECTABLE_SOURCES,
        help='--source orca alone cannot attribute quotas for agents with multiple accounts. '
             'Codex, Antigravity, and Grok require their matching switch-tool sources.',
    )
    switched = commands.add_parser('switch-complete', help='Refresh quota after verifying an account switch.')
    switched.add_argument('--agent', required=True, choices=('antigravity', 'codex', 'grok'))
    switched.add_argument('--account', required=True, help='Configured account placeholder.')
    show = commands.add_parser('show', help='Display current quota and forecasts')
    show.add_argument('--json', action='store_true')
    show.add_argument('--agent', action='append', choices=AGENTS)
    show.add_argument('--cached', action='store_true')
    show.add_argument('--compact', action='store_true', help='Show a compact remaining-quota table')
    cache = commands.add_parser('cache', help='Summarize agentsview cache hit rates')
    cache.add_argument('--days', type=_days, default=7)
    cache.add_argument('--json', action='store_true')
    usage = commands.add_parser('usage', help='Summarize cached session token usage by agent and model')
    usage.add_argument('--days', type=_days, default=30)
    usage.add_argument('--agent', choices=AGENTS)
    usage.add_argument('--model', help='Filter by model ID')
    usage.add_argument('--sync', action='store_true', help='Import changes from the local agentsview archive first')
    usage.add_argument('--json', action='store_true')
    capacity = commands.add_parser('capacity', help='Report observed monthly pool capacity by model and effort')
    capacity.add_argument('--months', type=int, default=6, help='UTC calendar months including the current month')
    capacity.add_argument('--account', help='Filter by configured account placeholder')
    capacity.add_argument('--model', help='Filter by model ID')
    capacity.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.command == 'capacity' and args.months < 1:
        capacity.error('--months must be positive')
    if args.command == 'usage' and args.days >= utc_now().toordinal():
        usage.error('--days exceeds the supported date range')
    try:
        if args.command == 'cache':
            with closing(open_db()) as conn:
                return _cache(conn, args)
        if args.command == 'usage':
            return _usage(args)
        if args.command == 'capacity':
            with closing(open_db()) as conn, conn:
                conn.execute('BEGIN')
                return _capacity(conn, args)
        accounts = load_accounts()
        rules = load_quota_rules()
        with closing(open_db()) as conn:
            if args.command == 'refresh':
                return _refresh(conn, accounts, args, rules)
            if args.command == 'switch-complete':
                if not any(account.tracked and (account.agent, account.id) == (args.agent, args.account)
                           for account in accounts):
                    print('switch_account_unknown', file=sys.stderr)
                    return 2
                requested = refresh_after_switch(conn, root=data_dir(), accounts=accounts, quota_rules=rules,
                                                 agent=args.agent, account=args.account,
                                                 collector=collect_quota, runner=run_command)
                print('refresh requested' if requested else 'refresh already scheduled or throttled')
                return 0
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
