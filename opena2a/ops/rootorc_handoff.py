"""Schedule rootorc backups and transfer verified Run and Registry bindings."""

from contextlib import ExitStack, nullcontext
from dataclasses import replace
from datetime import timedelta
import os
import re
import stat
from uuid import NAMESPACE_OID, UUID, uuid5
import json
from pathlib import Path

from ..catalog.build import build_catalog, load_mapping
from ..catalog.inventory import AGENTS
from ..catalog.labels import load_labels
from ..catalog.tiers import load_tier_rules
from ..daemon.delivery import ready_screen
from ..daemon.events import BACKUP_REVIEW_CODE, _close, _open, _stored_session_ref
from ..daemon.orca import _activity, _identifier, _key, _object, _paged_workers, _runs, _same_endpoint
from ..daemon.service import LockBusy, private_lock
from ..paths import config_dir
from ..quota.accounts import AccountError, is_agyw_profile, load_accounts
from ..quota.collect import QuotaRow, latest_active, latest_credits
from ..quota.model import QuotaSourceError
from ..quota.switch_tools import read_codex_auth
from ..quota.orca import parse_orca
from ..router.capacity import current_window
from ..router.launch import LaunchError, LaunchSpec, launch_argv, valid_model_id
from ..router.recommend import _pool, _quota_evidence
from ..router.rules import load_route_rules
from ..runner import CommandError
from ..sessions.relocation import RelocationError, claude_config_root
from ..timeutil import format_utc, utc_now
from .agy_switch import SwitchError
from .coordination import (CoordinationError, bind_registry, bind_run, registry_binding,
                           registry_matches, registry_record, registry_rootorc, run_record)
from .operation_plan import OperationPlans, PlanError, route_selector
from .agy_switch_host import process_chain
from .session_relocate import RelocationHost, RelocateError

_DATA = Path(__file__).resolve().parents[1] / 'data'
_WINDOWS = {'5h': 90, 'weekly': 95}
_CLAUDE_AUTH_OVERRIDES = frozenset({
    b'ANTHROPIC_API_KEY', b'ANTHROPIC_AUTH_TOKEN', b'ANTHROPIC_BASE_URL', b'CLAUDE_CODE_OAUTH_TOKEN',
})
STALE = 'claude_quota_stale'
THRESHOLD = 'rootorc_backup_threshold'
READY = 'rootorc_backup_ready'
REVIEW = 'rootorc_backup_review'
_BACKUP_EVENTS = (STALE, THRESHOLD, READY, REVIEW)
_REVIEW_ERRORS = (PlanError, RelocateError, CoordinationError, CommandError, SwitchError,
                  AccountError, LaunchError, QuotaSourceError)
_TRANSFER_ERRORS = (CommandError, CoordinationError, PlanError, RelocateError, SwitchError,
                    AccountError, OSError, ValueError, TypeError, KeyError, QuotaSourceError)
_RESERVED = frozenset({'launch_pending', 'launched', 'handoff_ready', 'transfer_pending'})
_TAKEOVER_READY = ('planned', 'launched', 'handoff_ready')
_SUPERSEDED = (*_TAKEOVER_READY, 'launch_pending')
_SETUP_PROMPT = re.compile(r'sign in|log in|login required|terms of service|choose.*theme|workspace trust|'
                           r'data (?:usage|collection)|authentication failed|\[Pasted text', re.I)


def _account_matches(account, route, today, rules):
    if (not account or not account.tracked or account.agent != route['agent'] or account.is_paused(today)
            or account.expires and account.expires < today or route['pool'] in account.reserved_pools):
        return False
    combo = (route['agent'], route['model'], route['effort'])
    exclusions = rules.excluded_for_plan(account.agent, (account.plan or '').lower(), None)
    if any(selector.matches(combo) for selector in exclusions) or any(
        choice.selector.matches(combo)
        and (_pool(account, route['model'], choice.pool) != route['pool'] or not choice.accepts_plan(account))
        for choice in rules.rootorc_chain
    ):
        return False
    if route['agent'] == 'antigravity':
        return is_agyw_profile(account.agyw_profile) and account.agyw_profile == route['profile']
    return bool(route['agent'] == 'codex' and account.source_key and account.source_key == route['profile'])


def quota_threshold(rows, account, now, max_age_minutes=10, *, margin=0):
    windows = {row.period: row for row in rows if row.account == account and row.agent == 'claude'
               and row.source == 'orca' and row.pool == 'default' and row.period in _WINDOWS}
    fresh = [row for row in windows.values() if current_window(row, now) and row.resets_at
             and utc_now(now) - utc_now(row.observed_at) <= timedelta(minutes=max_age_minutes)]
    if any(row.used_percent >= 100 for row in fresh):
        return 'exhausted'
    if any(row.used_percent >= _WINDOWS[row.period] - margin for row in fresh):
        return 'threshold'
    return 'below' if len(fresh) == len(_WINDOWS) else 'stale'


def backup_routes(models, accounts, today, *, rules=None):
    rules = load_route_rules() if rules is None else rules
    routes = []
    for _, model in rules.rootorc_rows(models):
        agent, name, effort = model['agent'], model['model'], model['effort']
        if (agent == 'claude' or model.get('status') == 'forbidden'
                or any(selector.matches((agent, name, effort)) for selector in rules.blocked_models)
                or not valid_model_id(model['cli_model_id'], allow_space=True)):
            continue
        for account in sorted(accounts, key=lambda item: item.id):
            route = dict(agent=agent, account=account.id, model=name, cli_model=model['cli_model_id'],
                         effort=effort, pool=_pool(account, name, model['pool']),
                         profile=account.agyw_profile if agent == 'antigravity' else account.source_key)
            if _account_matches(account, route, today, rules):
                routes.append(route)
    return routes


def catalog_routes(conn, accounts, now):
    catalog = build_catalog(conn, labels=load_labels([_DATA / 'labels.toml', config_dir() / 'labels.toml']),
                            mapping=load_mapping(_DATA / 'aa-map.toml'),
                            rules=load_tier_rules(_DATA / 'rules' / 'tiers.toml'), today=utc_now(now).date(),
                            record_label_history=False)
    return backup_routes(catalog.rows, accounts, utc_now(now).astimezone().date())


def _route_approved(record, route):
    selectors = (record.get('approval') or {}).get('routes')
    return selectors is None or route_selector(route) in selectors


def select_route(conn, record, records, rows, accounts, quota_rules, now, *, eligible_routes=None):
    by_account = {account.id: account for account in accounts}
    active = latest_active(conn, accounts, now, quota_rules)
    credits = {item.account: item for item in latest_credits(conn, quota_rules, now=now)}
    rules = load_route_rules()
    today = utc_now(now).astimezone().date()
    for route in record['spec']['routes']:
        if not _route_approved(record, route):
            continue
        if eligible_routes is not None and route not in eligible_routes:
            continue
        account = by_account.get(route['account'])
        if not _account_matches(account, route, today, rules):
            continue
        if route['agent'] == 'codex':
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
            other['id'] != record['id'] and not other.get('revoked') and other['phase'] in _RESERVED
            and other['spec']['runtime'] == record['spec']['runtime']
            and utc_now(now) < utc_now(other['expires_at'])
            and (other.get('route') or {}).get('account') == route['account']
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


def _system_account(payload, agent):
    provider = _object(payload.get(agent))
    by_runtime = _object(provider.get('activeAccountIdsByRuntime', {}))
    return (provider.get('accounts') == [] and provider.get('activeAccountId') in (None, 'system')
            and by_runtime.get('host') in (None, 'system'))


