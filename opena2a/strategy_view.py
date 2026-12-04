"""Project saved strategies onto a read-only dashboard."""

from pathlib import Path
from contextlib import closing

from .catalog.inventory import AGENTS, EFFORTS
from .quota.accounts import is_account_id
from .router.dispatch_audit import latest_audit
from .router.launch import valid_model_id
from .router.rules import (
    A2AOPS_RULE, RouteRulesError, active_strategy_profile, list_strategy_profiles, load_route_rules,
)
from .store import open_db_readonly
from .strategy import (
    compare_snapshots, confirmed_snapshot, latest_snapshots, read_snapshot, route_difficulty, select_snapshots,
)
from .strategy_config import load_expectations, load_settings
from .strategy_lifecycle import refresh_rule_lifecycle
from .strategy_review import review_status
from .strategy_review_diff import build_diff


def _choice(candidate: dict | None) -> dict | None:
    if candidate is None:
        return None
    agent, model, effort, account = (candidate[key] for key in ('agent', 'model', 'effort', 'account'))
    if (agent not in AGENTS or not valid_model_id(model) or not is_account_id(account)
            or (effort is not None and effort not in EFFORTS)):
        raise RouteRulesError('strategy_snapshot_invalid')
    return {'agent': agent, 'model': model, 'effort': effort, 'account': account}


def _selector_text(selector) -> str:
    return f'{selector.agent}/{selector.model}/{selector.effort}' if selector.effort else f'{selector.agent}/{selector.model}'


def _enrich_expectations(report, rules):
    if not isinstance(report, dict):
        return report
    results = report.get('results')
    if not isinstance(results, list):
        return report
    by_id = {}
    if rules is not None:
        try:
            configured, _ = load_expectations(rules)
            by_id = {item.id: item for item in configured}
        except (RouteRulesError, OSError):
            by_id = {}
    enriched = []
    for row in results:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        spec = by_id.get(item.get('id'))
        if spec is not None:
            item.setdefault('kind', spec.kind)
            item['summary'] = spec.summary
            if spec.role is not None:
                item['role'] = spec.role
            if spec.task is not None:
                item['task'] = spec.task
            if spec.difficulty is not None:
                item['difficulty'] = spec.difficulty
            if spec.domain is not None:
                item['domain'] = spec.domain
            if spec.specialty is not None:
                item['specialty'] = spec.specialty
            if spec.plan is not None:
                item['plan'] = spec.plan
            if spec.models:
                item['models'] = [_selector_text(model) for model in spec.models]
            if spec.chain_plans is not None:
                item['chain_plans'] = [plan or '*' for plan in spec.chain_plans]
            if spec.require_default:
                item['require_default'] = True
        elif item.get('kind') == 'dispatch_recorded':
            item.setdefault('summary', '所有派活必须经过 opena2a 记录')
        enriched.append(item)
    return {**report, 'results': enriched}


def _shortlist(route: dict | None) -> dict | None:
    if route is None:
        return None
    return {'primary': _choice(route['primary']), 'fallbacks': [_choice(row) for row in route['fallbacks'][:3]]}


_ROLE_ORDER = {'rootorc': 0, 'suborc': 1, 'worker': 2}
_ACTION_ORDER = {'investigation': 0, 'design': 1, 'review': 2, 'implement': 3}
_DIFFICULTY_ORDER = {'standard': 0, 'hard': 1}
_DOMAIN_ORDER = {'security': 0, '3d': 1}


def _route_domain(route: dict) -> str | None:
    return route['domain'] if route.get('domain') is not None else route.get('specialty')


def _route_sort_key(route: dict) -> tuple:
    domain = _route_domain(route)
    difficulty = route_difficulty(route)
    task = route.get('task_kind') or ''
    return (
        _ROLE_ORDER.get(route.get('role'), 99),
        domain is not None,
        _DOMAIN_ORDER.get(domain, 99) if domain is not None else -1,
        domain or '',
        _DIFFICULTY_ORDER.get(difficulty, 99),
        _ACTION_ORDER.get(task, 99),
        task,
    )


def _key(route):
    return route['role'], route['task_kind'], route_difficulty(route), _route_domain(route)


def _llm_review(root, previous, current, source, comparison, settings):
    try:
        diff = build_diff(previous, current, source, comparison=comparison, max_input_chars=settings.max_input_chars)
    except RouteRulesError:
        return None
    record = review_status(root, diff, settings)
    if record is None:
        return None
    result = record['result'] or {}
    return {
        'status': record['status'], 'verdict': result.get('verdict'), 'summary': result.get('summary'),
        'findings': result.get('findings', []), 'provider': record['provider'], 'model': record['model'],
        'reviewed_at': record['reviewed_at'], 'error_code': record.get('error_code'),
    }


