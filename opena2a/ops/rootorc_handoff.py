"""Schedule a scoped rootorc backup from verified quota and routing facts."""

from dataclasses import replace
from datetime import timedelta
from uuid import NAMESPACE_OID, UUID, uuid5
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
from ..timeutil import format_utc, utc_now
from .agy_switch import SwitchError
from .coordination import CoordinationError, registry_record, run_record
from .operation_plan import OperationPlans, PlanError
from .agy_switch_host import process_chain
from .session_relocate import RelocationHost, RelocateError

_DATA = Path(__file__).resolve().parents[1] / 'data'
_WINDOWS = {'5h': 90, 'weekly': 95}
_CLAUDE_AUTH_OVERRIDES = frozenset({
    b'ANTHROPIC_API_KEY', b'ANTHROPIC_AUTH_TOKEN', b'ANTHROPIC_BASE_URL', b'CLAUDE_CODE_OAUTH_TOKEN',
})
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
    checked_at = format_utc(max(utc_now(now), utc_now()))
    return quota_threshold(rows, accounts[0].id, checked_at, max_age_minutes)


class RootorcHost(RelocationHost):
    def system_claude(self, process, config):
        if config != self.home / '.claude':
            return False
        for entry in (self.proc / str(process.pid) / 'environ').read_bytes().split(b'\0'):
            key, _, value = entry.partition(b'=')
            if key in _CLAUDE_AUTH_OVERRIDES and value:
                return False
        return True

    def prepare_backup(self, handle, account, routes):
        reader = self.reader()
        row, endpoint = self.endpoint(reader, handle)
        process, _, config, sid, _, _ = self.claude(row, endpoint, require_idle=False)
        if not self.system_claude(process, config):
            raise PlanError('claude_account_unverified')
        identity = self.registry_identity(reader, endpoint)
        if identity is None or registry_record(self.config.directory, identity, reader).get('role') != 'rootorc':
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
        process, _, config, sid, _, _ = self.claude(row, endpoint, require_idle=False)
        if (endpoint.incarnation != spec['incarnation'] or list(process.key) != spec['process']
                or sid != spec['session'] or str(config) != spec['config'] or not self.system_claude(process, config)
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
        from ..quota.accounts import load_accounts

        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, handle)
        if (row.get('title') != backup_title(plan_id) or endpoint.workspace != spec['workspace']
                or endpoint.agent != route['agent'] or endpoint.waiting is not False or not endpoint.writable):
            return None
        processes = self.processes()
        name = 'agy' if route['agent'] == 'antigravity' else 'codex'
        foreground = []
        for process in processes.values():
            if process.name != name or process.group != process.foreground:
                continue
            chain = process_chain(process, processes)
            if chain and self._shell_matches(chain[-1], row) and chain[-1].foreground == process.group:
                foreground.append(process)
        if len(foreground) != 1:
            return None
        process = foreground[0]
        proc = self.proc / str(process.pid)
        argv = (proc / 'cmdline').read_bytes().strip(b'\0').split(b'\0')
        model = route['cli_model'].encode()
        if b'--model=' + model not in argv and (b'--model', model) not in zip(argv, argv[1:]):
            return None
        if name == 'agy':
            account = next((item for item in load_accounts(self.account_path) if item.id == route['account']), None)
            actual_home = self.environment(process).get('HOME')
            if (not account or not is_agyw_profile(account.agyw_profile) or not actual_home
                    or Path(actual_home).resolve() != self.home / '.agyw' / 'homes' / account.agyw_profile):
                return None
        errs = set()
        workers = _paged_workers(reader, None, errs)
        if errs or any(worker.get('terminalState') != 'released'
                       and (worker.get('resource') or {}).get('terminalHandle') == handle
                       for worker in workers):
            return None
        return endpoint


    def backup_caller(self, record, pid):
        spec, route = record['spec'], record['route']
        caller = self.terminal(pid, spec['runtime'])
        if not caller or caller[0] != record['replacement']:
            raise PlanError('replacement_required')
        endpoint = self.ready_backup(spec, record['id'], caller[0], route)
        if endpoint is None or endpoint.incarnation != caller[1]:
            raise PlanError('replacement_unverified')
        if record.get('backup_incarnation') != endpoint.incarnation:
            raise PlanError('plan_changed')
        return endpoint

    def takeover_source(self, record):
        from ..quota.accounts import load_accounts
        from ..quota.forecast import load_quota_rules

        spec = record['spec']
        reader = self.reader(spec['runtime'])
        run = run_record(reader, spec['run'])
        handle = run.get('coordinator_handle')
        if handle == record['replacement']:
            return 'replacement'
        if handle != spec['handle']:
            raise PlanError('run_binding_conflict')
        accounts = [account for account in load_accounts(self.account_path)
                    if account.agent == 'claude' and account.tracked]
        if len(accounts) != 1 or accounts[0].id != spec['account'] or Path(spec['config']) != self.home / '.claude':
            raise PlanError('claude_account_unverified')
        return _system_quota(self, accounts, reader, format_utc(), load_quota_rules().max_age_minutes)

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
        result = DistillationEngine().read_dialogue(transcript, provider='claude', after=after)
        if strict and after is None:
            raise PlanError('handoff_anchor_unverified')
        return format_continue(result), 'adapter_after_anchor' if after is not None else 'adapter_current_segment'

    def _read_ao(self, transcript):
        import sys

        program = self.home / '.agents/skills/orca-a2a-comm/scripts/ao-session-read.py'
        if not program.is_file():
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

    def transfer_run(self, record):
        from .coordination import bind_registry, bind_run, registry_binding, registry_matches, registry_record

        spec, handle = record['spec'], record['replacement']
        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, handle)
        if endpoint.incarnation != record['backup_incarnation'] or endpoint.agent != record['route']['agent']:
            raise PlanError('replacement_unverified')
        old = {'runtimeId': spec['runtime'], 'terminalHandle': spec['handle'],
               'incarnationId': spec['incarnation'], 'worktreeId': spec['workspace'],
               'worktreePath': spec['worktree']}
        new = registry_binding(reader, row, endpoint)
        current = registry_record(self.config.directory, spec['registry'], reader)
        if current.get('role') != 'rootorc' or not (registry_matches(current, old) or registry_matches(current, new)):
            raise CoordinationError('registry_binding_conflict')
        bind_run(reader, spec['run'], spec['handle'], handle,
                 str(uuid5(NAMESPACE_OID, 'opena2a:takeover:' + record['id'])))
        bind_registry(self.config.directory, spec['registry'], reader, old, new, endpoint.agent)
        if run_record(reader, spec['run']).get('coordinator_handle') != handle:
            raise CoordinationError('run_binding_unverified')