def _system_quota(accounts, reader, now, max_age_minutes):
    result = reader.local_accounts()
    limits = _object(_object(result.get('rateLimits')).get('claude'))
    if (not _system_account(result, 'claude')
            or (limits.get('usageMetadata') or {}).get('authProvenance') != 'system'):
        raise PlanError('claude_account_unverified')
    payload = {'ok': True, 'result': result}
    observations = parse_orca(payload, list(accounts), {}).observations
    rows = [QuotaRow(item.account, item.agent, item.pool, item.period, item.used_percent,
                     item.resets_at, item.observed_at, 'orca', None, (), 'ok')
            for item in observations if item.agent == 'claude']
    checked_at = format_utc(max(utc_now(now), utc_now()))
    return quota_threshold(rows, accounts[0].id, checked_at, max_age_minutes)


class RootorcHost(RelocationHost):
    def _matches_system_claude_config(self, config):
        try:
            return config == claude_config_root(self.home / '.claude')
        except RelocationError:
            return False

    def system_claude(self, process, config):
        if not self._matches_system_claude_config(config):
            return False
        for entry in (self.proc / str(process.pid) / 'environ').read_bytes().split(b'\0'):
            key, _, value = entry.partition(b'=')
            if key in _CLAUDE_AUTH_OVERRIDES and value:
                return False
        return True

    @staticmethod
    def current_run(reader, handle):
        run = reader.query('orchestration', 'run-current', '--from', handle, '--full').get('run')
        if not isinstance(run, dict) or run.get('coordinator_handle') != handle or not _identifier(run.get('id')):
            raise PlanError('run_unverified')
        return run

    def prepare_backup(self, handle, account, routes):
        reader = self.reader()
        row, endpoint = self.endpoint(reader, handle)
        observed = self.claude(row, endpoint, require_idle=False, check_restart=False)
        process, config, sid = observed.process, observed.config, observed.session
        if not self.system_claude(process, config):
            raise PlanError('claude_account_unverified')
        run = self.current_run(reader, handle)
        identity = self.registry_identity(reader, endpoint, run=run['id'])
        if identity is None:
            raise PlanError('registry_unverified', reason=self._missing_registry_reason())
        workspace, worktree = self.target(reader, 'id:' + endpoint.workspace)
        if workspace != endpoint.workspace or Path(endpoint.path).resolve(strict=True) != Path(worktree):
            raise PlanError('target_unverified')
        return {'runtime': reader.runtime_id, 'registry': identity, 'handle': handle, 'incarnation': endpoint.incarnation,
                'workspace': workspace, 'worktree': worktree, 'process': list(process.key),
                'session': sid, 'config': str(config), 'account': account.id, 'routes': routes, 'run': run['id']}

    def verify_claude(self, spec, accounts, now, max_age):
        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, spec['handle'])
        observed = self.claude(row, endpoint, require_idle=False, check_restart=False)
        process, config, sid = observed.process, observed.config, observed.session
        if (endpoint.incarnation != spec['incarnation'] or list(process.key) != spec['process']
                or sid != spec['session'] or str(config) != spec['config'] or not self.system_claude(process, config)
                or endpoint.workspace != spec['workspace'] or Path(endpoint.path).resolve(strict=True) != Path(spec['worktree'])
                or self.registry_identity(reader, endpoint, run=spec['run']) != spec['registry']
                or run_record(reader, spec['run']).get('coordinator_handle') != spec['handle']):
            raise PlanError('plan_changed')
        return _system_quota(accounts, reader, now, max_age)

    def prepare_launch(self, spec, plan_id, route, operation_id):
        from ..daemon.service import _playbook_versions
        from .playbooks import load_playbooks

        reader = self.reader(spec['runtime'])
        selector = 'id:' + spec['workspace']
        if self.target(reader, selector) != (spec['workspace'], spec['worktree']):
            raise PlanError('target_unverified')
        account = next((item for item in load_accounts(self.account_path) if item.id == route['account']), None)
        if not _account_matches(account, route, utc_now().astimezone().date(), load_route_rules()):
            raise PlanError('backup_account_unavailable')
        books = load_playbooks()
        book_ids = ['P-rootorc-handoff']
        if route['agent'] == 'antigravity':
            book_ids.append('P-agyw-launch')
        for book_id in book_ids:
            if not books[book_id].supports(_playbook_versions(book_id, self.runner)):
                raise PlanError('unsupported_version')
        if route['agent'] == 'antigravity':
            launch = LaunchSpec('agyw', route['agent'], route['account'], route['cli_model'], route['effort'])
            args = launch_argv(launch, worktree=selector, spec_file='', account=account)
            command = args[args.index('--command') + 1]
            return reader, ('terminal', 'create', '--worktree', selector, '--title', backup_title(plan_id),
                            '--command', command)
        if not {'agent.launch.surface.v1', 'agent.launch.replay.v1'} <= reader.capabilities:
            raise PlanError('unsupported_version')
        if not _system_account(reader.local_accounts(), 'codex') or self.codex_profile() != account.source_key:
            raise PlanError('backup_account_unavailable')
        args = ['agent', 'launch', '--agent', 'codex', '--worktree', selector, '--surface', 'terminal',
                '--model', route['cli_model'], '--retry-launch', operation_id]
        if route['effort'] is not None:
            args.extend(('--effort', route['effort']))
        return reader, tuple(args)

    def codex_profile(self, home=None):
        directory = home or Path(os.environ.get('CODEX_HOME') or self.home / '.codex')
        _, current, _ = read_codex_auth(directory)
        return current

    def launch_backup(self, spec, plan_id, prepared):
        reader, args = prepared
        result = reader.query(*args, timeout=20)
        native = args[:2] == ('agent', 'launch')
        if native:
            outcome = _object(result.get('outcome'))
            if outcome.get('kind') != 'terminal' or result.get('operationId') != args[args.index('--retry-launch') + 1]:
                raise PlanError('backup_launch_unknown')
            handle = outcome.get('handle')
        else:
            handle = _object(result.get('terminal')).get('handle')
        if not _identifier(handle) or handle == spec['handle']:
            raise PlanError('backup_launch_unknown')
        row, endpoint = self.endpoint(reader, handle)
        if (endpoint.workspace != spec['workspace'] or not endpoint.path
                or Path(endpoint.path).resolve(strict=True) != Path(spec['worktree'])):
            raise PlanError('backup_launch_unknown')
        if native and row.get('title') != backup_title(plan_id):
            reader.query('terminal', 'rename', '--terminal', handle, '--title', backup_title(plan_id))
            current_row, current = self.endpoint(reader, handle)
            if current_row.get('title') != backup_title(plan_id) or not _same_endpoint(endpoint, current):
                raise PlanError('backup_launch_unknown')
        elif row.get('title') != backup_title(plan_id):
            raise PlanError('backup_launch_unknown')
        return {'replacement': handle, 'launch_incarnation': endpoint.incarnation}

    def find_backup(self, spec, plan_id):
        reader = self.reader(spec['runtime'])
        found = [row for row in self._terminals(reader)
                 if row.get('title') == backup_title(plan_id) and row.get('worktreeId') == spec['workspace']]
        if len(found) != 1 or found[0].get('handle') == spec['handle']:
            return None
        _, endpoint = self._verify_pane(reader, found[0])
        if not endpoint.path or Path(endpoint.path).resolve(strict=True) != Path(spec['worktree']):
            return None
        return {'replacement': endpoint.handle, 'launch_incarnation': endpoint.incarnation}

    def _backup_endpoint(self, reader, record):
        if _manual_takeover(record):
            raise PlanError('replacement_unverified')
        spec, route = record['spec'], record['route']
        handle = record['replacement']
        row, endpoint = self.endpoint(reader, handle)
        if (handle == spec['handle'] or row.get('title') != backup_title(record['id'])
                or endpoint.workspace != spec['workspace'] or not endpoint.path
                or Path(endpoint.path).resolve(strict=True) != Path(spec['worktree'])
                or endpoint.incarnation != record['launch_incarnation']):
            raise PlanError('replacement_unverified')
        if endpoint.agent != route['agent'] or not endpoint.writable:
            raise PlanError('backup_start_unverified')
        self._require_independent(reader, handle)
        return row, endpoint

    @staticmethod
    def _require_independent(reader, handle):
        errors = set()
        workers = _paged_workers(reader, None, errors)
        if errors or any(worker.get('terminalState') != 'released' and handle in (
            worker.get('agentTerminalHandle'), (worker.get('resource') or {}).get('terminalHandle'),
        ) for worker in workers):
            raise PlanError('replacement_not_independent')

    def _backup_process(self, row, route, *, caller=None):
        name = 'agy' if route['agent'] == 'antigravity' else 'codex'
        if caller is not None:
            root_index = caller.lineage.index(caller.root)
            matches = [process for process in caller.lineage[1:root_index + 1] if process.name == name]
        else:
            processes = self.processes()
            matches = []
            for process in processes.values():
                if process.name != name or process.group != process.foreground:
                    continue
                chain = process_chain(process, processes)
                if chain and chain[-1].foreground == process.group and self._shell_matches(chain[-1], row):
                    matches.append(process)
        if len(matches) != 1:
            raise PlanError('backup_start_unverified')
        process = matches[0]
        proc = self.proc / str(process.pid)
        argv = (proc / 'cmdline').read_bytes().strip(b'\0').split(b'\0')
        model = route['cli_model'].encode()
        if not any(flag + b'=' + model in argv or (flag, model) in zip(argv, argv[1:])
                   for flag in (b'--model', b'-m')):
            raise PlanError('backup_model_unverified')
        if name == 'agy':
            actual_home = self.environment(process).get('HOME')
            if (not actual_home or Path(actual_home).resolve() != self.home / '.agyw' / 'homes' / route['profile']):
                raise PlanError('backup_account_unavailable')
        else:
            prefix = b'CODEX_HOME='
            env = (proc / 'environ').read_bytes().split(b'\0')
            codex_home = next((os.fsdecode(item[len(prefix):]) for item in env if item.startswith(prefix)), '')
            home = Path(codex_home) if codex_home else self.home / '.codex'
            if not home.is_absolute() or self.codex_profile(home) != route['profile']:
                raise PlanError('backup_account_unavailable')

    def ready_backup(self, record, *, reader=None):
        reader = reader or self.reader(record['spec']['runtime'])
        row, endpoint = self._backup_endpoint(reader, record)
        self._backup_process(row, record['route'])
        view = reader.query('agent', 'list')
        if view.get('truncated') is not False or (view.get('hostScope') or {}).get('omittedHostIds'):
            raise PlanError('backup_start_unverified')
        states = [item.get('state') for item in view.get('agents', []) if item.get('kind') == 'terminal'
                  and item.get('worktreeId') == endpoint.workspace and
                  item.get('paneKey') == row['tabId'] + ':' + row['leafId']]
        screen = ready_screen(reader, endpoint, require_empty=True)
        if (endpoint.waiting is not False or len(states) != 1 or _activity(states[0]) != 'idle'
                or not screen or any(_SETUP_PROMPT.search(line) for line in screen[-8:])):
            raise PlanError('backup_prompt_unready')
        return endpoint

    def backup_caller(self, record, pid):
        spec = record['spec']
        try:
            binding = self._caller(pid, spec['runtime'])
        except (OSError, ValueError, CommandError):
            binding = None
        if binding is None or binding[1].handle != record.get('replacement'):
            raise PlanError('replacement_required')
        reader, caller_endpoint, caller = binding
        row, endpoint = self._backup_endpoint(reader, record)
        if (not _same_endpoint(endpoint, caller_endpoint)
                or endpoint.incarnation != record.get('backup_incarnation')):
            raise PlanError('replacement_unverified')
        self._backup_process(row, record['route'], caller=caller)
        if not self._pane_binding_unchanged(caller):
            raise PlanError('backup_start_unverified')
        return endpoint

    def _takeover_binding(self, pid, runtime):
        try:
            binding = self._caller(pid, runtime)
            if binding is not None and self._pane_binding_unchanged(binding[2]):
                return binding[:2]
        except (OSError, ValueError, CommandError):
            pass
        raise PlanError('replacement_required')

    def _verify_replacement(self, reader, endpoint, spec):
        if endpoint.handle == spec['handle']:
            raise PlanError('replacement_required')
        if (endpoint.workspace != spec['workspace'] or _resolved_path(endpoint.path) != Path(spec['worktree'])
                or not endpoint.writable or endpoint.agent not in AGENTS):
            raise PlanError('replacement_unverified')
        self._require_independent(reader, endpoint.handle)

    def takeover_caller(self, record, pid):
        spec = record['spec']
        reader, caller = self._takeover_binding(pid, spec['runtime'])
        if record['phase'] not in _TAKEOVER_READY or spec.get('mode') == 'direct':
            _require_bound_replacement(record, caller)
        self._verify_replacement(reader, caller, spec)
        return caller

    def _takeover_endpoint(self, reader, record):
        rows = [row for row in self._terminals(reader) if row.get('handle') == record['replacement']]
        if len(rows) != 1 or not all(_identifier(rows[0].get(key)) for key in ('tabId', 'leafId')):
            raise PlanError('replacement_unverified')
        row, endpoint = self._verify_pane(reader, rows[0])
        _require_bound_replacement(record, endpoint)
        self._verify_replacement(reader, endpoint, record['spec'])
        return row, endpoint

    def direct_takeover_source(self, pid, name):
        runtime = self.runtime or self.reader().runtime_id
        reader, caller = self._takeover_binding(pid, runtime)
        if not caller.writable or caller.agent not in AGENTS:
            raise PlanError('replacement_unverified')
        self._require_independent(reader, caller.handle)
        worktree = _resolved_path(caller.path)
        record = registry_rootorc(self.config.directory, name, reader)
        binding = record['orca_binding']
        handle, incarnation = binding.get('terminalHandle'), binding.get('incarnationId')
        if (worktree is None or not worktree.is_dir() or binding.get('runtimeId') != runtime or not _identifier(handle)
                or not _identifier(incarnation) or binding.get('worktreeId') != caller.workspace
                or _resolved_path(record['worktree_path']) != worktree):
            raise PlanError('registry_unverified', reason='binding_mismatch')
        runs = {key[2] for item in record['memberships'] if item['run'] is not None
                and (key := item['run']['key'])[:2] == ['orca', runtime]}
        if len(runs) != 1:
            raise PlanError('run_unverified')
        run_id = runs.pop()
        spec = dict(runtime=runtime, registry=record['key'], handle=handle, incarnation=incarnation,
                    workspace=caller.workspace, worktree=str(worktree), run=run_id, brand=record['brand'],
                    mode='direct')
        if record['worktree_path'] != spec['worktree']:
            spec['registry_worktree'] = record['worktree_path']
        current = registry_record(self.config.directory, spec['registry'], reader)
        if (current.get('role') != 'rootorc' or current.get('brand') != spec['brand']
                or not registry_matches(current, _predecessor_binding(spec))):
            raise PlanError('registry_unverified', reason='binding_mismatch')
        if run_record(reader, run_id).get('coordinator_handle') != handle:
            raise PlanError('run_unverified')
        if handle == caller.handle and (incarnation != caller.incarnation or record['brand'] != caller.agent):
            raise PlanError('replacement_required')
        return spec, caller

    def wake_backup(self, record, *, approve):
        reader = self.reader(record['spec']['runtime'])
        endpoint = self.ready_backup(record, reader=reader)
        if (endpoint.incarnation != record['backup_incarnation']
                or 'terminal.prompt-delivery.v1' not in reader.capabilities):
            raise PlanError('backup_prompt_unready')
        if self.registry_identity(reader, endpoint) is not None or any(
            run.get('coordinator_handle') == endpoint.handle for run in _runs(reader).values()
        ):
            raise PlanError('replacement_not_independent')
        current = self.ready_backup(record, reader=reader)
        if not _same_endpoint(endpoint, current) or current.last_output_at != endpoint.last_output_at:
            raise PlanError('backup_prompt_unready')
        approve()
        request_id = str(uuid5(NAMESPACE_OID, 'opena2a:backup-notice:' + record['id']))
        send = _object(reader.query(
            'terminal', 'send', '--terminal', current.handle, '--text',
            f"opena2a rootorc takeover --plan-id {record['id']} --prepare",
            '--enter', '--wait-submit', '1', '--retry-request', request_id,
        ).get('send'))
        prompt = send.get('prompt')
        if (send.get('accepted') is True and isinstance(prompt, dict)
                and prompt.get('provider') != 'old-host'
                and prompt.get('processIncarnation') == current.incarnation):
            return 'submitted'
        return 'human'

    def takeover_source(self, record, *, check_quota=True):
        from ..quota.accounts import load_accounts
        from ..quota.forecast import load_quota_rules

        spec = record['spec']
        reader = self.reader(spec['runtime'])
        run = run_record(reader, spec['run'])
        handle = run.get('coordinator_handle')
        replay = record.get('phase') == 'transfer_pending'
        if handle != spec['handle'] and not (replay and handle == record.get('replacement')):
            raise CoordinationError('run_binding_conflict')
        registry = registry_record(self.config.directory, spec['registry'], reader)
        old = _predecessor_binding(spec)
        new = record.get('replacement_binding')
        side = _registry_side(record, registry, old, new)
        if side != 'predecessor' and not (replay and handle == record['replacement'] and side == 'replacement'):
            raise CoordinationError('registry_binding_conflict')
        if replay or not check_quota:
            return 'verified'
        accounts = [account for account in load_accounts(self.account_path)
                    if account.agent == 'claude' and account.tracked]
        if (len(accounts) != 1 or accounts[0].id != spec['account']
                or not self._matches_system_claude_config(Path(spec['config']))):
            raise PlanError('claude_account_unverified')
        return _system_quota(accounts, reader, format_utc(), load_quota_rules().age_minutes('orca'))

    def read_predecessor(self, spec, *, after, strict):
        from ..handoff.cli import format_continue
        from ..handoff.engine import DistillationEngine
        from ..sessions.relocation import project_dir

        root = Path(spec['config'])
        project = project_dir(root, Path(spec['worktree']))
        transcript = project / (str(UUID(spec['session'])) + '.jsonl')
        if not transcript.is_file() or any(p.is_symlink() for p in (root, root / 'projects', project, transcript)):
            raise PlanError('predecessor_history_unavailable')
        if after is None:
            try:
                return self._read_ao(transcript)
            except (CommandError, OSError, PlanError, ValueError, KeyError, TypeError):
                pass
        try:
            result = DistillationEngine().read_dialogue(transcript, provider='claude', after=after)
        except ValueError as error:
            if str(error) == 'handoff_anchor_unverified':
                raise PlanError('handoff_anchor_unverified') from None
            raise
        if strict and after is None:
            raise PlanError('handoff_anchor_unverified')
        return format_continue(result), 'adapter_after_anchor' if after is not None else 'adapter_current_segment'

    def _read_ao(self, transcript):
        import sys

        program = self.home / '.agents/skills/orca-a2a-comm/scripts/ao-session-read.py'
        metadata = program.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
            raise PlanError('ao_reader_unavailable')
        command = [sys.executable, str(program)]
        args = ['--transcript', str(transcript), '--view', 'full']
        meta = _object(json.loads(self.runner([*command, 'inspect', *args], timeout=8)))
        total = meta.get('selected_characters')
        if meta.get('result') != 'SELECTED' or type(total) is not int or not 0 <= total <= 2_000_000:
            raise PlanError('ao_reader_unavailable')
        text, start = [], 0
        while start < total:
            page = _object(json.loads(self.runner([
                *command, 'read', *args, '--sha256', meta['sha256'], '--leaf', meta['leaf_uuid'],
                '--selection-id', meta['selection_id'], '--cursor', str(start), '--chars', '12000',
            ], timeout=8)))
            end = page.get('end')
            value = page.get('text')
            if (page.get('result') != 'PAGE' or page.get('selection_id') != meta['selection_id']
                    or page.get('sha256') != meta['sha256'] or page.get('start') != start
                    or page.get('total') != total or type(end) is not int or not start < end <= total
                    or not isinstance(value, str) or len(value) != end - start):
                raise PlanError('ao_reader_unavailable')
            text.append(value)
            start = end
        coverage = 'ao_branch_reader' if meta.get('selection_complete') is True else 'ao_branch_reader_partial'
        return ''.join(text), coverage

    def transfer_run(self, record, *, persist, authorize):
        spec = record['spec']
        reader = self.reader(spec['runtime'])
        row, endpoint = self._takeover_endpoint(reader, record)
        old = _predecessor_binding(spec)
        current = registry_record(self.config.directory, spec['registry'], reader)
        previous_host = (current.get('binding_diagnostics') or {}).get('executionHostId')
        new = registry_binding(reader, row, endpoint, previous_host=previous_host)
        if record.get('replacement_binding', new) != new:
            raise CoordinationError('registry_binding_conflict')
        registry_side = _registry_side(record, current, old, new)
        if registry_side == 'third_party':
            raise CoordinationError('registry_binding_conflict')
        run = run_record(reader, spec['run'])
        old_handle, new_handle = spec['handle'], endpoint.handle
        owner = run.get('coordinator_handle')
        if owner == old_handle:
            if registry_side != 'predecessor':
                raise CoordinationError('registry_binding_conflict')
            if record.get('before_generation', run['consumer_generation']) != run['consumer_generation']:
                raise CoordinationError('run_binding_conflict')
        elif (owner != new_handle or record.get('before_generation') is None
              or run['consumer_generation'] <= record['before_generation']):
            raise CoordinationError('run_binding_conflict')
        baseline = record.get('before_generation', run['consumer_generation'])

        def claim_transfer():
            authorize()
            record.update(phase='transfer_pending', replacement_binding=new, before_generation=baseline)
            persist(record)

        bind_run(reader, spec['run'], old_handle, new_handle, _transfer_request(record, 'takeover'),
                 previous_generation=baseline, before_write=claim_transfer)
        authorize()
        bind_registry(self.config.directory, spec['registry'], reader, old, new, endpoint.agent,
                      role='rootorc', original_brand=spec.get('brand') or 'claude')
        after = run_record(reader, spec['run'])
        if after.get('coordinator_handle') != new_handle or after['consumer_generation'] <= record['before_generation']:
            raise CoordinationError('run_binding_unverified')

    def transfer_facts(self, record, *, reader=None):
        spec = record['spec']
        reader = reader or self.reader(spec['runtime'])
        facts = {'run_coordinator': None, 'run_generation': None, 'run_side': 'unavailable',
                 'registry_side': 'unavailable', 'registry_matches_old': False, 'registry_matches_new': False}
        try:
            run = run_record(reader, spec['run'])
        except _TRANSFER_ERRORS:
            pass
        else:
            handle = run.get('coordinator_handle')
            side = 'predecessor' if handle == spec['handle'] else (
                'replacement' if handle == record['replacement'] else 'third_party')
            facts.update(run_coordinator=handle, run_generation=run['consumer_generation'], run_side=side)
        try:
            registry = registry_record(self.config.directory, spec['registry'], reader)
        except _TRANSFER_ERRORS:
            pass
        else:
            old = _predecessor_binding(spec)
            new = record.get('replacement_binding') or dict(
                old, terminalHandle=record['replacement'], incarnationId=record['backup_incarnation'])
            side = _registry_side(record, registry, old, new)
            facts.update(registry_side=side, registry_matches_old=side == 'predecessor',
                         registry_matches_new=side == 'replacement')
        generation = facts['run_generation']
        baseline = record.get('before_generation')
        conflict = (
            'third_party' in (facts['run_side'], facts['registry_side'])
            or facts['run_side'] == 'replacement' and (baseline is None or generation <= baseline)
            or facts['run_side'] == 'predecessor' and facts['registry_side'] == 'replacement'
        )
        facts.update(conflict=conflict, next_operator='rootorc_or_human' if (
            conflict or 'unavailable' in (facts['run_side'], facts['registry_side'])
        ) else 'backup')
        return facts

    def rollback_run(self, record, *, persist):
        spec = record['spec']
        reader = self.reader(spec['runtime'])
        _, original = self.endpoint(reader, spec['handle'])
        if (original.incarnation != spec['incarnation'] or original.workspace != spec['workspace']
                or not original.path or Path(original.path).resolve(strict=True) != Path(spec['worktree'])):
            raise CoordinationError('predecessor_unverified')
        facts = self.transfer_facts(record, reader=reader)
        if facts['conflict'] or not facts['registry_matches_old']:
            raise CoordinationError('transfer_recovery_conflict')
        if facts['run_side'] == 'replacement':
            generation = facts['run_generation']
            prior = record.setdefault('rollback_generation', generation)
            if generation != prior:
                raise CoordinationError('run_binding_conflict')
            persist(record)
            bind_run(reader, spec['run'], record['replacement'], spec['handle'],
                     _transfer_request(record, 'restore'), previous_generation=prior)
            facts = self.transfer_facts(record, reader=reader)
        if (facts['run_side'] != 'predecessor' or not facts['registry_matches_old']
                or 'rollback_generation' not in record
                or facts['run_generation'] <= record['rollback_generation']):
            raise CoordinationError('transfer_recovery_unverified')
        return facts


