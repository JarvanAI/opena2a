"""Read cached routing results and store private strategy snapshots."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re

from .cli_recommend import _clock, build_routing_catalog
from .daemon.delivery import atomic_private_text
from .quota.accounts import load_accounts
from .quota.forecast import load_quota_rules
from .router.recommend import Candidate, RouteRequest, recommend
from .router.rules import ROLES, RULES_PATH, RouteRulesError, load_route_rules
from .store import open_db, open_db_readonly
from .strategy_config import load_expectations
from .timeutil import utc_now

_LABEL = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}')
CHOICE_FIELDS = ('agent', 'account', 'model', 'effort')
_SNAPSHOT_VERSION = 2


def _choice(candidate: Candidate | None) -> dict | None:
    if candidate is None:
        return None
    result = {field: getattr(candidate, field) for field in CHOICE_FIELDS}
    if candidate.worker:
        result['worker'] = _choice(candidate.worker)
    return result


def _combo(candidate: Candidate) -> tuple:
    return candidate.agent, candidate.model, candidate.effort


def _expectation_report(expectations, ranked_routes, rules, accounts) -> dict:
    results = []
    plans = {account.id: (account.plan or '').lower() for account in accounts}
    for entry in expectations:
        failed = []
        applicable = False
        for request, ranked in ranked_routes:
            if (request.role != entry.role or request.specialty != entry.specialty
                    or entry.task is not None and request.task_kind != entry.task):
                continue
            matching = [
                candidate for candidate in ranked
                if (entry.plan is None or plans[candidate.account] == entry.plan)
                and any(model.matches(_combo(candidate)) for model in entry.models)
            ]
            if entry.kind == 'prefer_when_present':
                # Quota-limited alternatives can remain in the shortlist in save posture.
                if not any(candidate.posture != 'save' for candidate in matching):
                    continue
                ok = ranked[0] in matching
            elif entry.kind == 'exclude':
                ok = not matching
            elif entry.kind == 'allow_only':
                ok = len(matching) == len(ranked)
            else:
                chain = [item.selector for item in rules.rootorc_chain]
                order = [next((index for index, model in enumerate(entry.models)
                               if model.matches(_combo(candidate))), -1) for candidate in ranked]
                ok = (len(chain) == len(entry.models)
                      and all(expected.matches(actual) for expected, actual in zip(entry.models, chain))
                      and -1 not in order and order == sorted(order))
            applicable = True
            if not ok:
                failed.append({'role': request.role, 'task_kind': request.task_kind, 'specialty': request.specialty})
        results.append({
            'id': entry.id, 'origin': entry.origin,
            'status': 'fail' if failed else 'pass' if applicable else 'not_applicable',
            'routes': failed,
        })
    return {'configured': bool(expectations), 'violations': sum(row['status'] == 'fail' for row in results),
            'results': results}


def audit(*, rules_path: Path | None = None, expectations_path: Path | None = None,
          database: Path | None = None, initialize: bool = False, at: str | None = None) -> dict:
    """Evaluate strategies from one SQLite read transaction without recording decisions."""
    path = RULES_PATH if rules_path is None else rules_path
    rules = load_route_rules(path)
    rules_digest = sha256(path.read_bytes()).hexdigest()
    expectations, expectations_digest = load_expectations(rules, expectations_path)
    accounts, quota_rules = load_accounts(), load_quota_rules()
    now, today = _clock() if at is None else (at, utc_now(at).astimezone().date())
    requests = [RouteRequest(role, task) for role in ROLES for task in sorted(rules.task_kinds)]
    requests.extend(RouteRequest('suborc', task, 'security') for task in sorted(rules.super_tasks))
    routes, ranked_routes = [], []
    connect = open_db if initialize else open_db_readonly
    with closing(connect(database)) as conn, conn:
        conn.execute('BEGIN')
        catalog = build_routing_catalog(conn, today)
        for request in requests:
            choice = recommend(
                conn, request, accounts=accounts, rules=rules, quota_rules=quota_rules,
                catalog=catalog, now=now, today=today,
            )
            ranked_routes.append((request, [item for item in (choice.primary, *choice.fallbacks) if item is not None]))
            routes.append({
                'role': request.role, 'task_kind': request.task_kind, 'specialty': request.specialty,
                'primary': _choice(choice.primary),
                'fallbacks': [_choice(candidate) for candidate in choice.fallbacks],
                'primary_reasons': [reason.to_payload() for reason in choice.primary.reasons] if choice.primary else [],
                'excluded': [exclusion.to_payload() for exclusion in choice.excluded],
            })

    return {
        'version': _SNAPSHOT_VERSION, 'captured_at': now, 'rules_version': rules.version, 'routes': routes,
        'rules_digest': rules_digest, 'expectations_digest': expectations_digest,
        'preview': (rules_path is not None and path.resolve() != RULES_PATH.resolve()) or expectations_path is not None,
        'expectations': _expectation_report(expectations, ranked_routes, rules, accounts),
    }


def save_snapshot(root: Path, label: str, data: dict) -> str:
    if not _LABEL.fullmatch(label):
        raise RouteRulesError('strategy_label')
    stamp = utc_now().strftime('%Y%m%dT%H%M%S.%fZ')
    destination = root / f'{stamp}-{label}.json'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    atomic_private_text(destination, json.dumps(data, allow_nan=False, indent=2) + '\n')
    return destination.name


def snapshot(root: Path, label: str, *, rules_path: Path | None = None,
             expectations_path: Path | None = None) -> str:
    if not _LABEL.fullmatch(label):
        raise RouteRulesError('strategy_label')
    data = audit(rules_path=rules_path, expectations_path=expectations_path, initialize=True)
    return save_snapshot(root, label, data)


def select_snapshots(root: Path, before: Path | None, after: Path | None) -> tuple[Path, Path]:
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
        if data['version'] not in (1, _SNAPSHOT_VERSION):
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


def compare(before: Path, after: Path) -> dict:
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
