"""Schedule a scoped rootorc backup from verified quota and routing facts."""

from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import shlex

from ..catalog.build import build_catalog, load_mapping
from ..catalog.labels import load_labels
from ..catalog.tiers import load_tier_rules
from ..daemon.events import _close, _open
from ..daemon.orca import _identifier, _key, _object, _paged_workers
from ..paths import config_dir
from ..quota.accounts import is_agyw_profile
from ..quota.collect import QuotaRow, latest_active, latest_credits
from ..quota.model import QuotaSourceError
from ..quota.orca import parse_orca
from ..router.capacity import current_window
from ..router.launch import LaunchSpec, launch_argv, valid_model_id
from ..router.recommend import _pool, _quota_evidence
from ..router.rules import load_route_rules
from ..runner import CommandError
from ..timeutil import utc_now
from .agy_switch import SwitchError
from .coordination import CoordinationError, run_record
from .operation_plan import OperationPlans, PlanError
from .session_relocate import RelocationHost, RelocateError

_DATA = Path(__file__).resolve().parents[1] / 'data'
_WINDOWS = {'5h': 90, 'weekly': 95}
_MODELS = (
    ('antigravity', ('claude-opus-5-5',), None),
    ('antigravity', ('gemini-4-carbon',), 'high'),
    ('antigravity', ('gemini-4-hydrogen',), 'xhigh'),
    ('codex', ('gpt-6.2-astra', 'gpt-6-astra'), 'xhigh'),
)

STALE = 'claude_quota_stale'
THRESHOLD = 'rootorc_backup_threshold'
READY = 'rootorc_backup_ready'
REVIEW = 'rootorc_backup_review'


def quota_threshold(rows, account, now, max_age_minutes=10):
    windows = {row.period: row for row in rows if row.account == account and row.agent == 'claude'
               and row.source == 'orca' and row.pool == 'default' and row.period in _WINDOWS}
    fresh = [row for row in windows.values() if current_window(row, now) and row.resets_at
             and utc_now(now) - utc_now(row.observed_at) <= timedelta(minutes=max_age_minutes)]
    if any(row.used_percent >= 100 for row in fresh):
        return 'exhausted'
    if any(row.used_percent >= _WINDOWS[row.period] for row in fresh):
        return 'threshold'
    return 'below' if len(fresh) == len(_WINDOWS) else 'stale'


def backup_routes(models, accounts, today):
    routes = []
    for agent, names, effort in _MODELS:
        for name in names:
            for model in models:
                if (model['agent'] != agent or model['model'] != name
                        or effort and model['effort'] != effort
                        or not effort and model['effort'] is not None
                        or not valid_model_id(model['cli_model_id'], allow_space=True)):
                    continue
                for account in sorted(accounts, key=lambda item: item.id):
                    if (account.agent != agent or not account.tracked or account.is_paused(today)
                            or account.expires and account.expires < today):
                        continue
                    if agent == 'antigravity' and (
                        not is_agyw_profile(account.agyw_profile)
                        or name == 'claude-opus-5-5' and (account.plan or '').lower() != 'ultra'
                    ):
                        continue
                    routes.append(dict(agent=agent, account=account.id, model=name,
                                       cli_model=model['cli_model_id'], effort=effort,
                                       pool=_pool(account, name, model['pool'])))
    return routes


def catalog_routes(conn, accounts, now):
    catalog = build_catalog(conn, labels=load_labels([_DATA / 'labels.toml', config_dir() / 'labels.toml']),
                            mapping=load_mapping(_DATA / 'aa-map.toml'),
                            rules=load_tier_rules(_DATA / 'rules' / 'tiers.toml'), today=utc_now(now).date(),
                            record_label_history=False)
    return backup_routes(catalog.rows, accounts, utc_now(now).astimezone().date())


def select_route(conn, record, records, rows, accounts, quota_rules, now):
    by_account = {account.id: account for account in accounts}
    active = latest_active(conn, accounts, now, quota_rules.max_age_minutes)
    credits = {item.account: item for item in latest_credits(conn, quota_rules.max_age_minutes)}
    rules = load_route_rules()
    today = utc_now(now).astimezone().date()
    for route in record['spec']['routes']:
        account = by_account.get(route['account'])
        if (not account or not account.tracked or account.agent != route['agent'] or account.is_paused(today)
                or account.expires and account.expires < today
                or route['pool'] in account.reserved_pools):
            continue
        if route['agent'] == 'antigravity':
            if not is_agyw_profile(account.agyw_profile) or (
                route['model'] == 'claude-opus-5-5' and (account.plan or '').lower() != 'ultra'
            ):
                continue
        else:
            state = active.get('codex')
            if state is None or (state.account, state.status) != (account.id, 'known'):
                continue
        relevant = [row for row in rows if row.account == account.id and row.pool == route['pool']]
        evidence, _ = _quota_evidence(conn, account, route['pool'], relevant, credits.get(account.id),
                                      rules, quota_rules, now)
        expected = set(evidence.expected_periods)
        if not expected or any(window.status != 'ok' or window.prediction.status in (
            'exhausts', 'exhausts_before_reset',
        ) for window in evidence.windows if window.estimate.period in expected):
            continue
        if not expected <= {window.estimate.period for window in evidence.windows}:
            continue
        peers = sum(
            other['id'] != record['id'] and other['phase'] in (
                'launch_pending', 'launched', 'handoff_ready', 'transfer_pending', 'taken_over',
            ) and (other.get('route') or {}).get('account') == account.id
            and (other.get('route') or {}).get('pool') == route['pool']
            for other in records
        )
        remaining = evidence.capacity.tasks_remaining
        if evidence.capacity.quality in ('exhausted', 'stale_exhausted', 'nearly_exhausted'):
            continue
        if remaining is not None and remaining < peers + 1 or remaining is None and peers:
            continue
        return route
    return None


