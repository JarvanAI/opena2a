"""Compare recorded endpoints with current topology before any repair or refresh."""

from collections import Counter
from datetime import UTC, datetime, timedelta

from ..runner import run_command
from .collect import OrcaCollector, _tab_titles
from .schema import (
    RegistryError, binding_fields, endpoint, normalize_brand, observation_from_mapping, parse_time,
)
from .store import AgentRegistry


_REFRESH = ('project', 'workspace', 'branch', 'tab_title', 'session_id', 'orca_session_id', 'model', 'effort')


def _record_key(record):
    diag = record.binding_diagnostics
    return diag.get('terminalHandle'), diag.get('incarnationId'), record.worktree_id


def _terminal_key(row):
    return row.get('handle'), row.get('incarnationId'), row.get('worktreeId')


def _candidate(record, row, visual_title):
    diag = record.binding_diagnostics
    brand = row.get('agentIdentity')
    matches_brand = (isinstance(brand, str) and brand and brand == brand.strip() and '\0' not in brand
                     and normalize_brand(brand) == record.brand)
    if brand and not matches_brand:
        return False
    names = (record.agent_name, f'{record.brand} {record.agent_name}')
    named = any(isinstance(title, str) and title.strip().casefold() in names
                for title in (visual_title, row.get('title')))
    same_pane = matches_brand and bool(diag.get('tabId') and diag.get('leafId')) and (
        diag['tabId'], diag['leafId']) == (row.get('tabId'), row.get('leafId'))
    return named or same_pane


def _plan(record, collector, topology, omitted_hosts, owners, *, refresh):
    diag = record.binding_diagnostics
    if diag.get('surface') != 'terminal':
        return 'skip', 'chat_topology_unverified', None
    if diag.get('runtimeId') not in (None, collector.runtime_id):
        return 'skip', 'recorded_runtime_mismatch', None
    if record.execution_host_id in omitted_hosts or (record.execution_host_id is None and omitted_hosts):
        return 'skip', 'host_topology_unverified', None

    worktree = topology.get(record.worktree_id)
    terminals = [row for row in worktree[0] if collector.live(row)] if worktree else []
    matches = [row for row in terminals if _terminal_key(row) == _record_key(record)]
    if len(matches) > 1:
        return 'skip', 'terminal_topology_ambiguous', None
    if matches:
        action, reason, selected = ('refresh' if refresh else 'reconfirm'), 'recorded_terminal_live', matches[0]
    elif refresh:
        return 'skip', 'recorded_terminal_not_live', None
    elif record.role == 'rootorc':
        return 'skip', 'rootorc_takeover_required', None
    else:
        titles = _tab_titles(worktree[1]) if worktree else {}
        candidates = [row for row in terminals if _candidate(record, row, titles.get(row.get('tabId')))
                      and not owners.get(_terminal_key(row), set()) - {record.agent_name}]
        if len(candidates) != 1:
            reason = 'multiple_replacement_candidates' if candidates else 'no_live_replacement'
            return 'mark-stale', reason, None
        action, reason, selected = 'switch', 'unique_replacement_in_worktree', candidates[0]

    data = collector.collect_terminal(selected['handle'], topology=worktree)
    if record.role == 'rootorc' and not refresh:
        if endpoint(binding_fields(diag, vars(record))) != endpoint(binding_fields(data['binding_diagnostics'], data)):
            return 'skip', 'rootorc_takeover_required', None
    return action, reason, data


