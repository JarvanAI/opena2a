"""Read cached routing results and store private strategy snapshots."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re

from .cli_recommend import _clock, build_routing_catalog
from .daemon.delivery import atomic_private_text
from .paths import data_dir
from .platform_compat import chmod_private
from .quota.accounts import load_accounts
from .quota.forecast import load_quota_rules, valid_reset_credits
from .quota.model import PERIODS, POOLS, ResetCredits
from .quota.monthly_capacity import monthly_pool_capacity
from .quota.snapshot import read_snapshot as read_quota_snapshot
from .router.capacity import UNCERTAIN_FLAGS
from .router.dispatch_audit import latest_audit
from .router.recommend import Candidate, RouteRequest, recommend
from .router.rules import (
    DIFFICULTIES, LEGACY_TASK_ALIASES, ROLES, RULES_PATH, RouteRulesError, effective_rules_path, load_route_rules,
)
from .store import open_db, open_db_readonly
from .strategy_config import load_expectations, load_settings
from .strategy_lifecycle import rule_lifecycle
from .timeutil import format_utc, utc_now

_LABEL = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}')
_SNAPSHOT_ID = re.compile(r'[0-9]{8}T[0-9]{6}\.[0-9]{6}Z-[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\.json')
_CONFIRMED = 'confirmed.json'
_DIGEST = re.compile(r'[0-9a-f]{64}')
CHOICE_FIELDS = ('agent', 'account', 'model', 'effort')
_SNAPSHOT_VERSION = 2
_QUOTA_ROW_LIMIT = 30
_SHIPPED_RULES_PATH = RULES_PATH


def _default_rules_path() -> Path:
    return RULES_PATH if RULES_PATH != _SHIPPED_RULES_PATH else effective_rules_path()


def _choice(candidate: Candidate | None) -> dict | None:
    if candidate is None:
        return None
    result = {field: getattr(candidate, field) for field in CHOICE_FIELDS}
    if candidate.worker:
        result['worker'] = _choice(candidate.worker)
    return result


def _combo(candidate: Candidate) -> tuple:
    return candidate.agent, candidate.model, candidate.effort


def _public_basis(basis: str) -> str | None:
    if (basis in ('Explicit account configuration', 'Reference policy')
            or re.fullmatch(r'Human [0-9]{4}-[0-9]{2}-[0-9]{2}', basis)):
        return basis
    terms = {'Decision', 'Decisions', 'decision', 'section', 'sections', 'tasks', 'task', 'and'}
    parts = basis.replace(',', '').split()
    if len(basis) <= 120 and basis.isprintable() and parts and all(
        term in terms or re.fullmatch(r'D?[0-9]+(?:\.[0-9]+)?', term) for term in parts
    ):
        return basis
    return None


def _route_rules(request, rules, reasons, exclusions) -> list[str]:
    difficulty = request.difficulty or 'standard'
    governing = (
        rules.rootorc_rule if request.role == 'rootorc' else
        'R-worker-order' if request.role == 'worker' else
        'R-super-pool' if rules.is_hard(request.task_kind, difficulty) else 'R-daily-medium'
    )
    ids = {governing, *(item.rule for item in reasons),
           *(item.rule for item in exclusions if item.rule == 'R-plan-exclusions')}
    if request.domain or (request.role == 'suborc' and request.specialty):
        ids.add('R-specialty')
    return sorted(ids)


def _backup_coverage(rules, catalog, accounts, today, ranked_routes) -> list[dict]:
    from .ops.rootorc_handoff import backup_routes

    configured = backup_routes(catalog.rows, accounts, today, rules=rules)
    rootorc = next((ranked for request, ranked in ranked_routes if request.role == 'rootorc'), [])
    rows = []
    for choice in rules.rootorc_chain:
        selector = choice.selector
        primary = selector.agent == 'claude'
        matches = [item for item in rootorc if choice.matches(_combo(item), item.quota.pool)]
        backups = [item for item in configured if choice.matches(
            (item['agent'], item['model'], item['effort']), item['pool'],
        )]
        actual_effort = next((item.effort for item in matches), None)
        if actual_effort is None and backups:
            actual_effort = backups[0]['effort']
        rows.append({
            'agent': selector.agent, 'model': selector.model, 'effort': selector.effort or actual_effort,
            'pool': choice.pool, 'plan': choice.plan, 'primary': primary, 'available': bool(matches),
            'backup_configured': bool(backups),
        })
    return rows


def _dispatch_expectation(identifier, origin, dispatch):
    missing = dispatch['counts']['unrecorded'] if dispatch and dispatch['complete'] else None
    return {'id': identifier, 'kind': 'dispatch_recorded', 'origin': origin, 'routes': [], 'advisory': True,
            'status': 'not_applicable' if missing is None else 'warn' if missing else 'pass', 'unrecorded': missing}


def _expectation_report(expectations, ranked_routes, rules, accounts, dispatch, *, effective) -> dict:
    results = []
    plans = {account.id: (account.plan or '').lower() for account in accounts}
    for entry in expectations:
        if entry.kind == 'dispatch_recorded':
            results.append(_dispatch_expectation(entry.id, entry.origin, dispatch))
            continue
        failed = []
        applicable = False
        for request, ranked in ranked_routes:
            req_difficulty = request.difficulty or 'standard'
            req_domain = request.domain
            req_spec = request.specialty if request.specialty is not None else request.domain
            entry_domain = entry.domain
            entry_spec = entry.specialty if entry.specialty is not None else entry.domain
            if (request.role != entry.role or req_domain != entry_domain or req_spec != entry_spec
                    or (entry.task is not None and request.task_kind != entry.task)
                    or (entry.difficulty is not None and req_difficulty != entry.difficulty)):
                continue
            matching = [
                candidate for candidate in ranked
                if (entry.plan is None or plans[candidate.account] == entry.plan)
                and any(model.matches(_combo(candidate)) for model in entry.models)
            ]
            if entry.kind == 'prefer_when_present':
                # Quota-limited alternatives can remain in the shortlist in save posture.
                defaults = rules.preferred_combos(
                    request.role, request.task_kind, difficulty=req_difficulty, domain=req_domain,
                )
                if entry.require_default and (not defaults or not entry.models[0].matches(defaults[0])):
                    ok = False
                elif not any(candidate.posture != 'save' and not any(
                    reason.fact == 'human_reserved_pool' for reason in candidate.reasons
                ) for candidate in matching):
                    continue
                else:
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
                if ok and entry.chain_plans is not None:
                    ok = (entry.chain_plans == tuple(item.plan for item in rules.rootorc_chain)
                          and all(entry.chain_plans[index] in (None, plans[candidate.account])
                                  for index, candidate in zip(order, ranked)))
            applicable = True
            if not ok:
                failed_route = {'role': request.role, 'task_kind': request.task_kind, 'specialty': req_spec}
                if req_difficulty != 'standard':
                    failed_route['difficulty'] = req_difficulty
                if req_domain is not None:
                    failed_route['domain'] = req_domain
                failed.append(failed_route)
        results.append({
            'id': entry.id, 'origin': entry.origin,
            'status': 'fail' if failed else 'pass' if applicable else 'not_applicable',
            'routes': failed,
        })
    if effective and dispatch is not None and not any(entry.kind == 'dispatch_recorded' for entry in expectations):
        results.append(_dispatch_expectation('dispatch-recorded', 'Reference policy', dispatch))
    return {'configured': bool(results), 'violations': sum(row['status'] == 'fail' for row in results),
            'results': results}


def _ordered_subset(preferred: tuple[str, ...], items) -> list[str]:
    item_set = set(items)
    ordered = [item for item in preferred if item in item_set]
    ordered.extend(sorted(item_set - set(ordered)))
    return ordered


def _request_key(request: RouteRequest) -> tuple[str, str, str, str, str]:
    domain = request.domain or ''
    spec = (request.specialty if request.specialty is not None else request.domain) or ''
    return request.role, request.task_kind, request.difficulty or 'standard', domain, spec


def _expectation_requests(expectations, rules, seen_keys: set[tuple[str, str, str, str, str]]) -> list[tuple[RouteRequest, RouteRequest]]:
    """Return (call_request, normalized_request) pairs for routable scopes outside the compact matrix."""
    extra = []
    seen = set(seen_keys)
    for entry in expectations:
        if entry.kind == 'dispatch_recorded' or entry.role is None:
            continue
        domain = entry.domain
        specialty = entry.specialty if entry.specialty is not None else entry.domain
        if entry.role == 'suborc':
            difficulties = (
                (entry.difficulty,) if entry.difficulty is not None
                else (('standard', 'hard') if rules.orthogonal_routing else ('standard',))
            )
            for difficulty in difficulties:
                if entry.task is not None:
                    tasks = (entry.task,)
                elif rules.orthogonal_routing:
                    tasks = sorted(rules.super_tasks if difficulty == 'hard' else rules.daily_tasks)
                else:
                    tasks = sorted(rules.super_tasks if specialty is not None else rules.tasks_for_role('suborc'))
                for task in tasks:
                    if domain == '3d' and specialty == 'security':
                        call_task, call_domain, call_spec, call_diff = '3d', None, 'security', None
                    else:
                        call_task, call_domain, call_spec, call_diff = task, domain, specialty, difficulty
                    try:
                        role, action, norm_diff, norm_domain, norm_spec = rules.normalize_request(
                            'suborc', call_task, specialty=call_spec, difficulty=call_diff, domain=call_domain,
                        )
                    except RouteRulesError:
                        continue
                    call_req = RouteRequest('suborc', call_task, specialty=call_spec, difficulty=call_diff, domain=call_domain)
                    norm_req = RouteRequest(role, action, specialty=norm_spec, difficulty=norm_diff, domain=norm_domain)
                    key = _request_key(norm_req)
                    if key not in seen:
                        seen.add(key)
                        extra.append((call_req, norm_req))
        else:
            difficulty = entry.difficulty or 'standard'
            tasks = (entry.task,) if entry.task is not None else sorted(rules.tasks_for_role(entry.role))
            for task in tasks:
                try:
                    role, action, norm_diff, norm_domain, norm_spec = rules.normalize_request(
                        entry.role, task, specialty=specialty, difficulty=difficulty, domain=domain,
                    )
                except RouteRulesError:
                    continue
                call_req = RouteRequest(entry.role, task, specialty=specialty, difficulty=difficulty, domain=domain)
                norm_req = RouteRequest(role, action, specialty=norm_spec, difficulty=norm_diff, domain=norm_domain)
                key = _request_key(norm_req)
                if key not in seen:
                    seen.add(key)
                    extra.append((call_req, norm_req))
    return extra


def evaluate_all_routes(conn, rules, quota_rules, accounts, catalog, now, today):
    """Evaluate the complete routable combination space (used for effective strategy versioning)."""
    if not rules.orthogonal_routing:
        yield from evaluate_routes(conn, rules, quota_rules, accounts, catalog, now, today)
        return
    requests = [RouteRequest('rootorc', task, difficulty='standard') for task in sorted(rules.tasks_for_role('rootorc'))]
    for domain, overlay in sorted(rules.domains.items()):
        if overlay.exclude_vendors and 'standard' in overlay.difficulties:
            requests.extend(
                RouteRequest('rootorc', task, specialty=domain, difficulty='standard', domain=domain)
                for task in sorted(rules.tasks_for_role('rootorc'))
            )
    worker_diffs = DIFFICULTIES if rules.has_worker_difficulties else ('standard',)
    for diff in worker_diffs:
        requests.extend(RouteRequest('worker', task, difficulty=diff) for task in sorted(rules.tasks_for_role('worker')))
    for task in sorted(rules.daily_tasks):
        requests.append(RouteRequest('suborc', task, difficulty='standard'))
        for domain, overlay in sorted(rules.domains.items()):
            if 'standard' in overlay.difficulties:
                requests.append(RouteRequest('suborc', task, specialty=domain, difficulty='standard', domain=domain))
    for task in sorted(rules.super_tasks):
        requests.append(RouteRequest('suborc', task, difficulty='hard'))
        for domain, overlay in sorted(rules.domains.items()):
            if 'hard' in overlay.difficulties:
                requests.append(RouteRequest('suborc', task, specialty=domain, difficulty='hard', domain=domain))
    if '3d' in rules.domains and 'security' in rules.domains:
        try:
            rules.normalize_request('suborc', '3d', specialty='security')
        except RouteRulesError:
            pass
        else:
            requests.append(RouteRequest('suborc', '3d', specialty='security'))
    for request in requests:
        yield request, recommend(conn, request, accounts=accounts, rules=rules, quota_rules=quota_rules,
                                 catalog=catalog, now=now, today=today, include_reservations=False, include_telemetry=False)


def evaluate_routes(conn, rules, quota_rules, accounts, catalog, now, today):
    if rules.orthogonal_routing:
        root_task = 'design' if 'design' in rules.daily_tasks else min(rules.daily_tasks)
        hard_anchor = 'design' if 'design' in rules.super_tasks else min(rules.super_tasks)
        requests = [RouteRequest('rootorc', root_task, difficulty='standard')]
        worker_diffs = DIFFICULTIES if rules.has_worker_difficulties else ('standard',)
        for diff in worker_diffs:
            for task in _ordered_subset(('implement',), rules.worker_tasks or ('implement',)):
                requests.append(RouteRequest('worker', task, difficulty=diff))
        for task in _ordered_subset(('investigation', 'design', 'review'), rules.daily_tasks):
            requests.append(RouteRequest('suborc', task, difficulty='standard'))
        hard_tasks = [task for task in _ordered_subset(('design', 'review'), rules.super_tasks) if task != 'investigation']
        for task in hard_tasks:
            requests.append(RouteRequest('suborc', task, difficulty='hard'))
        for domain in _ordered_subset(('security', '3d'), rules.domains):
            overlay = rules.domains[domain]
            if overlay.exclude_vendors and 'standard' in overlay.difficulties:
                requests.append(RouteRequest('rootorc', root_task, specialty=domain, difficulty='standard', domain=domain))
            if 'hard' in overlay.difficulties:
                requests.append(RouteRequest('suborc', hard_anchor, specialty=domain, difficulty='hard', domain=domain))
            elif 'standard' in overlay.difficulties:
                requests.append(RouteRequest('suborc', root_task, specialty=domain, difficulty='standard', domain=domain))
    else:
        requests = [RouteRequest(role, task) for role in ROLES for task in sorted(rules.tasks_for_role(role))]
        requests.extend(RouteRequest('suborc', task, 'security') for task in sorted(rules.super_tasks))
    for request in requests:
        yield request, recommend(conn, request, accounts=accounts, rules=rules, quota_rules=quota_rules,
                                 catalog=catalog, now=now, today=today, include_reservations=False, include_telemetry=False)


def _quota_context(conn, accounts, rules, now):
    quota = read_quota_snapshot(conn, accounts, rules, utc_now(now))
    credits = {item['account']: valid_reset_credits(ResetCredits(**item), now, rules)
               for item in quota['reset_credits']}
    forecasts = []
    priority = {'exhausts_before_reset': 0, 'lasts_to_reset': 1, 'idle': 2, 'insufficient': 3}
    for row in quota['rows']:
        if row['pool'] not in POOLS or row['period'] not in PERIODS:
            continue
        prediction = row['forecast']
        status = prediction['status']
        exhausts_at = prediction['exhausts_at']
        if (row['observed_at'] > now or any(flag in UNCERTAIN_FLAGS for flag in row['flags'])
                or status == 'reset_passed'):
            status, exhausts_at, prediction = 'insufficient', None, {}
        elif status == 'exhausted' and row['resets_at'] is not None:
            status, exhausts_at = 'exhausts_before_reset', row['observed_at']
        forecasts.append({
            **{key: row[key] for key in ('agent', 'account', 'pool', 'period', 'used_percent', 'resets_at', 'source')},
            'forecast_status': status if status in priority else 'insufficient',
            'rate_per_hour': prediction.get('rate_per_hour'), 'exhausts_at': exhausts_at,
            'unused_at_reset': prediction.get('unused_at_reset'),
            'valid_reset_credits': credits.get(row['account'], 0),
        })
    forecasts.sort(key=lambda row: (priority[row['forecast_status']], row['agent'], row['account'],
                                    row['pool'], row['period']))
    capacity = monthly_pool_capacity(conn, months=3, now=now)
    capacity.sort(key=lambda row: (row['drift'] != 'shrunk', row['sample_count'] == 0))
    capacity = capacity[:_QUOTA_ROW_LIMIT]
    if forecasts or capacity:
        return {
            'forecasts': forecasts[:_QUOTA_ROW_LIMIT], 'monthly_capacity': capacity,
            'shrink_alerts': [row for row in capacity if row['drift'] == 'shrunk'],
        }
    return None


def audit(*, rules_path: Path | None = None, expectations_path: Path | None = None,
          database: Path | None = None, initialize: bool = False, at: str | None = None,
          dispatch=None, strategy_dir: Path | None = None) -> dict:
    """Evaluate strategies from one SQLite read transaction without recording decisions."""
    default_rules = _default_rules_path()
    path = default_rules if rules_path is None else rules_path
    try:
        rules_digest = sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        raise RouteRulesError('missing') from None
    rules = load_route_rules(path)
    if sha256(path.read_bytes()).hexdigest() != rules_digest:
        raise RouteRulesError('strategy_inputs_changed')
    expectations, expectations_digest = load_expectations(rules, expectations_path)
    accounts, quota_rules = load_accounts(), load_quota_rules()
    now, today = _clock() if at is None else (at, utc_now(at).astimezone().date())
    if strategy_dir is None:
        strategy_dir = (Path(database).parent if database is not None else data_dir()) / 'strategy'
    routes, ranked_routes = [], []
    connect = open_db if initialize else open_db_readonly
    preview = (rules_path is not None and path.resolve() != default_rules.resolve()) or expectations_path is not None
    with closing(connect(database)) as conn, conn:
        conn.execute('BEGIN')
        catalog = build_routing_catalog(conn, today)
        if dispatch is None:
            dispatch = latest_audit(conn)
        for request, choice in evaluate_routes(conn, rules, quota_rules, accounts, catalog, now, today):
            ranked = [item for item in (choice.primary, *choice.fallbacks) if item is not None]
            norm_domain = choice.domain if choice.domain is not None else request.domain
            norm_spec = request.specialty if request.specialty is not None else norm_domain
            norm_request = RouteRequest(
                request.role, request.task_kind, specialty=norm_spec,
                difficulty=choice.difficulty, domain=norm_domain,
            )
            ranked_routes.append((norm_request, ranked))
            shortlist_reasons = [reason for candidate in ranked[:4] for reason in candidate.reasons]
            routes.append({
                'role': request.role, 'task_kind': request.task_kind,
                'difficulty': choice.difficulty, 'domain': norm_domain, 'specialty': norm_spec,
                'primary': _choice(choice.primary),
                'fallbacks': [_choice(candidate) for candidate in choice.fallbacks],
                'primary_reasons': [reason.to_payload() for reason in choice.primary.reasons] if choice.primary else [],
                'excluded': [exclusion.to_payload() for exclusion in choice.excluded],
                'rules': _route_rules(norm_request, rules, shortlist_reasons, choice.excluded),
            })
        expectation_routes = list(ranked_routes)
        seen_keys = {_request_key(request) for request, _ in ranked_routes}
        for call_request, norm_request in _expectation_requests(expectations, rules, seen_keys):
            extra_choice = recommend(
                conn, call_request, accounts=accounts, rules=rules, quota_rules=quota_rules,
                catalog=catalog, now=now, today=today, include_reservations=False, include_telemetry=False,
            )
            extra_ranked = [item for item in (extra_choice.primary, *extra_choice.fallbacks) if item is not None]
            expectation_routes.append((norm_request, extra_ranked))
        quota_context = _quota_context(conn, accounts, quota_rules, format_utc(now))

    return {
        'version': _SNAPSHOT_VERSION, 'captured_at': now, 'rules_version': rules.version, 'routes': routes,
        'rules_digest': rules_digest, 'expectations_digest': expectations_digest,
        'a2aops_model': '/'.join(rules.a2aops_model[:2]) if rules.a2aops_model is not None else None,
        'preview': preview,
        'expectations': _expectation_report(expectations, expectation_routes, rules, accounts, dispatch, effective=not preview),
        'rule_metadata': {
            key: {'basis': _public_basis(meta.basis), 'confirm_with_human': meta.confirm_with_human}
            for key, meta in rules.metadata.items()
        },
        'rule_lifecycle': rule_lifecycle(rules, strategy_dir, today=today),
        'backup_coverage': _backup_coverage(rules, catalog, accounts, today, ranked_routes),
        **({'quota_context': quota_context} if quota_context else {}),
    }


def save_snapshot(root: Path, label: str, data: dict) -> str:
    if not _LABEL.fullmatch(label):
        raise RouteRulesError('strategy_label')
    stamp = utc_now().strftime('%Y%m%dT%H%M%S.%fZ')
    destination = root / f'{stamp}-{label}.json'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    chmod_private(root, 0o700)
    atomic_private_text(destination, json.dumps(data, allow_nan=False, indent=2) + '\n')
    return destination.name


def snapshot(root: Path, label: str, *, rules_path: Path | None = None,
             expectations_path: Path | None = None) -> str:
    if not _LABEL.fullmatch(label):
        raise RouteRulesError('strategy_label')
    data = audit(rules_path=rules_path, expectations_path=expectations_path, initialize=True, strategy_dir=root)
    return save_snapshot(root, label, data)


def latest_snapshots(root: Path, *, effective_only: bool = False):
    for path in sorted(root.glob('*.json'), reverse=True):
        if _SNAPSHOT_ID.fullmatch(path.name) and not path.is_symlink() and path.is_file():
            if not effective_only or not read_snapshot(path).get('preview', False):
                yield path


def select_snapshots(root: Path, before: Path | None, after: Path | None, *,
                     effective_only: bool = False, allow_first: bool = False) -> tuple[Path | None, Path, str]:
    def resolve(path: Path) -> Path:
        return path if path.is_file() else root / path

    recent = latest_snapshots(root, effective_only=effective_only)
    end = resolve(after) if after is not None else next(recent, None)
    source = 'explicit'
    if before is not None:
        start = resolve(before)
    else:
        start = confirmed_snapshot(root) if load_settings().baseline == 'confirmed' else None
        source = 'confirmed' if start is not None else 'previous'
        if start is None:
            start = next((path for path in recent if end is not None and path.name < end.name), None)
    if (end is None or not end.is_file()
            or (start is None and not allow_first) or (start is not None and not start.is_file())):
        raise RouteRulesError('strategy_snapshots_missing')
    return start, end, source


def route_difficulty(row: dict) -> str:
    if row.get('difficulty'):
        return row['difficulty']
    if row.get('role') == 'suborc' and row.get('task_kind') in LEGACY_TASK_ALIASES:
        return 'hard'
    return 'standard'


def _route_key(row: dict) -> tuple[str, str, str, str]:
    domain = row.get('domain') if row.get('domain') is not None else row.get('specialty')
    return row['role'], row['task_kind'], route_difficulty(row), domain or ''


def _parse_snapshot(content: bytes) -> dict:
    try:
        data = json.loads(content)
        if data['version'] not in (1, _SNAPSHOT_VERSION):
            raise ValueError
        rows = data['routes']
        by_request = {_route_key(row): row for row in rows}
        if len(rows) != len(by_request):
            raise ValueError
        return data
    except (KeyError, TypeError, ValueError):
        raise RouteRulesError('strategy_snapshot_invalid') from None


def read_snapshot(path: Path) -> dict:
    return _parse_snapshot(path.read_bytes())


def _manual_review_path(root: Path, before: Path, payload_digest: str) -> Path:
    key = sha256(f'{before.name}:{payload_digest}'.encode()).hexdigest()
    return root / f'reviewed-{key}.json'


def _manual_review_digest(before: dict, after: dict) -> str:
    from .strategy_review_diff import build_diff

    limit = load_settings().llm_review.max_input_chars
    return build_diff(before, after, 'explicit', max_input_chars=limit).payload_digest


def _strategy_input_digests(snapshot: dict) -> list[str | None]:
    return [snapshot.get('rules_digest'), snapshot.get('expectations_digest')]


def mark_reviewed(root: Path, before: Path, after: Path) -> dict:
    snapshots, digests = [], []
    for path in (before, after):
        if (not _SNAPSHOT_ID.fullmatch(path.name) or path.is_symlink()
                or path.resolve() != root.resolve() / path.name):
            raise RouteRulesError('strategy_snapshot_id')
        raw = path.read_bytes()
        snapshots.append(_parse_snapshot(raw))
        digests.append(sha256(raw).hexdigest())
    before_data, after_data = snapshots
    payload_digest = _manual_review_digest(before_data, after_data)
    receipt = {
        'status': 'marked_reviewed', 'from_snapshot': before.name, 'to_snapshot': after.name,
        'snapshot_digests': digests, 'reviewed_at': format_utc(),
        'payload_digest': payload_digest, 'input_digests': _strategy_input_digests(after_data),
    }
    atomic_private_text(_manual_review_path(root, before, payload_digest), json.dumps(receipt) + '\n')
    return receipt


def manually_reviewed(root: Path, before: Path | None, after: Path, *, payload_digest: str | None = None) -> bool:
    if before is None:
        return False
    try:
        current = read_snapshot(after) if payload_digest is None else None
        if payload_digest is None:
            payload_digest = _manual_review_digest(read_snapshot(before), current)
        path = _manual_review_path(root, before, payload_digest)
        if path.is_symlink() or not path.is_file():
            return False
        receipt = json.loads(path.read_bytes())
        if (not isinstance(receipt, dict) or receipt['status'] != 'marked_reviewed'
                or receipt['from_snapshot'] != before.name or receipt['payload_digest'] != payload_digest
                or not _SNAPSHOT_ID.fullmatch(receipt['to_snapshot'])):
            return False
        reviewed = root / receipt['to_snapshot']
        if any(path.is_symlink() for path in (before, reviewed, after)):
            return False
        if receipt['snapshot_digests'] != [sha256(path.read_bytes()).hexdigest() for path in (before, reviewed)]:
            return False
        return receipt['input_digests'] == _strategy_input_digests(read_snapshot(after) if current is None else current)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False


def confirm(root: Path, name: str) -> dict:
    if not _SNAPSHOT_ID.fullmatch(name):
        raise RouteRulesError('strategy_snapshot_id')
    snapshot_path = root / name
    if snapshot_path.is_symlink() or not snapshot_path.is_file():
        raise RouteRulesError('strategy_snapshot_id')
    raw = snapshot_path.read_bytes()
    data = _parse_snapshot(raw)
    report = data.get('expectations', {})
    if report.get('configured') is not True or not report.get('results'):
        raise RouteRulesError('strategy_expectations_unchecked')
    if report.get('violations') != 0 or any(
        row['status'] not in ('pass', 'not_applicable', 'warn') for row in report['results']
        if row.get('kind') != 'dispatch_recorded'
    ):
        raise RouteRulesError('strategy_expectations_failed')
    rules_file = _default_rules_path()
    rules = load_route_rules(rules_file)
    expectations, digest = load_expectations(rules)
    if (data.get('rules_digest') != sha256(rules_file.read_bytes()).hexdigest()
            or not digest or data.get('expectations_digest') != digest
            or {item.id for item in expectations if item.kind != 'dispatch_recorded'}
            != {row['id'] for row in report['results'] if row.get('kind') != 'dispatch_recorded'}):
        raise RouteRulesError('strategy_snapshot_outdated')
    receipt = {'snapshot': name, 'digest': sha256(raw).hexdigest(), 'confirmed_at': format_utc()}
    atomic_private_text(root / _CONFIRMED, json.dumps(receipt) + '\n')
    return receipt


def confirmed_snapshot(root: Path) -> Path | None:
    try:
        raw = (root / _CONFIRMED).read_bytes()
    except FileNotFoundError:
        return None
    try:
        record = json.loads(raw)
        name, digest = record['snapshot'], record['digest']
        if not _SNAPSHOT_ID.fullmatch(name) or not _DIGEST.fullmatch(digest):
            raise ValueError
        path = root / name
        if path.is_symlink() or sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError
        return path
    except (KeyError, TypeError, ValueError, OSError):
        raise RouteRulesError('strategy_baseline_invalid') from None


def _shortlist(route: dict | None) -> dict | None:
    if route is None:
        return None
    return {'primary': route['primary'], 'fallbacks': route['fallbacks'][:3]}


def _delta(before: dict, after: dict, key: str) -> dict:
    old, new = before.get(key, []), after.get(key, [])
    return {'added': [item for item in new if item not in old], 'removed': [item for item in old if item not in new]}


def _keyed_routes(data: dict) -> dict:
    return {_route_key(row): row for row in data['routes']}


def _rule_ids(row: dict | None) -> set[str]:
    if row is None:
        return set()
    return set(row.get('rules', ())) | {item['rule'] for item in row.get('primary_reasons', ())}


def compare(before: Path, after: Path, source: str = 'explicit') -> dict:
    return {'from': before.name, 'to': after.name,
            **compare_snapshots(read_snapshot(before), read_snapshot(after), source)}


def compare_snapshots(old_snapshot: dict, new_snapshot: dict, source: str) -> dict:
    old, new = _keyed_routes(old_snapshot), _keyed_routes(new_snapshot)
    protected = set(load_settings().confirm_rules)
    for snapshot_data in (old_snapshot, new_snapshot):
        protected.update(key for key, meta in snapshot_data.get('rule_metadata', {}).items()
                         if meta.get('confirm_with_human') is True)
    summary = dict.fromkeys(('added', 'removed', 'changed', 'unchanged'), 0)
    comparisons = []
    for role, task, difficulty, domain in sorted(old.keys() | new.keys()):
        key = (role, task, difficulty, domain)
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
        confirm_rules = (_rule_ids(left) | _rule_ids(right)) & protected if old_choices != new_choices else set()
        confirm_rules.update(
            item['rule'] for rows in exclusions.values() for item in rows
            if item['rule'] == 'R-plan-exclusions' and item['rule'] in protected
        )
        comparisons.append({
            'role': role, 'task_kind': task, 'difficulty': difficulty,
            'domain': domain or None, 'specialty': domain or None, 'status': status,
            'before': old_choices, 'after': new_choices, 'primary_reasons': reasons, 'exclusions': exclusions,
            'confirm_rules': sorted(confirm_rules),
        })
    total = len(comparisons)
    result = {
        'comparisons': comparisons,
        'baseline': source, 'human_review_count': sum(bool(row['confirm_rules']) for row in comparisons),
        'expectations': {'before': old_snapshot.get('expectations'), 'after': new_snapshot.get('expectations')},
        'summary': {'total': total, 'changed_combinations': total - summary['unchanged'], **summary},
    }
    before, after = old_snapshot.get('quota_context'), new_snapshot.get('quota_context')
    if before is not None or after is not None:
        result['quota_context'] = {'before': before, 'after': after}
    return result