def backup_title(plan_id):
    return 'opena2a-backup-' + plan_id[:16]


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
    from ..daemon.service import LockBusy, private_lock

    store = OperationPlans(Path(root) / 'rootorc-backup')
    records = tuple(store.records())
    if not records or not snapshot.registry_config:
        return
    emit_takeover_events(conn, records, snapshot, now)
    if not snapshot.routing_ready or not snapshot.scope:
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
                with private_lock(store.root / 'allocation.lock', blocking=False):
                    host = RootorcHost(runner=runner)
                    host.runtime = snapshot.runtime_id
                    host.config = replace(host.config, directory=configured.directory, runtime_id=snapshot.runtime_id)
                    live = host.verify_claude(spec, claude_accounts, now, quota_rules.max_age_minutes)
                    if live == 'stale':
                        event(STALE, 'claude_quota_unusable', True)
                    if live not in ('threshold', 'exhausted'):
                        continue
                    route = select_route(conn, record, tuple(store.records()), rows, accounts, quota_rules, now)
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
                endpoint = (host.ready_backup(spec, record['id'], record['replacement'], record['route'])
                            if record.get('replacement') else None)
                if endpoint is not None:
                    with store.locked(record['id']) as updated:
                        if updated['phase'] == 'launched':
                            updated.update(phase='handoff_ready', backup_incarnation=endpoint.incarnation)
                            store.save(updated)
                    event(READY, 'backup_handoff_ready', True)
                    if state == 'exhausted' and not record.get('activation_notice'):
                        from ..daemon.delivery import OrcaTransport
                        notify_backup(store, record['id'], host, OrcaTransport(snapshot, None, runner=runner))
        except LockBusy:
            continue
        except (PlanError, RelocateError, CoordinationError, CommandError, SwitchError, OSError, QuotaSourceError):
            event(REVIEW, 'backup_needs_review', True)


def notify_backup(store, plan_id, host, transport):
    with store.locked(plan_id) as record:
        store.require(record)
        if record['phase'] != 'handoff_ready' or record.get('activation_notice'):
            return
        endpoint = host.ready_backup(record['spec'], plan_id, record['replacement'], record['route'])
        if endpoint is None or endpoint.incarnation != record['backup_incarnation']:
            return
        if host.takeover_source(record) != 'exhausted':
            return
        request_id = str(uuid5(NAMESPACE_OID, 'opena2a:backup-notice:' + plan_id))
        try:
            sender = transport._sender()
            sent = transport.reader.query(
                'orchestration', 'send', '--type', 'status', '--to', endpoint.handle,
                '--from', sender, '--subject', 'OpenA2A rootorc backup ready to take over',
                '--body', f'Use opena2a rootorc takeover --plan-id {plan_id} --prepare in this terminal.',
                '--retry-request', request_id, '--full',
            )
            message = sent.get('message')
            accepted = isinstance(message, dict) and _identifier(message.get('id'))
        except CommandError:
            accepted = False
        record['activation_notice'] = 'accepted' if accepted else 'human'
        store.save(record)