def _system_quota(host, accounts, reader, now, max_age_minutes):
    payload = json.loads(host.runner([reader.executable, 'account', 'list', '--json'], timeout=5))
    result = _object(payload.get('result'))
    claude = _object(result.get('claude'))
    limits = _object(_object(result.get('rateLimits')).get('claude'))
    if (claude.get('accounts') != [] or claude.get('activeAccountId') not in (None, 'system')
            or (limits.get('usageMetadata') or {}).get('authProvenance') != 'system'):
        raise PlanError('claude_account_unverified')
    observations = parse_orca(payload, list(accounts), {}).observations
    rows = [QuotaRow(item.account, item.agent, item.pool, item.period, item.used_percent,
                     item.resets_at, item.observed_at, 'orca', None, (), 'ok')
            for item in observations if item.agent == 'claude']
    return quota_threshold(rows, accounts[0].id, now, max_age_minutes)


class RootorcHost(RelocationHost):
    def prepare_backup(self, handle, account, routes):
        reader = self.reader()
        row, endpoint = self.endpoint(reader, handle)
        process, _, config, sid, _ = self.claude(row, endpoint, require_idle=False)
        if config != self.home / '.claude':
            raise PlanError('claude_account_unverified')
        identity = self.registry_identity(reader, endpoint)
        if identity is None:
            raise PlanError('registry_unverified')
        run = reader.query('orchestration', 'run-current', '--from', handle, '--full').get('run')
        if not isinstance(run, dict) or run.get('coordinator_handle') != handle or not _identifier(run.get('id')):
            raise PlanError('run_unverified')
        return {'runtime': reader.runtime_id, 'registry': identity, 'handle': handle, 'incarnation': endpoint.incarnation,
                'workspace': endpoint.workspace, 'worktree': endpoint.path, 'process': list(process.key),
                'session': sid, 'config': str(config), 'account': account.id, 'routes': routes, 'run': run['id']}

    def verify_claude(self, spec, accounts, now, max_age):
        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, spec['handle'])
        process, _, config, sid, _ = self.claude(row, endpoint, require_idle=False)
        if (endpoint.incarnation != spec['incarnation'] or list(process.key) != spec['process']
                or sid != spec['session'] or str(config) != spec['config'] or config != self.home / '.claude'
                or run_record(reader, spec['run']).get('coordinator_handle') != spec['handle']):
            raise PlanError('plan_changed')
        return _system_quota(self, accounts, reader, now, max_age)

    def launch_backup(self, spec, plan_id, route):
        from ..quota.accounts import load_accounts
        from .playbooks import load_playbooks

        reader = self.reader(spec['runtime'])
        if self.target(reader, 'id:' + spec['workspace']) != (spec['workspace'], spec['worktree']):
            raise PlanError('target_unverified')
        accounts = load_accounts(self.account_path)
        account = next((item for item in accounts if item.id == route['account'] and item.tracked), None)
        if (account is None or account.agent != route['agent']
                or account.is_paused(utc_now().astimezone().date())):
            raise PlanError('backup_account_unavailable')
        if route['agent'] == 'antigravity':
            from ..daemon.service import _playbook_versions
            book = load_playbooks()['P-agyw-launch']
            if not book.supports(_playbook_versions(book.id, self.runner)):
                raise PlanError('unsupported_version')
            launch = LaunchSpec('agyw', route['agent'], route['account'], route['cli_model'], route['effort'])
            base = launch_argv(launch, worktree='id:' + spec['workspace'], spec_file='', account=account)
            command = base[base.index('--command') + 1]
        else:
            command = shlex.join(('codex', '--model', route['cli_model'], '-c',
                                  f'model_reasoning_effort="{route["effort"]}"'))
        result = reader.query('terminal', 'create', '--worktree', 'id:' + spec['workspace'],
                              '--title', backup_title(plan_id), '--command', command)
        handle = _object(result.get('terminal')).get('handle')
        if not _identifier(handle):
            raise PlanError('backup_launch_unknown')
        return handle

    def find_backup(self, spec, plan_id):
        reader = self.reader(spec['runtime'])
        found = [row for row in self._terminals(reader)
                 if row.get('title') == backup_title(plan_id) and row.get('worktreeId') == spec['workspace']]
        return found[0]['handle'] if len(found) == 1 else None

    def ready_backup(self, spec, plan_id, handle, route):
        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, handle)
        if (row.get('title') != backup_title(plan_id) or endpoint.workspace != spec['workspace']
                or endpoint.agent != route['agent'] or endpoint.waiting is not False or not endpoint.writable):
            return False
        errs = set()
        workers = _paged_workers(reader, None, errs)
        return not errs and not any(worker.get('terminalState') != 'released'
                                   and (worker.get('resource') or {}).get('terminalHandle') == handle
                                   for worker in workers)


