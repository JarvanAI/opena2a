"""Capture and compare cached routing strategies without recording dispatches."""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
import sqlite3

from .cli_recommend import FixedErrorParser, print_route_error
from .paths import data_dir
from .quota.accounts import AccountError
from .runner import CommandError
from .store import StoreError, open_db
from .strategy import CHOICE_FIELDS, audit, compare, confirm, select_snapshots, snapshot

def _choice_text(choice: dict | None) -> str:
    if choice is None:
        return '—'
    effort = f"/{choice['effort']}" if choice['effort'] else ''
    worker = f" (worker {_choice_text(choice['worker'])})" if choice.get('worker') else ''
    return f"{choice['agent']}/{choice['model']}{effort} {choice['account']}{worker}"


def _print_diff(result: dict) -> None:
    print(f"{result['from']} → {result['to']}")
    print(f"Baseline {result['baseline']}")
    for row in result['comparisons']:
        specialty = f" --specialty {row['specialty']}" if row['specialty'] else ''
        print(f"{row['role']} / {row['task_kind']}{specialty} [{row['status']}]")
        if row['confirm_rules']:
            print("  需要 Human 核对 " + ' '.join(row['confirm_rules']))
        before = row['before'] or {'primary': None, 'fallbacks': []}
        after = row['after'] or {'primary': None, 'fallbacks': []}
        old = [before['primary'], *before['fallbacks']]
        new = [after['primary'], *after['fallbacks']]
        for rank in range(max(len(old), len(new))):
            label = 'Primary' if rank == 0 else f'Fallback {rank}'
            left = _choice_text(old[rank] if rank < len(old) else None)
            right = _choice_text(new[rank] if rank < len(new) else None)
            print(f"  {label} {left if left == right else f'{left} → {right}'}")
        for heading, key in (('Primary reason', 'primary_reasons'), ('Exclusion', 'exclusions')):
            for change in ('removed', 'added'):
                for item in row[key][change]:
                    marker = '-' if change == 'removed' else '+'
                    details = [item[field] for field in CHOICE_FIELDS if item.get(field)]
                    if item.get('paused_until'):
                        details.extend(('until', item['paused_until']))
                    details.extend(item.get('advice_ids', []))
                    print(' '.join([f'  {marker} {heading}', item['rule'], item['fact'], *details]))
    summary = result['summary']
    print(f"{summary['changed_combinations']}/{summary['total']} combinations changed "
          f"({summary['added']} added, {summary['removed']} removed, {summary['changed']} modified)")
    if result['human_review_count']:
        print(f"{result['human_review_count']} 个组合需要 Human 核对")


def main(argv: list[str] | None = None) -> int:
    parser = FixedErrorParser(prog='opena2a strategy', description='Preview routing using cached local facts.')
    commands = parser.add_subparsers(dest='command', required=True)
    capture = commands.add_parser('snapshot', help='Evaluate every role and task kind against cached facts.')
    capture.add_argument('--label', default='strategy', help='Assign a short name to the snapshot.')
    check = commands.add_parser('check', help='Check private expectations against cached routing.')
    check.add_argument('--json', action='store_true')
    check.add_argument('--run', help='Reconcile this Orca Run before checking dispatch records.')
    commands.add_parser('version', help='Print the effective strategy version.')
    for command in (capture, check):
        command.add_argument('--rules', type=Path, help='Preview an alternate routing rules TOML file.')
        command.add_argument('--expectations', type=Path, help='Preview an alternate private expectations file.')
    approval = commands.add_parser('confirm', help='Record a checked snapshot after Human confirmation.')
    approval.add_argument('--snapshot', required=True, help='Filename of a private strategy snapshot.')
    diff = commands.add_parser('diff', help='Compare routing snapshots (defaults to the last confirmed baseline).')
    diff.add_argument('--from', dest='before', type=Path, help='Old snapshot filename or path.')
    diff.add_argument('--to', dest='after', type=Path, help='New snapshot filename or path.')
    diff.add_argument('--json', action='store_true')
    try:
        args = parser.parse_args(argv)
        root = data_dir() / 'strategy'
        if args.command == 'snapshot':
            print(snapshot(root, args.label, rules_path=args.rules, expectations_path=args.expectations))
        elif args.command == 'check':
            dispatch = None
            if args.run:
                from .router.dispatch_audit import audit_run
                from .timeutil import format_utc

                with closing(open_db()) as conn:
                    dispatch = audit_run(conn, args.run, None, format_utc())
            report = audit(rules_path=args.rules, expectations_path=args.expectations, dispatch=dispatch)['expectations']
            if args.json:
                print(json.dumps(report, ensure_ascii=False))
            else:
                for row in report['results']:
                    if row.get('kind') == 'dispatch_recorded' and row['status'] == 'fail':
                        print(f"{row['id']} {row['unrecorded']} unrecorded")
                    for route in row['routes']:
                        scope = '/'.join(filter(None, (route['role'], route['task_kind'], route['specialty'])))
                        print(f"{row['id']} {scope}")
            return int(bool(report['violations']))
        elif args.command == 'version':
            from .cli_recommend import _clock
            from .strategy_version import refresh_version

            now, today = _clock()
            with closing(open_db()) as conn:
                version = refresh_version(conn, now, today)
            print(version)
        elif args.command == 'confirm':
            receipt = confirm(root, args.snapshot)
            print(receipt['snapshot'])
        else:
            result = compare(*select_snapshots(root, args.before, args.after))
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                _print_diff(result)
        return 0
    except CommandError as error:
        print(error.code, file=sys.stderr)
        return 2
    except (AccountError, StoreError, sqlite3.Error, OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        return print_route_error(error)