def _private_text(path, *, limit=16 * 1024 * 1024):
    import os
    import stat

    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding='utf-8') as source:
        meta = os.fstat(source.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077 or meta.st_size > limit:
            raise PlanError('handoff_file_unverified')
        return source.read()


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
            data = json.loads(_private_text(envelope, limit=1024 * 1024))
            if (not isinstance(data, dict) or data.get('protocol') != 'A2A-Handoff-v1'
                    or not isinstance(data.get('summary'), str) or not data['summary'].strip()):
                raise PlanError('handoff_envelope_invalid')
            record['handoff'] = data
        if anchor:
            host.read_predecessor(spec, after=anchor, strict=True)
            record['checkpoint'] = anchor
        store.save(record)
        return 'handoff_recorded'


def prepare_takeover(store, plan_id, host, *, pid):
    from hashlib import sha256
    from ..daemon.delivery import atomic_private_text

    with store.locked(plan_id) as record:
        store.require(record)
        if record['phase'] not in ('handoff_ready', 'transfer_pending'):
            raise PlanError('backup_not_ready')
        host.backup_caller(record, pid)
        if 'packet' in record:
            return dict(record['packet'], code='handoff_prepared')
        if host.takeover_source(record) != 'exhausted':
            raise PlanError('claude_limit_unverified')
        spec = record['spec']
        checkpoint = record.get('checkpoint')
        missing = not record.get('handoff') or not checkpoint
        try:
            dialogue, coverage = host.read_predecessor(spec, after=checkpoint, strict=bool(checkpoint))
        except (PlanError, OSError, ValueError):
            missing = True
            try:
                dialogue, coverage = host.read_predecessor(spec, after=None, strict=False)
            except (PlanError, OSError, ValueError):
                dialogue, coverage = '', 'history_unavailable'
        handoff = json.dumps(record['handoff'], ensure_ascii=False) if record.get('handoff') else ''
        packet = '\n\n'.join(item for item in (handoff, dialogue) if item)
        target = store.root / (plan_id + '.dialogue')
        atomic_private_text(target, packet)
        record.update(handoff_missing=missing, packet={'digest': sha256(packet.encode()).hexdigest(),
                                                       'characters': len(packet), 'coverage': coverage,
                                                       'handoff_missing': missing}, delivered=0)
        store.save(record)
        return dict(record['packet'], code='handoff_prepared')


def read_takeover(store, plan_id, host, *, pid, digest, offset, limit):
    from hashlib import sha256

    if not 1 <= limit <= 12000 or offset < 0:
        raise PlanError('handoff_cursor_invalid')
    with store.locked(plan_id) as record:
        store.require(record)
        host.backup_caller(record, pid)
        packet = record.get('packet')
        if packet is None or packet['digest'] != digest:
            raise PlanError('handoff_digest_changed')
        body = _private_text(store.root / (plan_id + '.dialogue'))
        if sha256(body.encode()).hexdigest() != digest or packet['characters'] != len(body):
            raise PlanError('handoff_digest_changed')
        if offset > record['delivered'] or offset > len(body):
            raise PlanError('handoff_cursor_invalid')
        end = min(offset + limit, len(body))
        record['delivered'] = max(record['delivered'], end)
        store.save(record)
        return {'text': body[offset:end], 'next_offset': end, 'characters': len(body), 'digest': digest}


def take_over(store, plan_id, host, *, pid):
    with store.locked(plan_id) as record:
        if record['phase'] == 'taken_over':
            return 'taken_over'
        store.require(record)
        if record['phase'] not in ('handoff_ready', 'transfer_pending'):
            raise PlanError('backup_not_ready')
        host.backup_caller(record, pid)
        packet = record.get('packet')
        if packet is None or record['delivered'] != packet['characters']:
            raise PlanError('handoff_read_required')
        source = host.takeover_source(record)
        if source != 'exhausted' and not (source == 'replacement' and record['phase'] == 'transfer_pending'):
            raise PlanError('claude_limit_unverified')
        record['phase'] = 'transfer_pending'
        store.save(record)
        host.transfer_run(record)
        record['phase'] = 'taken_over'
        store.save(record)
        return 'taken_over'


def emit_takeover_events(conn, records, snapshot, now):
    for record in records:
        scope_key = _key(snapshot.registry_config.secret, 'rootorc-takeover', record['id'])
        with conn:
            if record.get('handoff_missing'):
                _open(conn, 'rootorc_handoff_missing', 'local', scope_key, 'handoff_missing',
                      now, severity='human')
            if record.get('activation_notice') == 'human' and record['phase'] == 'handoff_ready':
                _open(conn, 'rootorc_takeover_due', 'local', scope_key, 'takeover_mail_unverified',
                      now, severity='human')
            else:
                _close(conn, 'local', scope_key, 'rootorc_takeover_due', now, 'backup_state_changed')
            if record['phase'] == 'transfer_pending':
                _open(conn, 'rootorc_takeover_review', 'local', scope_key, 'takeover_unconfirmed',
                      now, severity='human')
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
                      now, runtime=snapshot.scope)
