"""Capture and compare cached routing strategies without recording dispatches."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from .cli_recommend import FixedErrorParser, _clock, build_routing_catalog, print_route_error
from .daemon.delivery import atomic_private_text
from .paths import data_dir
from .quota.accounts import AccountError, load_accounts
from .quota.forecast import load_quota_rules
from .router.recommend import Candidate, RouteRequest, recommend
from .router.rules import ROLES, RouteRulesError, load_route_rules
from .store import StoreError, open_db
from .timeutil import utc_now

_LABEL = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}')
_CHOICE_FIELDS = ('agent', 'account', 'model', 'effort')
_SNAPSHOT_VERSION = 1


def _choice(candidate: Candidate | None) -> dict | None:
    if candidate is None:
        return None
    result = {field: getattr(candidate, field) for field in _CHOICE_FIELDS}
    if candidate.worker:
        result['worker'] = _choice(candidate.worker)
    return result


def _snapshot(root: Path, rules_path: Path | None, label: str) -> str:
    if not _LABEL.fullmatch(label):
        raise RouteRulesError('strategy_label')
    rules = load_route_rules(rules_path)
    accounts, quota_rules = load_accounts(), load_quota_rules()
    now, today = _clock()
    requests = [RouteRequest(role, task) for role in ROLES for task in sorted(rules.task_kinds)]
    requests.extend(RouteRequest('suborc', task, 'security') for task in sorted(rules.super_tasks))
    routes = []
    with closing(open_db()) as conn, conn:
        conn.execute('BEGIN')
        catalog = build_routing_catalog(conn, today)
        for request in requests:
            choice = recommend(
                conn, request, accounts=accounts, rules=rules, quota_rules=quota_rules,
                catalog=catalog, now=now, today=today,
            )
            routes.append({
                'role': request.role, 'task_kind': request.task_kind, 'specialty': request.specialty,
                'primary': _choice(choice.primary),
                'fallbacks': [_choice(candidate) for candidate in choice.fallbacks],
                'primary_reasons': [reason.to_payload() for reason in choice.primary.reasons] if choice.primary else [],
                'excluded': [exclusion.to_payload() for exclusion in choice.excluded],
            })

    stamp = utc_now().strftime('%Y%m%dT%H%M%S.%fZ')
    destination = root / f'{stamp}-{label}.json'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    data = {'version': _SNAPSHOT_VERSION, 'captured_at': now, 'rules_version': rules.version, 'routes': routes}
    atomic_private_text(destination, json.dumps(data, allow_nan=False, indent=2) + '\n')
    return destination.name


def _select_snapshots(root: Path, before: Path | None, after: Path | None) -> tuple[Path, Path]:
    def resolve(path: Path) -> Path:
        return path if path.is_file() else root / path

    recent = sorted((path for path in root.glob('*.json') if path.is_file()), reverse=True)
    end = resolve(after) if after is not None else next(iter(recent), None)
    if before is not None:
        start = resolve(before)
    else:
        start = next((path for path in recent if end is not None and path.name < end.name), None)
    if start is None or end is None or not start.is_file() or not end.is_file():
        raise RouteRulesError('strategy_snapshots_missing')
    return start, end


def _read_snapshot(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if data['version'] != _SNAPSHOT_VERSION:
            raise ValueError
        rows = data['routes']
        by_request = {(row['role'], row['task_kind'], row['specialty'] or ''): row for row in rows}
        if len(rows) != len(by_request):
            raise ValueError
        return by_request
    except (KeyError, TypeError, ValueError):
        raise RouteRulesError('strategy_snapshot_invalid') from None


def _shortlist(route: dict | None) -> dict | None:
    if route is None:
        return None
    return {'primary': route['primary'], 'fallbacks': route['fallbacks'][:3]}


def _delta(before: dict, after: dict, key: str) -> dict:
    old, new = before.get(key, []), after.get(key, [])
    return {'added': [item for item in new if item not in old], 'removed': [item for item in old if item not in new]}


def _diff(before: Path, after: Path) -> dict:
    old, new = _read_snapshot(before), _read_snapshot(after)
    summary = dict.fromkeys(('added', 'removed', 'changed', 'unchanged'), 0)
    comparisons = []
    for role, task, specialty in sorted(old.keys() | new.keys()):
        key = (role, task, specialty)
        left, right = old.get(key), new.get(key)
        old_choices, new_choices = _shortlist(left), _shortlist(right)
        reasons = _delta(left or {}, right or {}, 'primary_reasons')
        exclusions = _delta(left or {}, right or {}, 'excluded')
        if left is None:
            status = 'added'
        elif right is None:
            status = 'removed'
        elif old_choices != new_choices or any(reasons.values()) or any(exclusions.values()):
            status = 'changed'
        else:
            status = 'unchanged'
        summary[status] += 1
        comparisons.append({
            'role': role, 'task_kind': task, 'specialty': specialty or None, 'status': status,
            'before': old_choices, 'after': new_choices, 'primary_reasons': reasons, 'exclusions': exclusions,
        })
    total = len(comparisons)
    return {
        'from': before.name, 'to': after.name, 'comparisons': comparisons,
        'summary': {'total': total, 'changed_combinations': total - summary['unchanged'], **summary},
    }


def _choice_text(choice: dict | None) -> str:
    if choice is None:
        return '—'
    effort = f"/{choice['effort']}" if choice['effort'] else ''
    worker = f" (worker {_choice_text(choice['worker'])})" if choice.get('worker') else ''
    return f"{choice['agent']}/{choice['model']}{effort} {choice['account']}{worker}"


def _print_diff(result: dict) -> None:
    print(f"{result['from']} → {result['to']}")
    for row in result['comparisons']:
        specialty = f" --specialty {row['specialty']}" if row['specialty'] else ''
        print(f"{row['role']} / {row['task_kind']}{specialty} [{row['status']}]")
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
                    details = [item[field] for field in _CHOICE_FIELDS if item.get(field)]
                    if item.get('paused_until'):
                        details.extend(('until', item['paused_until']))
                    details.extend(item.get('advice_ids', []))
                    print(' '.join([f'  {marker} {heading}', item['rule'], item['fact'], *details]))
    summary = result['summary']
    print(f"{summary['changed_combinations']}/{summary['total']} combinations changed "
          f"({summary['added']} added, {summary['removed']} removed, {summary['changed']} modified)")


def main(argv: list[str] | None = None) -> int:
    parser = FixedErrorParser(prog='opena2a strategy', description='Preview routing using cached local facts.')
    commands = parser.add_subparsers(dest='command', required=True)
    snapshot = commands.add_parser('snapshot', help='Evaluate every role and task kind against cached facts.')
    snapshot.add_argument('--rules', type=Path, help='Preview an alternate routing rules TOML file.')
    snapshot.add_argument('--label', default='strategy', help='Assign a short name to the snapshot.')
    diff = commands.add_parser('diff', help='Compare routing snapshots (default: the latest two).')
    diff.add_argument('--from', dest='before', type=Path, help='Old snapshot filename or path.')
    diff.add_argument('--to', dest='after', type=Path, help='New snapshot filename or path.')
    diff.add_argument('--json', action='store_true')
    try:
        args = parser.parse_args(argv)
        root = data_dir() / 'strategy'
        if args.command == 'snapshot':
            print(_snapshot(root, args.rules, args.label))
        else:
            result = _diff(*_select_snapshots(root, args.before, args.after))
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                _print_diff(result)
        return 0
    except (AccountError, StoreError, sqlite3.Error, OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        return print_route_error(error)
