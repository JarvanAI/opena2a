"""Register an Orca terminal as a scoped agent."""

from datetime import datetime, timezone
import os

from ..catalog.inventory import EFFORTS
from ..registry import AgentObservation, AgentRegistry, AliasObservation, RegistryError
from ..registry.collect import OrcaCollector
from ..registry.schema import agent_name, normalize_brand, required_text
from ..router.launch import valid_model_id
from ..runner import CommandError


def init_agent(database, scope, name, *, terminal=None, role=None, description=None, aliases=(),
               brand=None, model=None, effort=None, environment='local', runtime_id=None,
               no_rename=False, rebind=False):
    terminal = terminal if terminal is not None else os.environ.get('ORCA_TERMINAL_HANDLE')
    if not terminal:
        raise RegistryError('current_terminal_missing')
    required_text(terminal, 'terminal')
    agent_name(name)
    if brand is not None:
        brand = normalize_brand(brand)
    if model is not None and not valid_model_id(model, allow_space=False):
        raise RegistryError('invalid_model')
    if effort is not None and effort not in EFFORTS:
        raise RegistryError('invalid_effort')

    collector = OrcaCollector(environment, runtime_id=runtime_id)
    collected = collector.collect_terminal(terminal, include_sources=True)
    sources = collected.pop('collected_sources')
    communication_ready = collected.pop('communication_ready')
    for key, value in (('brand', brand), ('model', model), ('effort', effort)):
        if value is not None:
            collected[key] = value
            sources[key] = 'explicit'
    if collected['brand'] is None:
        raise RegistryError('brand_required_use_explicit')
    # Omit unknown values. The store carries them forward only on the same endpoint.
    for key in ('model', 'effort', 'session_id', 'orca_session_id'):
        if collected[key] is None:
            del collected[key]

    registry = AgentRegistry(database)
    observation = AgentObservation(
        *scope.key(), name, observed_at=datetime.now(timezone.utc), role=role, description=description,
        aliases=tuple(AliasObservation(alias, 'manual') for alias in aliases), **collected)
    written = registry.observe(observation, rebind=rebind)
    try:
        record = registry.verify(written)
    except (RegistryError, OSError):
        raise RegistryError('registry_read_back_mismatch') from None

    tab_renamed, rename_error = False, None
    if not no_rename:
        try:
            collector.reader.query('terminal', 'rename', '--terminal', terminal, '--title', name)
            tab_renamed = True
        except CommandError as error:
            rename_error = error.code
    return {
        'result': 'SUCCESS', 'record': record.to_dict(), 'tab_renamed': tab_renamed,
        'rename_error': rename_error, 'communication_ready': communication_ready,
        'collected_sources': sources,
    }
