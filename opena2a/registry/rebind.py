"""Refresh registry terminal handles for tabs restored after an Orca restart."""

from collections import Counter
from datetime import UTC, datetime, timedelta

from ..runner import run_command
from .collect import OrcaCollector
from .schema import METADATA, RegistryError, normalize_brand, observation_from_mapping, parse_time
from .store import AgentRegistry


def _select_terminal(record, collector, terminals):
    old = record.binding_diagnostics
    if record.role == 'retired':
        return None, 'retired'
    if old['surface'] != 'terminal':
        return None, 'not_a_terminal'
    tab = [row for row in terminals if row['tabId'] == old.get('tabId')]
    if not tab:
        return None, 'tab_not_live'

    leaf = [row for row in tab if row['leafId'] == old.get('leafId')]
    candidates = leaf or tab
    if len(candidates) != 1:
        return None, 'ambiguous_tab_candidates'
    row = candidates[0]
    for brand in (row.get('brand'), row.get('agentIdentity')):
        if brand not in (None, '') and normalize_brand(brand) != record.brand:
            return None, 'brand_mismatch'

    runtime = old.get('runtimeId')
    if (runtime, old.get('terminalHandle'), old.get('incarnationId')) == (
            collector.runtime_id, row['handle'], row['incarnationId']):
        return None, 'already_current'
    if not runtime or runtime == collector.runtime_id:
        return None, 'runtime_unchanged'
    if record.role == 'rootorc' and len(tab) != 1:
        return None, 'ambiguous_tab_candidates'
    return row, 'same_tab_after_restart'


def rebind_registry(registry, scope, environment, *, apply=False, agent_name=None, runner=None):
    """Preview or apply same-tab handle updates against the current Orca runtime."""
    entries = registry.list_agents(scope)
    records = [record for record in entries if agent_name is None or record.agent_name == agent_name.casefold()]
    if agent_name is not None and not records:
        raise RegistryError('agent_not_found')

    collector = OrcaCollector(environment, runner=run_command if runner is None else runner)
    worktrees, _ = collector.worktrees()
    wanted = {record.worktree_id for record in records if record.role != 'retired'
              and record.binding_diagnostics['surface'] == 'terminal'}
    known = {row['id'] for row in worktrees if isinstance(row.get('id'), str)}
    topology = {worktree: collector.terminals(worktree) for worktree in sorted(known & wanted)}
    live = {worktree: [row for row in terminals if collector.live(row)]
            for worktree, (terminals, _) in topology.items()}
    selections = [_select_terminal(record, collector, live.get(record.worktree_id, ())) for record in records]
    claims = Counter((row['handle'], row['incarnationId']) for row, _ in selections if row is not None)
    reserved = {(diag.get('terminalHandle'), diag.get('incarnationId')) for record in entries
                if (diag := record.binding_diagnostics)['surface'] == 'terminal'
                and diag.get('runtimeId') == collector.runtime_id
                and (record.role == 'rootorc' or diag['bindingState'] == 'live')}

    plans = []
    changes = []
    for record, (row, reason) in zip(records, selections):
        plan = {'agentName': record.agent_name, 'action': 'skip', 'reason': reason,
                'oldBindingRef': record.binding_ref}
        plans.append(plan)
        if row is None:
            continue
        key = (row['handle'], row['incarnationId'])
        if key in reserved:
            plan['reason'] = 'terminal_already_registered'
            continue
        if claims[key] > 1:
            plan['reason'] = 'ambiguous_registry_claim'
            continue
        data = collector.collect_terminal(row['handle'], topology=topology[record.worktree_id])
        if data['brand'] not in (None, record.brand):
            plan['reason'] = 'brand_mismatch'
            continue
        plan.update(action='rebind', selectedTerminalHandle=row['handle'])
        changes.append((record, plan, data))

    report = {
        'mode': 'apply' if apply else 'dry-run', 'runtimeId': collector.runtime_id, 'recordCount': len(plans),
        'counts': {'rebind': len(changes), 'skip': len(plans) - len(changes)}, 'plans': plans,
        'applied': False, 'readBackVerified': False,
    }
    if not apply:
        return report

    writer = AgentRegistry(registry.database)
    writes = []
    for record, plan, data in changes:
        fields = {key: data[key] if data[key] is not None else getattr(record, key) for key in METADATA}
        fields.update(agent_name=record.agent_name, brand=record.brand, binding_diagnostics=data['binding_diagnostics'],
                      observed_at=max(datetime.now(UTC), parse_time(record.last_observed_at) + timedelta(microseconds=1)))
        observation = observation_from_mapping(scope, fields)
        # Rootorc rows reach this guard only for a unique same-tab match in a new runtime.
        fresh = writer.compare_and_bind(observation, expected_binding=record, rootorc_takeover=record.role == 'rootorc')
        writes.append(dict(plan, bindingRef=fresh.binding_ref, bindingGeneration=fresh.binding_generation,
                           readBackVerified=True))

    doctor = AgentRegistry(registry.database, read_only=True).doctor(scope)
    if not doctor['healthy']:
        raise RegistryError('registry_doctor_failed')
    report.update(applied=True, readBackVerified=True, writes=writes, doctor=doctor)
    return report
