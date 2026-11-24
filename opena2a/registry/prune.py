"""Preview and apply scoped deletion of native registry records."""

from datetime import UTC, datetime
import json

from ..daemon.orca import _identifier, _object, _rows
from ..runner import CommandError, run_command
from .collect import OrcaCollector
from .schema import UNSET, RegistryError, required_text
from .store import AgentRegistry


def _candidate(record, reason):
    return {
        'agentName': record.agent_name, 'brand': record.brand, 'role': record.role, 'project': record.project,
        'bindingState': record.binding_diagnostics['bindingState'], 'reason': reason,
    }


def _apply(store, scope, selected, skipped, *, single=False):
    backup = None
    removed = []
    if selected:
        stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')
        backup = store.database.with_name(f'{store.database.name}.bak-{stamp}')
        removed = AgentRegistry(store.database).remove_agents(
            scope, selected, expected_records=selected, backup_path=backup)
        if single and not removed:
            raise RegistryError('agent_not_found')

    doctor = store.doctor(scope)
    if not doctor['healthy']:
        raise RegistryError('registry_doctor_failed')
    return {
        'mode': 'apply', 'backupPath': str(backup) if removed else None, 'removed': removed, 'skipped': skipped,
        'applied': True, 'doctor': doctor,
    }


def remove_agent(database, scope, name, *, environment='local', apply=False, force=False,
                 runner=run_command, runtime_id=None):
    store = AgentRegistry(database, read_only=True)
    record = store.get_agent(scope, name)
    if record is None:
        raise RegistryError('agent_not_found')

    if record.role == 'rootorc' and not force:
        diag = record.binding_diagnostics
        if diag.get('surface') != 'terminal':
            raise RegistryError('live_rootorc_remove_requires_force')
        try:
            collector = OrcaCollector(environment, runner=runner, runtime_id=runtime_id)
            handles, tabs = collector.terminal_census()
        except RegistryError:
            raise RegistryError('live_rootorc_remove_requires_force') from None
        if (diag.get('runtimeId') not in (None, collector.runtime_id)
                or diag.get('terminalHandle') in handles or diag.get('tabId') in tabs):
            raise RegistryError('live_rootorc_remove_requires_force')

    if apply:
        return _apply(store, scope, {record.agent_name: record}, [], single=True)
    return {
        'mode': 'dry-run', 'recordCount': 1, 'candidates': [_candidate(record, 'explicit_remove')],
        'skipped': [], 'applied': False,
    }


def _static_reason(record, *, stale_only, retired, prefix_only):
    if retired and record.role == 'retired':
        return 'retired'
    if stale_only and record.binding_diagnostics['bindingState'] in ('stale', 'unavailable'):
        return 'stale_binding'
    if prefix_only:
        return 'prefix_match'
    return None


def _paired_runtime_ids(collector):
    # The saved environment inventory is local CLI configuration, outside the runtime fence.
    reader = collector.reader
    try:
        response = _object(json.loads(reader.run([reader.executable, 'environment', 'list', '--json'])))
        if response.get('ok') is not True:
            return None
        environments = _rows(_object(response.get('result')).get('environments'))
    except (CommandError, ValueError, RecursionError):
        return None
    runtime_ids = set()
    for row in environments:
        if row.get('id') == 'local':
            continue
        runtime = row.get('runtimeId')
        if not _identifier(runtime):
            return None
        runtime_ids.add(runtime)
    return runtime_ids


def prune_registry(database, scope, *, dead=False, stale_only=False, retired=False, prefixes=(),
                   include_old_runtimes=False, environment='local', apply=False, force=False,
                   runner=run_command, runtime_id=None):
    prefixes = tuple(required_text(prefix, 'prefix') for prefix in prefixes)
    if not (dead or stale_only or retired or prefixes):
        raise RegistryError('prune_selector_required')

    store = AgentRegistry(database, read_only=True)
    records = store.list_agents(scope)
    prefix_only = not (dead or stale_only or retired)
    matched = [(record, _static_reason(record, stale_only=stale_only, retired=retired,
                                      prefix_only=prefix_only))
               for record in records if not prefixes or record.agent_name.startswith(prefixes)]
    collector = None
    needs_protection = not force and any(
        reason and reason != 'retired' and record.binding_diagnostics['surface'] == 'terminal'
        for record, reason in matched)
    if dead or needs_protection:
        collector = OrcaCollector(environment, runner=runner, runtime_id=runtime_id)
        live_handles, live_tabs = collector.terminal_census()

    check_old_runtimes = dead and include_old_runtimes
    paired_runtime_ids = UNSET
    candidates, skipped, selected = [], [], {}
    for record, reason in matched:
        if not dead and reason is None:
            continue
        diag = record.binding_diagnostics
        name = record.agent_name
        terminal = diag['surface'] == 'terminal'
        if not terminal and record.role == 'rootorc' and not force:
            skipped.append({'agentName': name, 'reason': 'live_rootorc_protected'})
            continue
        if dead and not terminal and reason is None:
            skipped.append({'agentName': name, 'reason': 'non_terminal_surface'})
            continue
        runtime = diag.get('runtimeId')
        runtime_mismatch = collector is not None and runtime not in (None, collector.runtime_id)
        if collector is not None and terminal and (reason != 'retired' or check_old_runtimes and runtime_mismatch):
            if runtime_mismatch:
                if not (check_old_runtimes and environment == 'local' and record.execution_host_id in ('local', None)):
                    skipped.append({'agentName': name, 'reason': 'recorded_runtime_mismatch'})
                    continue
                if paired_runtime_ids is UNSET:
                    paired_runtime_ids = _paired_runtime_ids(collector)
                if paired_runtime_ids is None or runtime in paired_runtime_ids:
                    skipped.append({'agentName': name, 'reason': 'recorded_runtime_mismatch'})
                    continue
                reason = 'old_local_runtime'
            live = diag.get('terminalHandle') in live_handles or diag.get('tabId') in live_tabs
            if live and (runtime_mismatch or not force):
                protection = 'live_rootorc_protected' if record.role == 'rootorc' else 'live_terminal_protected'
                skipped.append({'agentName': name, 'reason': protection})
                continue
            if dead and not live and reason is None:
                reason = 'dead_terminal'
        if reason:
            selected[name] = record
            candidates.append(_candidate(record, reason))

    if apply:
        result = _apply(store, scope, selected, skipped)
        return dict(result, removedCount=len(result['removed']))
    return {
        'mode': 'dry-run', 'recordCount': len(records), 'candidateCount': len(candidates), 'candidates': candidates,
        'skipped': skipped, 'applied': False,
    }
