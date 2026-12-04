"""Capture and compare cached routing strategies without recording dispatches."""

from __future__ import annotations

import json
from contextlib import closing
from math import ceil
from pathlib import Path
import sqlite3
import sys

from .cli_recommend import FixedErrorParser, print_route_error
from .paths import data_dir
from .quota.accounts import AccountError
from .router.rules import (
    RouteRulesError, active_strategy_profile, effective_rules_path, list_strategy_profiles,
    load_route_rules, set_active_strategy_profile,
)
from .runner import CommandError
from .store import StoreError, open_db
from .strategy import CHOICE_FIELDS, audit, compare, confirm, mark_reviewed, read_snapshot, select_snapshots, snapshot
from .strategy_lifecycle import record_approval_event, rule_lifecycle


def _choice_text(choice: dict | None) -> str:
    if choice is None:
        return '—'
    effort = f"/{choice['effort']}" if choice['effort'] else ''
    worker = f" (worker {_choice_text(choice['worker'])})" if choice.get('worker') else ''
    return f"{choice['agent']}/{choice['model']}{effort} {choice['account']}{worker}"


def _print_expiry(report: dict, *, warnings_only: bool = False) -> None:
    for row in report['expiring_rules']:
        if warnings_only and not row['needs_review']:
            continue
        review = ' needs_review' if row['needs_review'] else ''
        print(f"{row['rule_id']} {row['status']} {row['expires']} ({row['days_remaining']} days){review}")