def backup_title(plan_id):
    return 'opena2a-backup-' + plan_id[:16]


def existing_plans(store):
    for file in sorted(store.root.glob('*.json')):
        try:
            yield store.read(file.stem)
        except (PlanError, OSError, ValueError):
            continue


def start_backup(store, plan_id, host, route):
    with store.locked(plan_id) as record:
        if record['phase'] != 'planned':
            return record['phase']
        store.require(record)
        if route not in record['spec']['routes']:
            raise PlanError('plan_changed')
        record.update(route=route, phase='launch_pending')
        store.save(record)
        try:
            record['replacement'] = host.launch_backup(record['spec'], plan_id, route)
        except PlanError as error:
            if str(error) in ('target_unverified', 'backup_account_unavailable', 'unsupported_version'):
                record['phase'] = 'planned'
                record.pop('route', None)
                store.save(record)
            raise
        record['phase'] = 'launched'
        store.save(record)
        return 'launched'


def poll_backups(conn, *, root, snapshot, accounts, rows, quota_rules, now, runner):
    store = OperationPlans(Path(root) / 'rootorc-backup', clock=lambda: now)
    records = tuple(existing_plans(store))
    if not records or not snapshot.routing_ready or not snapshot.registry_config or not snapshot.scope:
        return
    claude_accounts = [account for account in accounts if account.agent == 'claude' and account.tracked]
    configured = snapshot.registry_config
    if configured.environment != 'local' or configured.directory is None:
        return
    for record in records:
        spec = record['spec']
        if (spec['runtime'] != snapshot.runtime_id or record['phase'] in ('taken_over', 'closed') or record['revoked']
                or utc_now(now) >= utc_now(record['expires_at'])):
            continue
        owner_key = _key(configured.secret, 'recipient', *spec['registry'])
        session = next((item for item in snapshot.sessions if item.owner == owner_key and item.agent == 'claude'
                        and item.session_ref.get('terminal_handle') == spec['handle']), None)
        if session is None:
            continue

        def event(code, evidence, condition):
            with conn:
                if condition:
                    _open(conn, code, 'session', session.key, evidence, now, runtime=snapshot.scope,
                          agent='claude')
                else:
                    _close(conn, 'session', session.key, code, now, 'backup_state_changed')

        valid_account = len(claude_accounts) == 1 and claude_accounts[0].id == spec['account']
        state = quota_threshold(rows, spec['account'], now, quota_rules.max_age_minutes) if valid_account else 'unverified'
        event(STALE, 'claude_quota_unusable', state == 'stale')
        event(THRESHOLD, 'claude_threshold', state in ('threshold', 'exhausted') and record['phase'] == 'planned')
        if not record['approval']:
            continue
        try:
            if record['phase'] == 'planned' and state in ('threshold', 'exhausted'):
                from ..daemon.service import private_lock
                with private_lock(store.root / 'allocation.lock', blocking=False):
                    host = RootorcHost(runner=runner)
                    host.runtime = snapshot.runtime_id
                    host.config = replace(host.config, directory=configured.directory, runtime_id=snapshot.runtime_id)
                    live = host.verify_claude(spec, claude_accounts, now, quota_rules.max_age_minutes)
                    if live == 'stale':
                        event(STALE, 'claude_quota_unusable', True)
                    if live not in ('threshold', 'exhausted'):
                        continue
                    route = select_route(conn, record, tuple(existing_plans(store)), rows, accounts, quota_rules, now)
                    if route is None:
                        event(REVIEW, 'backup_needs_review', True)
                    else:
                        start_backup(store, record['id'], host, route)
                        event(REVIEW, 'backup_needs_review', False)
            elif record['phase'] in ('launch_pending', 'launched', 'handoff_ready'):
                host = RootorcHost(runner=runner)
                host.runtime = snapshot.runtime_id
                host.config = replace(host.config, directory=configured.directory, runtime_id=snapshot.runtime_id)
                if record['phase'] == 'launch_pending':
                    replacement = host.find_backup(spec, record['id'])
                    if replacement:
                        with store.locked(record['id']) as updated:
                            store.require(updated)
                            updated.update(phase='launched', replacement=replacement)
                            store.save(updated)
                            record = updated
                if record.get('replacement') and host.ready_backup(spec, record['id'], record['replacement'], record['route']):
                    with store.locked(record['id']) as updated:
                        if updated['phase'] == 'launched':
                            updated['phase'] = 'handoff_ready'
                            store.save(updated)
                    event(READY, 'backup_handoff_ready', True)
        except (PlanError, RelocateError, CoordinationError, CommandError, SwitchError, OSError, QuotaSourceError):
            event(REVIEW, 'backup_needs_review', True)