def _predecessor_binding(spec):
    return {'runtimeId': spec['runtime'], 'terminalHandle': spec['handle'],
            'incarnationId': spec['incarnation'], 'worktreeId': spec['workspace'],
            'worktreePath': spec.get('registry_worktree', spec['worktree'])}


def _resolved_path(path):
    try:
        return Path(path).resolve(strict=True) if path else None
    except (OSError, RuntimeError, ValueError):
        return None


def _replacement_brand(record):
    return record.get('replacement_brand') or (record.get('route') or {}).get('agent')


def _require_bound_replacement(record, caller):
    if caller.handle != record.get('replacement'):
        raise PlanError('replacement_required')
    if caller.incarnation != record.get('backup_incarnation') or caller.agent != _replacement_brand(record):
        raise PlanError('replacement_unverified')


def _manual_takeover(record):
    return record.get('manual_takeover') or record['spec'].get('mode') == 'direct'


def _registry_side(record, current, old, new):
    if current.get('role') == 'rootorc':
        if current.get('brand') == (record['spec'].get('brand') or 'claude') and registry_matches(current, old):
            return 'predecessor'
        if new and current.get('brand') == _replacement_brand(record) and registry_matches(current, new):
            return 'replacement'
    return 'third_party'


def _transfer_request(record, step):
    return str(uuid5(NAMESPACE_OID, f"opena2a:{step}:{record['id']}"))