def _lifecycle(root: Path, args) -> None:
    rules = load_route_rules()
    if (args.record_approval is None) != (args.outcome is None):
        raise RouteRulesError('invalid_arguments')
    if args.record_approval is not None:
        rule = rules.metadata.get(args.record_approval)
        if rule is None:
            raise RouteRulesError('approval_rule_id')
        outcome = 'approved_as_proposed' if args.outcome == 'approved' else 'overridden'
        record_approval_event(root, rule_id=args.record_approval, outcome=outcome, stage=rule.autonomy_stage)
    report = rule_lifecycle(rules, root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
        return
    _print_expiry(report)
    for rule_id, row in report['streaks'].items():
        eligible = ' · eligible for Stage B' if row['eligible_for_stage_b'] else ''
        print(f"{rule_id} Stage {row['stage']} · {row['streak']} consecutive unmodified approvals{eligible}")


def _print_diff(result: dict) -> None:
    print(f"{result['from']} → {result['to']}")
    print(f"Baseline {result['baseline']}")
    for row in result['comparisons']:
        diff_tag = f" ({row['difficulty']})" if row.get('difficulty') and row['difficulty'] != 'standard' else ''
        domain = row.get('domain') if row.get('domain') is not None else row.get('specialty')
        domain_tag = f" --domain {domain}" if domain else ''
        print(f"{row['role']} / {row['task_kind']}{diff_tag}{domain_tag} [{row['status']}]")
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
    if context := result.get('quota_context', {}).get('after'):
        _print_quota_context(context)


def _print_quota_context(context: dict) -> None:
    forecasts = context['forecasts']
    if forecasts:
        print(f'Quota forecasts ({len(forecasts)} windows)')
    for row in forecasts[:5]:
        details = [f"{row['used_percent']:.1f}% used", row['forecast_status']]
        if row['rate_per_hour'] is not None:
            details.append(f"{row['rate_per_hour']:.1f} pts/hour")
        if row['forecast_status'] == 'exhausts_before_reset':
            details.append(f"exhausts {row['exhausts_at']}")
        if row['unused_at_reset'] is not None:
            details.append(f"{row['unused_at_reset']:.1f}% unused at reset")
        print(f"  {row['account']} {row['pool']}/{row['period']}  " + ', '.join(details))
    capacity = context['monthly_capacity']
    if capacity:
        print(f'Monthly pool capacity ({len(capacity)} rows)')
    for row in capacity[:5]:
        scope = f"{row['month']} {row['account']} {row['pool']}/{row['period']}"
        if row['estimated_tasks_per_window'] is None:
            print(f"  {scope}  insufficient task samples, {row['max_used_percent']:.1f}% max used")
            continue
        effort = f"/{row['effort']}" if row['effort'] else ''
        change = (f" ({row['capacity_change_percent']:+.1f}%, {row['drift']})"
                  if row['capacity_change_percent'] is not None else '')
        print(f"  {scope} {row['model']}{effort} "
              f"{row['estimated_tasks_per_window']:.1f} tasks/window, {row['sample_count']} samples{change}")


def _review(root: Path, args) -> int:
    from .strategy_config import load_settings
    from .strategy_review import DshStrategyReviewer, ReviewError, cached_review, run_review
    from .strategy_review_diff import build_diff

    if (args.ignore_limit and not args.refresh) or (args.probe and (args.before or args.after)):
        raise RouteRulesError('invalid_arguments')
    if args.mark_reviewed:
        if args.before is None or args.after is None:
            raise RouteRulesError('invalid_arguments')
        start, end, _ = select_snapshots(root, args.before, args.after)
        receipt = mark_reviewed(root, start, end)
        print(json.dumps(receipt) if args.json else receipt['status'])
        return 0
    settings = load_settings().llm_review
    if args.probe:
        try:
            message = DshStrategyReviewer(root.parent, settings.model).probe()
        except ReviewError as error:
            print(error.code, file=sys.stderr)
            return 2
        print(json.dumps({'status': message}) if args.json else message)
        return 0
    start, end, source = select_snapshots(root, args.before, args.after, allow_first=True)
    new = read_snapshot(end)
    old = None if start is None else new if start.resolve() == end.resolve() else read_snapshot(start)
    diff = build_diff(old, new, source, max_input_chars=settings.max_input_chars)
    if args.dry_run or args.cached:
        cached = cached_review(root, diff, settings) if diff.has_substantive_changes else None
        if args.dry_run:
            ascii_chars = sum(char.isascii() for char in diff.text)
            report = {
                'payload': diff.payload, 'input_chars': len(diff.text), 'input_bytes': len(diff.text.encode()),
                'estimated_input_tokens': ceil(ascii_chars / 3.75 + (len(diff.text) - ascii_chars) * 0.75),
                'cache_hit': cached is not None, 'has_substantive_changes': diff.has_substantive_changes,
            }
            if args.json:
                print(json.dumps(report, ensure_ascii=False))
            else:
                print(diff.text)
                print(f"{report['input_chars']} characters, {report['input_bytes']} bytes, "
                      f"~{report['estimated_input_tokens']} input tokens, "
                      f"cache {'hit' if report['cache_hit'] else 'miss'}")
            return 0
        if cached is None:
            print('review_not_found', file=sys.stderr)
            return 1
        record = {**cached, 'status': 'cached'}
    else:
        record = run_review(root, diff, settings, DshStrategyReviewer(root.parent, settings.model),
                            from_snapshot=start.name if start else None, to_snapshot=end.name,
                            refresh=args.refresh, ignore_limit=args.ignore_limit)

    code = record['error_code']
    if args.json:
        print(json.dumps(record, ensure_ascii=False))
    if code and code != 'review_no_changes':
        print(code, file=sys.stderr)
        return 2
    result = record['result']
    if not args.json and code:
        print(code)
    elif not args.json:
        print(f"{result['verdict']} · {result['summary']}")
        for finding in result['findings']:
            print(' '.join(filter(None, (finding['severity'], finding['scope'], finding['rule_id'], finding['message']))))
    return int(result is not None and result['verdict'] != 'ok')


def main(argv: list[str] | None = None) -> int:
    parser = FixedErrorParser(prog='opena2a strategy', description='Preview routing using cached local facts.')
    commands = parser.add_subparsers(dest='command', required=True)
    capture = commands.add_parser('snapshot', help='Evaluate every role and task kind against cached facts.')
    capture.add_argument('--label', default='strategy', help='Assign a short name to the snapshot.')
    check = commands.add_parser('check', help='Check private expectations and flag rule expirations.')
    check.add_argument('--json', action='store_true')
    check.add_argument('--run', help='Reconcile this Orca Run before checking dispatch records.')
    lifecycle = commands.add_parser('lifecycle', help='Inspect rule expiry and Human approval streaks.')
    lifecycle.add_argument('--json', action='store_true')
    lifecycle.add_argument('--record-approval', metavar='RULE_ID', help='Record one explicit Human decision.')
    lifecycle.add_argument('--outcome', choices=('approved', 'overridden'),
                           help='Use approved when Human approved the proposal unchanged.')
    commands.add_parser('version', help='Print the effective strategy version.')
    profiles_cmd = commands.add_parser('profiles', help='List saved local strategy profiles and the active selection.')
    profiles_cmd.add_argument('--json', action='store_true')
    use_cmd = commands.add_parser('use', help='Switch the active local strategy profile.')
    use_target = use_cmd.add_mutually_exclusive_group(required=True)
    use_target.add_argument('name', nargs='?', help='Profile name under ~/.config/opena2a/strategies/<name>.toml.')
    use_target.add_argument('--default', action='store_true', help='Clear the active profile and fall back to recommend.toml/default.')
    use_cmd.add_argument('--json', action='store_true')
    for command in (capture, check):
        rules_group = command.add_mutually_exclusive_group()
        rules_group.add_argument('--rules', type=Path, help='Preview an alternate routing rules TOML file.')
        rules_group.add_argument('--strategy', help='Preview a saved local strategy profile by name.')
        command.add_argument('--expectations', type=Path, help='Preview an alternate private expectations file.')
    approval = commands.add_parser('confirm', help='Record a checked snapshot after Human confirmation.')
    approval.add_argument('--snapshot', required=True, help='Filename of a private strategy snapshot.')
    diff = commands.add_parser('diff', help='Compare routing snapshots (defaults to the last confirmed baseline).')
    review = commands.add_parser('review', help='Request or read an advisory review of a saved strategy diff.')
    for comparison in (diff, review):
        comparison.add_argument('--from', dest='before', type=Path, help='Old snapshot filename or path.')
        comparison.add_argument('--to', dest='after', type=Path, help='New snapshot filename or path.')
        comparison.add_argument('--json', action='store_true')
    modes = review.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true', help='Show the redacted input and estimated input tokens.')
    modes.add_argument('--cached', action='store_true', help='Read only a matching local review.')
    modes.add_argument('--refresh', action='store_true', help='Request a fresh review, bypassing cache and cooldown.')
    modes.add_argument('--probe', action='store_true', help='Verify the DSH sandbox offline.')
    modes.add_argument('--mark-reviewed', action='store_true',
                       help='Record a manual review for the local snapshots named by --from and --to.')
    review.add_argument('--ignore-limit', action='store_true', help='Allow --refresh to exceed the daily call limit.')
    try:
        args = parser.parse_args(argv)
        root = data_dir() / 'strategy'
        if args.command == 'snapshot':
            rules_path = effective_rules_path(args.strategy) if args.strategy else args.rules
            print(snapshot(root, args.label, rules_path=rules_path, expectations_path=args.expectations))
        elif args.command == 'check':
            dispatch = None
            if args.run:
                from .router.dispatch_audit import audit_run
                from .timeutil import format_utc

                with closing(open_db()) as conn:
                    dispatch = audit_run(conn, args.run, None, format_utc())
            rules_path = effective_rules_path(args.strategy) if args.strategy else args.rules
            data = audit(rules_path=rules_path, expectations_path=args.expectations, dispatch=dispatch)
            report = data['expectations']
            if args.json:
                print(json.dumps({**report, 'rule_lifecycle': data['rule_lifecycle']}, ensure_ascii=False))
            else:
                for row in report['results']:
                    if row.get('kind') == 'dispatch_recorded' and row['status'] in ('fail', 'warn'):
                        print(f"{row['id']} {row['unrecorded']} unrecorded (advisory)")
                    for route in row['routes']:
                        domain = route.get('domain') if route.get('domain') is not None else route.get('specialty')
                        diff_part = route.get('difficulty') if route.get('difficulty') and route['difficulty'] != 'standard' else None
                        scope = '/'.join(filter(None, (route['role'], route['task_kind'], diff_part, domain)))
                        print(f"{row['id']} {scope}")
                _print_expiry(data['rule_lifecycle'], warnings_only=True)
            return int(bool(report['violations']))
        elif args.command == 'lifecycle':
            _lifecycle(root, args)
        elif args.command == 'version':
            from .cli_recommend import _clock
            from .strategy_version import refresh_version

            now, today = _clock()
            with closing(open_db()) as conn:
                version = refresh_version(conn, now, today)
            print(version)
        elif args.command == 'profiles':
            active = active_strategy_profile()
            profiles = list(list_strategy_profiles())
            resolved = effective_rules_path()
            payload = {'active': active, 'profiles': profiles, 'effective_file': resolved.name}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                if not profiles:
                    print(f'No saved strategy profiles (active: {active or "default"})')
                for name in profiles:
                    marker = '* ' if name == active else '  '
                    print(f'{marker}{name}')
        elif args.command == 'use':
            selected = None if args.default else args.name
            resolved = set_active_strategy_profile(selected)
            payload = {'active': selected, 'effective_file': resolved.name}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(selected or 'default')
        elif args.command == 'confirm':
            receipt = confirm(root, args.snapshot)
            print(receipt['snapshot'])
        elif args.command == 'review':
            return _review(root, args)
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