def strategy_view(root: Path) -> dict:
    view = {
        'snapshot': None, 'confirmed': None, 'captured_at': None, 'rules_version': None, 'comparison': None,
        'routes': [], 'removed_routes': [], 'rule_catalog': {}, 'expectations': None, 'backup_coverage': [],
        'quota_context': None, 'dispatch_audit': None, 'llm_review': None, 'rule_lifecycle': None,
        'gaps': [{'role': 'a2aops', 'reason': 'no_route_rule'}],
    }
    try:
        active_profile = active_strategy_profile()
    except RouteRulesError:
        active_profile = None
    profiles = list(list_strategy_profiles())
    if active_profile is not None or profiles:
        view['active_strategy'] = active_profile
        view['available_strategies'] = profiles
    database = root.parent / 'opena2a.sqlite'
    if database.is_file():
        with closing(open_db_readonly(database)) as conn:
            dispatches = latest_audit(conn)
        if dispatches is not None:
            audit_view = {key: dispatches[key] for key in ('complete', 'counts', 'captured_at', 'run', 'since')
                          if key in dispatches}
            for key in ('until', 'scope_kind', 'run_count'):
                if dispatches.get(key) is not None:
                    audit_view[key] = dispatches[key]
            view['dispatch_audit'] = audit_view
    latest = next(latest_snapshots(root, effective_only=True), None)
    if latest is None:
        return view
    current = read_snapshot(latest)
    baseline = confirmed_snapshot(root)
    metadata = current.get('rule_metadata', {})
    if current.get('a2aops_model') and A2AOPS_RULE in metadata:
        view['gaps'] = []
    settings = load_settings()
    protected = set(settings.confirm_rules)
    shipped_rules = None
    try:
        shipped_rules = load_route_rules()
        shipped_meta = shipped_rules.metadata
    except RouteRulesError:
        shipped_meta = {}
    rule_ids = sorted(set(metadata) | set(shipped_meta))
    view['rule_catalog'] = {}
    for rule_id in rule_ids:
        info = metadata.get(rule_id) if isinstance(metadata.get(rule_id), dict) else {}
        shipped = shipped_meta.get(rule_id)
        view['rule_catalog'][rule_id] = {
            'id': rule_id,
            'basis': info.get('basis') or (shipped.basis if shipped else None),
            'premise': info.get('premise') or (shipped.premise if shipped else None),
            'confirm_with_human': (
                (info['confirm_with_human'] is True if 'confirm_with_human' in info
                 else (shipped.confirm_with_human if shipped else False))
                or rule_id in protected
            ),
            'expires': info.get('expires') or (shipped.expires if shipped else None),
        }
    view.update(snapshot=latest.name, captured_at=current['captured_at'],
                rules_version=current.get('rules_version'),
                confirmed=baseline.name if baseline else None,
                expectations=_enrich_expectations(current.get('expectations'), shipped_rules),
                backup_coverage=current.get('backup_coverage', []), quota_context=current.get('quota_context'))
    if (lifecycle := current.get('rule_lifecycle')) is not None:
        view['rule_lifecycle'] = refresh_rule_lifecycle(lifecycle, root)
    changes = {}
    try:
        start, _, source = select_snapshots(root, None, latest, effective_only=True, allow_first=True)
    except RouteRulesError as error:
        if error.code != 'strategy_snapshots_missing':
            raise
    else:
        previous, comparison = None, None
        if start is not None:
            previous = current if start == latest else read_snapshot(start)
            comparison = compare_snapshots(previous, current, source)
            view['comparison'] = {'from': start.name, **{
                key: comparison[key] for key in ('baseline', 'summary', 'human_review_count')
            }}
            changes = {_key(row): row for row in comparison['comparisons']}
        view['llm_review'] = _llm_review(root, previous, current, source, comparison, settings.llm_review)

    for route in current['routes']:
        change = changes.pop(_key(route), None)
        ids = route.get('rules', sorted({reason['rule'] for reason in route['primary_reasons']}))
        domain = _route_domain(route)
        view['routes'].append({
            'role': route['role'], 'task_kind': route['task_kind'],
            'difficulty': route_difficulty(route), 'domain': domain, 'specialty': domain,
            **_shortlist(route),
            'rules': [{
                'id': rule, 'basis': metadata.get(rule, {}).get('basis'),
                'confirm_with_human': metadata.get(rule, {}).get('confirm_with_human') is True or rule in protected,
            } for rule in ids],
            'difference': _change(change),
        })
    for row in changes.values():
        domain = _route_domain(row)
        view['removed_routes'].append({
            'role': row['role'], 'task_kind': row['task_kind'],
            'difficulty': route_difficulty(row), 'domain': domain, 'specialty': domain,
            'primary': None, 'fallbacks': [], 'rules': [], 'difference': _change(row),
        })
    view['routes'].sort(key=_route_sort_key)
    view['removed_routes'].sort(key=_route_sort_key)
    return view


def _change(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {
        'status': row['status'], 'confirm_rules': row['confirm_rules'], 'before': _shortlist(row['before']),
    }