def backup_title(plan_id):
    return 'opena2a-backup-' + plan_id[:16]


def start_backup(store, plan_id, host, route):
    with store.locked(plan_id) as record:
        if record['phase'] != 'planned':
            return record['phase']
        store.require(record)
        if route not in record['spec']['routes']:
            raise PlanError('plan_changed')
        if not _route_approved(record, route):
            raise PlanError('route_not_approved')
        millis = int(utc_now(store.clock()).timestamp() * 1000)
        operation_id = f'{millis:013d}-{plan_id}'
        prepared = host.prepare_launch(record['spec'], plan_id, route, operation_id)
        store.require(record)
        record.update(route=route, phase='launch_pending', launch_operation=operation_id)
        record.pop('last_review', None)
        store.save(record)
        record.update(host.launch_backup(record['spec'], plan_id, prepared), phase='launched')
        store.save(record)
        return 'launched'


def _recover_launch(store, plan_id, host):
    with store.locked(plan_id) as record:
        if record['phase'] != 'launch_pending':
            return record
        store.require(record)
        spec, route = record['spec'], record['route']
        if route['agent'] == 'codex':
            prepared = host.prepare_launch(spec, plan_id, route, record['launch_operation'])
            store.require(record)
            replacement = host.launch_backup(spec, plan_id, prepared)
        else:
            replacement = host.find_backup(spec, plan_id)
        if replacement:
            record.update(replacement, phase='launched')
            store.save(record)
        return record