def _reconcile(registry, scope, environment, *, action, apply, agent_name, runner, runtime_id):
    entries = registry.list_agents(scope)
    records = [record for record in entries if agent_name is None or record.agent_name == agent_name.casefold()]
    if agent_name is not None and not records:
        raise RegistryError('agent_not_found')

    collector = OrcaCollector(environment, runner=runner, runtime_id=runtime_id)
    worktrees, omitted_hosts = collector.worktrees()
    if not isinstance(omitted_hosts, list) or any(not isinstance(host, str) for host in omitted_hosts):
        raise RegistryError('orca_topology_invalid')
    known = {row.get('id') for row in worktrees if isinstance(row.get('id'), str)}
    wanted = {record.worktree_id for record in records if record.binding_diagnostics.get('surface') == 'terminal'
              and record.binding_diagnostics.get('runtimeId') in (None, collector.runtime_id)}
    topology = {worktree: collector.terminals(worktree) for worktree in sorted(known & wanted)}
    owners = {}
    for record in entries:
        if (record.binding_diagnostics.get('surface') == 'terminal'
                and record.binding_diagnostics.get('runtimeId') in (None, collector.runtime_id)):
            owners.setdefault(_record_key(record), set()).add(record.agent_name)
    planned = [_plan(record, collector, topology, omitted_hosts, owners, refresh=action == 'refresh')
               for record in records]
    claims = Counter((data['binding_diagnostics']['terminalHandle'],
                      data['binding_diagnostics']['incarnationId'], data['worktree_id'])
                     for _, _, data in planned if data is not None)

    actions = ('refresh', 'skip') if action == 'refresh' else ('reconfirm', 'switch', 'mark-stale', 'skip')
    counts = dict.fromkeys(actions, 0)
    changes = []
    plans = []
    for record, (operation, reason, data) in zip(records, planned):
        if operation == 'switch':
            diag = data['binding_diagnostics']
            if claims[diag['terminalHandle'], diag['incarnationId'], data['worktree_id']] > 1:
                operation, reason, data = 'skip', 'replacement_claim_ambiguous', None
        counts[operation] += 1
        plan = {'agentName': record.agent_name, 'action': operation, 'reason': reason,
                'oldBindingRef': record.binding_ref}
        if data:
            plan['selectedTerminalHandle'] = data['binding_diagnostics']['terminalHandle']
        plans.append(plan)
        if operation != 'skip':
            changes.append((record, plan, data))

    report = {
        'mode': 'audit' if action == 'audit' else 'apply' if apply else 'dry-run',
        'runtimeId': collector.runtime_id, 'recordCount': len(records), 'counts': counts, 'plans': plans,
        'applied': False, 'readBackVerified': False,
    }
    if not apply:
        return report

    writer = AgentRegistry(registry.database)
    writes = []
    for record, plan, data in changes:
        operation = plan['action']
        if operation == 'mark-stale':
            fields = {'binding_diagnostics': dict(record.binding_diagnostics, bindingState='stale',
                                                  staleReason=plan['reason'])}
        elif operation == 'refresh':
            fields = {key: data[key] for key in (*_REFRESH, 'brand') if data[key] is not None}
        elif operation == 'reconfirm':
            fields = {key: value for key, value in data.items() if value is not None}
        else:
            fields = dict(data)
        fields.update(
            agent_name=record.agent_name, brand=fields.get('brand') or record.brand,
            observed_at=max(datetime.now(UTC), parse_time(record.last_observed_at) + timedelta(microseconds=1)),
        )
        observation = observation_from_mapping(scope, fields)
        fresh = writer.compare_and_bind(observation, expected_binding=record, expected_role=record.role,
                                        expected_brand=record.brand, expected_generation=record.binding_generation,
                                        metadata_only=operation == 'refresh')
        writes.append(dict(plan, bindingRef=fresh.binding_ref, bindingGeneration=fresh.binding_generation,
                           readBackVerified=True))

    doctor = AgentRegistry(registry.database, read_only=True).doctor(scope)
    if not doctor['healthy']:
        raise RegistryError('registry_doctor_failed')
    report.update(applied=True, readBackVerified=True, writes=writes, doctor=doctor)
    return report


def audit_registry(registry, scope, environment='local', *, agent_name=None, runner=run_command, runtime_id=None):
    return _reconcile(registry, scope, environment, action='audit', apply=False,
                      agent_name=agent_name, runner=runner, runtime_id=runtime_id)


def recover_registry(database, scope, environment='local', *, apply=False, agent_name=None,
                     runner=run_command, runtime_id=None):
    return _reconcile(AgentRegistry(database, read_only=True), scope, environment, action='recover', apply=apply,
                      agent_name=agent_name, runner=runner, runtime_id=runtime_id)


def refresh_registry(database, scope, environment='local', *, apply=False, agent_name=None,
                     runner=run_command, runtime_id=None):
    return _reconcile(AgentRegistry(database, read_only=True), scope, environment, action='refresh', apply=apply,
                      agent_name=agent_name, runner=runner, runtime_id=runtime_id)
