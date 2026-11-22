"""Project saved strategies onto a read-only dashboard."""

from pathlib import Path
from contextlib import closing

from .catalog.inventory import AGENTS, EFFORTS
from .quota.accounts import is_account_id
from .router.dispatch_audit import latest_audit
from .router.launch import valid_model_id
from .router.rules import RouteRulesError
from .store import open_db_readonly
from .strategy import compare, confirmed_snapshot, latest_snapshots, read_snapshot, select_snapshots
from .strategy_config import load_settings


def _choice(candidate: dict | None) -> dict | None:
    if candidate is None:
        return None
    agent, model, effort, account = (candidate[key] for key in ('agent', 'model', 'effort', 'account'))
    if (agent not in AGENTS or not valid_model_id(model) or not is_account_id(account)
            or (effort is not None and effort not in EFFORTS)):
        raise RouteRulesError('strategy_snapshot_invalid')
    return {'agent': agent, 'model': model, 'effort': effort, 'account': account}


def _shortlist(route: dict | None) -> dict | None:
    if route is None:
        return None
    return {'primary': _choice(route['primary']), 'fallbacks': [_choice(row) for row in route['fallbacks'][:3]]}


def _key(route):
    return route['role'], route['task_kind'], route['specialty']


def strategy_view(root: Path) -> dict:
    view = {
        'snapshot': None, 'confirmed': None, 'captured_at': None, 'comparison': None,
        'routes': [], 'expectations': None, 'backup_coverage': [],
        'dispatch_audit': None,
        'gaps': [{'role': 'a2aops', 'reason': 'no_route_rule'}],
    }
    database = root.parent / 'opena2a.sqlite'
    if database.is_file():
        with closing(open_db_readonly(database)) as conn:
            dispatches = latest_audit(conn)
        if dispatches is not None:
            view['dispatch_audit'] = {key: dispatches[key] for key in ('complete', 'counts', 'captured_at')}
    latest = next(latest_snapshots(root, effective_only=True), None)
    if latest is None:
        return view
    current = read_snapshot(latest)
    baseline = confirmed_snapshot(root)
    metadata = current.get('rule_metadata', {})
    protected = set(load_settings().confirm_rules)
    view.update(snapshot=latest.name, captured_at=current['captured_at'],
                confirmed=baseline.name if baseline else None, expectations=current.get('expectations'),
                backup_coverage=current.get('backup_coverage', []))
    changes = {}
    try:
        paths = select_snapshots(root, None, latest, effective_only=True)
    except RouteRulesError as error:
        if error.code != 'strategy_snapshots_missing':
            raise
    else:
        diff = compare(*paths)
        view['comparison'] = {key: diff[key] for key in ('from', 'baseline', 'summary', 'human_review_count')}
        changes = {_key(row): row for row in diff['comparisons']}

    for route in current['routes']:
        change = changes.pop(_key(route), None)
        ids = route.get('rules', sorted({reason['rule'] for reason in route['primary_reasons']}))
        view['routes'].append({
            'role': route['role'], 'task_kind': route['task_kind'], 'specialty': route['specialty'],
            **_shortlist(route),
            'rules': [{
                'id': rule, 'basis': metadata.get(rule, {}).get('basis'),
                'confirm_with_human': metadata.get(rule, {}).get('confirm_with_human') is True or rule in protected,
            } for rule in ids],
            'difference': _change(change),
        })
    for row in changes.values():
        view['routes'].append({
            'role': row['role'], 'task_kind': row['task_kind'], 'specialty': row['specialty'],
            'primary': None, 'fallbacks': [], 'rules': [], 'difference': _change(row),
        })
    return view


def _change(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {
        'status': row['status'], 'confirm_rules': row['confirm_rules'], 'before': _shortlist(row['before']),
    }