def _active_plan(record, now):
    return (not record['revoked'] and record['phase'] not in ('taken_over', 'closed', 'conflict')
            and not _manual_takeover(record) and utc_now(now) < utc_now(record['expires_at']))


def _source_key(secret, spec):
    return _key(secret, spec['runtime'], 'terminal', spec['handle'], spec['incarnation'])


def open_backup_events(conn, secret, spec):
    if conn.execute('PRAGMA user_version').fetchone()[0] < 11:
        return []
    source = _source_key(secret, spec)
    runtime = _key(secret, spec['runtime'], 'runtime')
    codes = set()
    for row in conn.execute("""
        SELECT e.code, e.scope_key, h.session_ref FROM daemon_events AS e
        LEFT JOIN daemon_session_health AS h ON e.scope_key = h.scope_key
        WHERE e.scope = 'session' AND e.code IN (?, ?, ?, ?)
            AND e.closed_at IS NULL AND e.resolved_at IS NULL
            AND (e.scope_key = ? OR h.runtime_key = ?)
    """, (*_BACKUP_EVENTS, source, runtime)):
        if row['scope_key'] == source:
            codes.add(row['code'])
            continue
        ref = _stored_session_ref(row)
        dispatch = ref.get('dispatch_id')
        if (dispatch and spec.get('run') and ref.get('terminal_handle') == spec['handle']
                and row['scope_key'] == _key(secret, spec['runtime'], 'dispatch', spec['run'],
                                             dispatch, spec['incarnation'])):
            codes.add(row['code'])
    return sorted(codes)


def _review_code(error):
    code = getattr(error, 'code', None) if isinstance(error, _REVIEW_ERRORS) else None
    if isinstance(code, str) and BACKUP_REVIEW_CODE.fullmatch(code):
        return code
    name = re.sub(r'([A-Z])([A-Z][a-z])', r'\1_\2', type(error).__name__)
    return re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', name).lower()


def _backup_event(conn, snapshot, session_key, handle, code, evidence, now, condition):
    with conn:
        if condition:
            _open(conn, code, 'session', session_key, evidence, now, runtime=snapshot.scope,
                  agent='claude', session_ref=json.dumps({'terminal_handle': handle}))
        else:
            _close(conn, 'session', session_key, code, now, 'backup_state_changed')


def poll_backups(conn, *, root, snapshot, rows, quota_rules, now, runner):
    store = OperationPlans(Path(root) / 'rootorc-backup')
    records = tuple(store.records())
    if not records or not snapshot.registry_config or not snapshot.runtime_id:
        return
    try:
        _poll_backup_plans(conn, store, records, snapshot, rows, quota_rules, now, runner)
    finally:
        emit_takeover_events(conn, store.records(), snapshot, now)


def _poll_backup_plans(conn, store, records, snapshot, rows, quota_rules, now, runner):
    configured = snapshot.registry_config
    if not snapshot.scope or configured.environment != 'local' or not configured.directory:
        return
    local = [record for record in records if record['spec']['runtime'] == snapshot.runtime_id]
    active = [record for record in local if _active_plan(record, now)]
    live_keys = {_source_key(configured.secret, record['spec']) for record in active}
    for record in local:
        spec = record['spec']
        key = _source_key(configured.secret, spec)
        if key not in live_keys:
            for code in _BACKUP_EVENTS:
                _backup_event(conn, snapshot, key, spec['handle'], code, '', now, False)
    if not snapshot.routing_ready or not active:
        return
    try:
        accounts = load_accounts()
    except AccountError:
        accounts = []
    claude_accounts = [account for account in accounts if account.agent == 'claude' and account.tracked]
    for record in active:
        spec, plan_id = record['spec'], record['id']
        owner = _key(configured.secret, 'recipient', *spec['registry'])
        session = next((item for item in snapshot.sessions if item.owner == owner
                        and item.session_ref.get('terminal_handle') == spec['handle']
                        and item.agent in ('claude', None)), None)
        if session is None:
            _backup_event(conn, snapshot, _source_key(configured.secret, spec), spec['handle'], READY, '', now, False)
            continue

        def event(code, evidence, condition):
            _backup_event(conn, snapshot, session.key, spec['handle'], code, evidence, now, condition)

        def review(reason):
            event(REVIEW, f'backup_needs_review:{reason}', True)
            if not pending_threshold:
                return
            try:
                with store.locked(plan_id) as current:
                    store.require(current)
                    if current['phase'] != 'planned':
                        return
                    previous = current.get('last_review') or {}
                    if previous.get('code') != reason or previous.get('at', '')[:10] != now[:10]:
                        current['last_review'] = {'code': reason, 'at': now}
                        store.save(current)
            except (LockBusy, PlanError, OSError):
                pass

        attributed = len(claude_accounts) == 1 and claude_accounts[0].id == spec['account']
        state = quota_threshold(rows, spec['account'], now, quota_rules.age_minutes('orca')) if attributed else 'unverified'
        event(STALE, 'claude_quota_unusable' if attributed else 'claude_quota_unattributed',
              state in ('stale', 'unverified'))
        pending_threshold = state in ('threshold', 'exhausted') and record['phase'] == 'planned'
        if not pending_threshold or not record['approval']:
            event(THRESHOLD, 'claude_threshold', pending_threshold)
        if not record['approval']:
            continue
        if not pending_threshold and record['phase'] not in ('launch_pending', 'launched', 'handoff_ready'):
            continue
        host = None
        threshold_verified = False
        try:
            host = RootorcHost(runner=runner)
            host.runtime = snapshot.runtime_id
            host.config = replace(host.config, directory=configured.directory, runtime_id=snapshot.runtime_id)
            if pending_threshold:
                with private_lock(store.root / 'allocation.lock', blocking=False):
                    current = store.read(plan_id)
                    if current['phase'] != 'planned' or not _active_plan(current, now):
                        continue
                    store.require(current)
                    if current['spec'] != spec:
                        raise PlanError('plan_changed')
                    live = host.verify_claude(spec, claude_accounts, now, quota_rules.age_minutes('orca'))
                    if live not in ('threshold', 'exhausted'):
                        event(STALE, 'claude_quota_unusable', live == 'stale')
                        event(THRESHOLD, '', False)
                        event(REVIEW, '', False)
                        continue
                    event(THRESHOLD, 'claude_threshold', True)
                    threshold_verified = True
                    if live == 'exhausted':
                        with store.locked(plan_id) as updated:
                            store.require(updated)
                            if not updated.get('takeover_due'):
                                updated['takeover_due'] = True
                                store.save(updated)
                    # Rebuild from the current labels and account configuration, preserving the
                    # approved candidate order. A paused route can fall through to an approved one.
                    current_accounts = load_accounts(host.account_path)
                    available = catalog_routes(conn, current_accounts, now)
                    route = select_route(conn, current, tuple(store.records()), rows, current_accounts,
                                         quota_rules, now, eligible_routes=available)
                    if route is None:
                        review('no_eligible_route')
                    else:
                        start_backup(store, plan_id, host, route)
                        event(THRESHOLD, '', False)
                        event(REVIEW, '', False)
                continue
            if record['phase'] == 'launch_pending':
                record = _recover_launch(store, plan_id, host)
                if record['phase'] == 'launch_pending':
                    if state == 'exhausted':
                        notify_backup(store, plan_id, host)
                    review('backup_launch_unknown')
                    continue
            endpoint = host.ready_backup(record)
            with store.locked(plan_id) as updated:
                store.require(updated)
                if not _active_plan(updated, now):
                    continue
                if updated['phase'] == 'launched':
                    updated.update(phase='handoff_ready', backup_incarnation=endpoint.incarnation)
                    store.save(updated)
                record = updated
            event(READY, 'backup_handoff_ready', record['phase'] == 'handoff_ready')
            event(REVIEW, '', False)
            if state == 'exhausted' and not record.get('activation_notice'):
                notify_backup(store, plan_id, host)
        except LockBusy:
            continue
        except (*_REVIEW_ERRORS, OSError, ValueError, KeyError, TypeError) as error:
            if pending_threshold and not threshold_verified:
                event(THRESHOLD, '', False)
            review(_review_code(error))
            if not pending_threshold:
                event(READY, 'backup_handoff_ready', False)
                if state == 'exhausted' and host is not None:
                    try:
                        notify_backup(store, plan_id, host)
                    except (LockBusy, PlanError, RelocateError, CoordinationError, CommandError, OSError):
                        pass


def notify_backup(store, plan_id, host):
    with store.locked(plan_id) as record:
        store.require(record)
        if (record['phase'] not in ('launch_pending', 'launched', 'handoff_ready') or record.get('activation_notice')
                or _manual_takeover(record)):
            return
        if host.takeover_source(record) != 'exhausted':
            return
        store.require(record)
        record['takeover_due'] = True
        if record['phase'] != 'handoff_ready':
            store.save(record)
            return
        # A lost or blocked prompt has no safe re-send path.
        record['activation_notice'] = 'claimed'
        store.save(record)
        try:
            record['activation_notice'] = host.wake_backup(record, approve=lambda: store.require(record))
        except (PlanError, RelocateError, CommandError, CoordinationError, SwitchError, OSError):
            record['activation_notice'] = 'human'
        store.save(record)


def _private_text(path, *, limit=16 * 1024 * 1024, exact_mode=False):
    path = Path(path)
    parent = path.parent.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077
            or exact_mode and stat.S_IMODE(parent.st_mode) != 0o700):
        raise PlanError('handoff_file_unverified')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as source:
        meta = os.fstat(source.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077
                or meta.st_size > limit or exact_mode and stat.S_IMODE(meta.st_mode) != 0o600):
            raise PlanError('handoff_file_unverified')
        raw = source.read(limit + 1)
        if len(raw) > limit:
            raise PlanError('handoff_file_unverified')
        return raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')


def _handoff_envelope(data):
    if (not isinstance(data, dict) or data.get('protocol') != 'A2A-Handoff-v1'
            or not isinstance(data.get('summary'), str) or not data['summary'].strip()):
        raise PlanError('handoff_envelope_invalid')
    return data


def _attached_handoff(path):
    try:
        text = _private_text(path, limit=1024 * 1024, exact_mode=True)
    except OSError:
        raise PlanError('handoff_file_unverified') from None
    except UnicodeError:
        raise PlanError('handoff_envelope_invalid') from None
    if not text.strip():
        raise PlanError('handoff_envelope_invalid')
    if text.lstrip().startswith('{'):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return text
        except RecursionError:
            raise PlanError('handoff_envelope_invalid') from None
        _handoff_envelope(data)
    return text


def record_handoff(store, plan_id, host, *, pid, envelope=None, anchor=None):
    if envelope is None and not anchor:
        raise PlanError('handoff_input_required')
    with store.locked(plan_id) as record:
        store.require(record)
        if record['phase'] not in ('planned', 'launched', 'handoff_ready') or 'packet' in record:
            raise PlanError('handoff_already_prepared')
        spec = record['spec']
        caller = host.terminal(pid, spec['runtime'])
        if not caller or list(caller[:2]) != [spec['handle'], spec['incarnation']]:
            raise PlanError('predecessor_required')
        if envelope is not None:
            try:
                data = json.loads(_private_text(envelope, limit=1024 * 1024))
            except (json.JSONDecodeError, UnicodeError, RecursionError):
                raise PlanError('handoff_envelope_invalid') from None
            record['handoff'] = _handoff_envelope(data)
        if anchor:
            host.read_predecessor(spec, after=anchor, strict=True)
            record['checkpoint'] = anchor
        store.save(record)
        return 'handoff_recorded'


def _takeover_approval(store, caller, *, human, asked_at):
    if not human:
        return None
    now = utc_now(store.clock())
    try:
        if (asked_at and re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)', asked_at)
                and utc_now(asked_at) <= now):
            return dict(by='human', at=format_utc(now), asked_at=asked_at,
                        endpoint=[caller.handle, caller.incarnation])
    except (ValueError, OverflowError):
        pass
    raise PlanError('human_confirmation_required')


def _claim_replacement(record, caller):
    if record['phase'] == 'transfer_pending':
        return
    if (record.get('replacement') != caller.handle or record.get('launch_incarnation') != caller.incarnation
            or (record.get('route') or {}).get('agent') != caller.agent):
        record['manual_takeover'] = True
    if 'delivered' in record and 'delivered_to' not in record:
        record['delivered_to'] = [record.get('replacement'), record.get('backup_incarnation')]
    record.update(replacement=caller.handle, backup_incarnation=caller.incarnation,
                  replacement_brand=caller.agent, phase='handoff_ready')


def _delivered_to(record, caller):
    delivered_to = record.get('delivered_to', [record.get('replacement'), record.get('backup_incarnation')])
    return record.get('delivered', 0) if delivered_to == [caller.handle, caller.incarnation] else 0


def _takeover_available(host, record, approval):
    check_quota = approval is None and record['spec'].get('mode') != 'direct'
    return host.takeover_source(record, check_quota=check_quota) in ('exhausted', 'verified')


def prepare_takeover(store, plan_id, host, *, pid, handoff_file=None, human=False, asked_at=None):
    from hashlib import sha256
    from ..daemon.delivery import atomic_private_text

    with store.locked(plan_id) as record:
        store.require(record)
        if record['phase'] not in (*_TAKEOVER_READY, 'transfer_pending') or record['spec'].get('mode') == 'direct':
            raise PlanError('backup_not_ready')
        caller = host.takeover_caller(record, pid)
        approval = _takeover_approval(store, caller, human=human, asked_at=asked_at)
        same_caller = (record.get('replacement'), record.get('backup_incarnation')) == (
            caller.handle, caller.incarnation)
        if ('packet' not in record or not same_caller or approval) and not _takeover_available(host, record, approval):
            raise PlanError('claude_limit_unverified')
        _claim_replacement(record, caller)
        if approval:
            record['takeover_approval'] = approval
        if 'packet' in record:
            store.save(record)
            return dict(record['packet'], code='handoff_prepared')
        spec = record['spec']
        checkpoint = record.get('checkpoint')
        recorded = record.get('handoff')
        attached = handoff_file is not None and not recorded
        handoff = json.dumps(recorded, ensure_ascii=False) if recorded else ''
        if attached:
            handoff = _attached_handoff(handoff_file)
        missing = not attached and (not recorded or not checkpoint)
        try:
            dialogue, coverage = host.read_predecessor(spec, after=checkpoint, strict=bool(checkpoint))
        except (PlanError, OSError, ValueError):
            missing = True
            try:
                dialogue, coverage = host.read_predecessor(spec, after=None, strict=False)
            except (PlanError, OSError, ValueError):
                dialogue, coverage = '', 'history_unavailable'
        packet = '\n\n'.join(item for item in (handoff, dialogue) if item)
        target = store.root / (plan_id + '.dialogue')
        atomic_private_text(target, packet)
        record.update(handoff_missing=missing, packet={'digest': sha256(packet.encode()).hexdigest(),
                                                       'characters': len(packet), 'coverage': coverage,
                                                       'handoff_missing': missing}, delivered=0,
                      delivered_to=[caller.handle, caller.incarnation])
        if attached:
            record['packet']['handoff_source'] = 'attached_file'
        store.save(record)
        return dict(record['packet'], code='handoff_prepared')


def read_takeover(store, plan_id, host, *, pid, digest, offset, limit):
    from hashlib import sha256

    if not 1 <= limit <= 12000 or offset < 0:
        raise PlanError('handoff_cursor_invalid')
    with store.locked(plan_id) as record:
        store.require(record)
        caller = host.takeover_caller(record, pid)
        packet = record.get('packet')
        if packet is None or packet['digest'] != digest:
            raise PlanError('handoff_digest_changed')
        body = _private_text(store.root / (plan_id + '.dialogue'))
        if sha256(body.encode()).hexdigest() != digest or packet['characters'] != len(body):
            raise PlanError('handoff_digest_changed')
        delivered = _delivered_to(record, caller)
        if offset > delivered or offset > len(body):
            raise PlanError('handoff_cursor_invalid')
        end = min(offset + limit, len(body))
        record.update(delivered=max(delivered, end), delivered_to=[caller.handle, caller.incarnation])
        store.save(record)
        return {'text': body[offset:end], 'next_offset': end, 'characters': len(body), 'digest': digest}


def _transfer_error_code(error):
    if isinstance(error, CommandError):
        return error.code
    if isinstance(error, (PlanError, RelocateError, CoordinationError, SwitchError, LockBusy)):
        return str(error)
    return 'transfer_unavailable'


def _save_transfer_failure(store, record, host, error):
    code = _transfer_error_code(error)
    try:
        facts = host.transfer_facts(record)
    except _TRANSFER_ERRORS:
        facts = {'run_side': 'unavailable', 'registry_side': 'unavailable', 'next_operator': 'rootorc_or_human'}
    if facts.get('conflict') or code in ('registry_binding_conflict', 'run_binding_conflict',
                                         'transfer_recovery_conflict'):
        facts.update(conflict=True, next_operator='rootorc_or_human')
        record['phase'] = 'conflict'
    record['transfer_recovery'] = dict(facts, last_error=code)
    store.save(record)


def transfer_status(record):
    facts = record.get('transfer_recovery')
    if not facts:
        return None
    return {key: facts.get(key) for key in (
        'run_side', 'run_generation', 'registry_side', 'registry_matches_old',
        'registry_matches_new', 'conflict', 'last_error', 'next_operator',
    )}


def _commit_transfer(store, record, host):
    with ExitStack() as locks:
        superseded = []
        if record['spec'].get('mode') == 'direct':
            for other in store.records():
                if other['id'] == record['id'] or other['spec']['registry'] != record['spec']['registry']:
                    continue
                if other['phase'] == 'transfer_pending':
                    raise PlanError('transfer_recovery_required')
                if other['phase'] in _SUPERSEDED and not other['revoked']:
                    current = locks.enter_context(store.locked(other['id']))
                    if current['phase'] in _SUPERSEDED and not current['revoked']:
                        superseded.append(current)
        try:
            host.transfer_run(record, persist=store.save, authorize=lambda: store.require(record))
            for other in superseded:
                other.update(phase='closed', superseded_by=record['id'])
                store.save(other)
        except _TRANSFER_ERRORS as error:
            _save_transfer_failure(store, record, host, error)
            raise
        record['phase'] = 'taken_over'
        record.pop('transfer_recovery', None)
        store.save(record)
        return 'taken_over'


def _take_over(store, record, host, *, pid, direct=False, human=False, asked_at=None, handoff_file=None):
    phase = record['phase']
    if phase == 'taken_over':
        caller = host.takeover_caller(record, pid)
        _takeover_approval(store, caller, human=human, asked_at=asked_at)
        return 'taken_over'
    store.require(record)
    if phase not in (*_TAKEOVER_READY, 'transfer_pending'):
        raise PlanError('backup_not_ready')
    caller = host.takeover_caller(record, pid)
    approval = _takeover_approval(store, caller, human=human, asked_at=asked_at)
    if record.get('rollback_generation') is not None:
        raise PlanError('transfer_rollback_pending')
    if phase != 'transfer_pending' and record['spec'].get('mode') != 'direct':
        packet = record.get('packet')
        read_all = packet is not None and _delivered_to(record, caller) == packet['characters']
        if direct and handoff_file is not None:
            _attached_handoff(handoff_file)
        independent_handoff = handoff_file is not None or (packet or {}).get('handoff_source') == 'attached_file'
        if not (read_all or direct and (approval or independent_handoff)):
            raise PlanError('handoff_read_required')
    _claim_replacement(record, caller)
    try:
        available = _takeover_available(host, record, approval)
    except _TRANSFER_ERRORS as error:
        _save_transfer_failure(store, record, host, error)
        raise
    if not available:
        raise PlanError('claude_limit_unverified')
    if approval:
        record['takeover_approval'] = approval
    return _commit_transfer(store, record, host)


def take_over(store, plan_id, host, *, pid, direct=False, human=False, asked_at=None, handoff_file=None):
    store._private_root()
    with private_lock(store.root / 'allocation.lock', blocking=False), store.locked(plan_id) as record:
        return _take_over(store, record, host, pid=pid, direct=direct, human=human, asked_at=asked_at,
                          handoff_file=handoff_file)


def take_over_agent(store, name, host, *, pid, human=False, asked_at=None, dry_run=False):
    if not dry_run:
        store._private_root()
    lock = nullcontext() if dry_run else private_lock(store.root / 'allocation.lock', blocking=False)
    with lock:
        spec, caller = host.direct_takeover_source(pid, name)
        view = dict(agent=spec['registry'], run=spec['run'])
        approval = _takeover_approval(store, caller, human=human, asked_at=asked_at)
        records = [record for record in store.records() if record['spec']['registry'] == spec['registry']]
        if spec['handle'] == caller.handle:
            matching = [record for record in records if record['spec'].get('mode') == 'direct'
                        and record['spec']['runtime'] == spec['runtime'] and record['spec']['run'] == spec['run']
                        and record.get('replacement') == caller.handle
                        and record.get('backup_incarnation') == caller.incarnation
                        and record['phase'] in ('taken_over', 'transfer_pending')]
            if matching:
                record = max(matching, key=lambda item: item['created_at'])
                view['plan_id'] = record['id']
                if record['phase'] == 'transfer_pending' and not dry_run:
                    return _resume_direct_takeover(store, record['id'], host, pid, view)
            return dict(view, code='taken_over')
        if approval is None:
            operator = host.operator(pid, spec['runtime'])
            if not operator or tuple(operator[1:3]) != (caller.handle, caller.incarnation):
                raise PlanError('human_confirmation_required')
            approval = dict(by='rootorc', endpoint=list(operator[1:3]), at=format_utc(store.clock()), asked_at=None)
        if dry_run:
            return dict(view, code='preview', from_handle=spec['handle'], to_handle=caller.handle)
        if any(record['phase'] == 'transfer_pending' for record in records):
            raise PlanError('transfer_recovery_required')
        plan_id = store.create(spec, initial=dict(
            approval=approval, phase='handoff_ready', replacement=caller.handle,
            backup_incarnation=caller.incarnation, replacement_brand=caller.agent))
        return _resume_direct_takeover(store, plan_id, host, pid, view)


def _resume_direct_takeover(store, plan_id, host, pid, view):
    with store.locked(plan_id) as record:
        try:
            code = _take_over(store, record, host, pid=pid)
        except _TRANSFER_ERRORS as error:
            code = _transfer_error_code(error)
            if record['phase'] in ('transfer_pending', 'conflict'):
                return dict(view, code=record['phase'], error=code, recovery=transfer_status(record), plan_id=plan_id)
            return dict(view, code=code, plan_id=plan_id)
        return dict(view, code=code, plan_id=plan_id)


def reconcile_takeover(store, plan_id, host, *, pid, rollback=False):
    """Read back both bindings, or undo only an approved half-transfer of the Run."""
    with store.locked(plan_id) as record:
        store.require(record, recovery=True)
        spec = record['spec']
        caller = host.terminal(pid, spec['runtime'])
        original = caller and tuple(caller[:2]) == (spec['handle'], spec['incarnation'])
        if rollback and not original:
            raise PlanError('predecessor_required')
        if not original and not host.operator(pid, spec['runtime']):
            _require_bound_replacement(record, host.takeover_caller(record, pid))
        if record['phase'] not in ('handoff_ready', 'transfer_pending', 'conflict', 'taken_over', 'closed'):
            raise PlanError('backup_not_ready')
        if rollback:
            if record['phase'] == 'closed':
                return {'code': 'closed', 'recovery': transfer_status(record)}
            if record['phase'] != 'transfer_pending':
                raise PlanError('transfer_recovery_unavailable')
            try:
                facts = host.rollback_run(record, persist=store.save)
            except _TRANSFER_ERRORS as error:
                _save_transfer_failure(store, record, host, error)
                raise
            record['phase'] = 'closed'
            facts.update(next_operator=None, last_error=None)
        else:
            facts = host.transfer_facts(record)
            facts['last_error'] = (record.get('transfer_recovery') or {}).get('last_error')
            if facts['conflict'] and record['phase'] in ('handoff_ready', 'transfer_pending'):
                record['phase'] = 'conflict'
            elif (facts['run_side'] == 'replacement' and facts['registry_matches_old']
                  and (record['revoked'] or utc_now(store.clock()) >= utc_now(record['expires_at']))):
                facts['next_operator'] = 'predecessor'
        record['transfer_recovery'] = facts
        store.save(record)
        return {'code': record['phase'], 'recovery': transfer_status(record)}


def emit_takeover_events(conn, records, snapshot, now):
    if not snapshot.registry_config or not snapshot.runtime_id:
        return
    runtime_key = snapshot.scope or _key(snapshot.registry_config.secret, snapshot.runtime_id, 'runtime')
    for record in records:
        if record['spec']['runtime'] != snapshot.runtime_id:
            continue
        scope_key = _key(snapshot.registry_config.secret, snapshot.runtime_id, 'rootorc-takeover', record['id'])
        with conn:
            if record.get('handoff_missing'):
                _open(conn, 'rootorc_handoff_missing', 'local', scope_key, 'handoff_missing',
                      now, severity='human', runtime=runtime_key)
            if record.get('takeover_due') and record['phase'] not in ('taken_over', 'closed'):
                _open(conn, 'rootorc_takeover_due', 'local', scope_key, 'takeover_due',
                      now, severity='human', runtime=runtime_key)
            else:
                _close(conn, 'local', scope_key, 'rootorc_takeover_due', now, 'backup_state_changed')
            if record['phase'] in ('transfer_pending', 'conflict'):
                _open(conn, 'rootorc_takeover_review', 'local', scope_key, 'takeover_unconfirmed',
                      now, severity='human', runtime=runtime_key)
            else:
                _close(conn, 'local', scope_key, 'rootorc_takeover_review', now, 'backup_state_changed')
        if record['phase'] != 'taken_over' or not snapshot.scope:
            continue
        owner = _key(snapshot.registry_config.secret, 'recipient', *record['spec']['registry'])
        session = next((item for item in snapshot.sessions if item.owner == owner
                        and item.session_ref.get('terminal_handle') == record['replacement']), None)
        if session:
            with conn:
                _open(conn, 'rootorc_takeover_complete', 'session', session.key, 'takeover_verified',
                      now, runtime=snapshot.scope, agent=_replacement_brand(record),
                      session_ref=json.dumps({'terminal_handle': record['replacement']}))
