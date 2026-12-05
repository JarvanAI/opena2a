"""Compare and verify Orca Run and A-O Registry coordinator changes."""

from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_OID, uuid5

from ..catalog.inventory import EFFORTS
from ..daemon.orca import _object
from ..directory import native_registry_location, read_directory
from ..platform_compat import fchmod_private
from ..registry import AgentObservation, AgentRegistry, ConflictError, RegistryError
from ..registry.schema import LIFTED, TERMINAL_ID
from ..router.launch import valid_model_id

_BINDING_COLUMNS = dict(LIFTED, orcaSessionId='orca_session_id')


class CoordinationError(ValueError):
    def __init__(self, code: str, *, reason: str | None = None):
        super().__init__(code)
        self.code = code
        self.reason = reason


def run_record(reader, run_id):
    run = _object(reader.query('orchestration', 'run-show', '--id', run_id, '--full').get('run'))
    if run.get('id') != run_id or type(run.get('consumer_generation')) is not int:
        raise CoordinationError('run_unverified')
    return run


def bind_run(reader, run_id, original, replacement, request_id, *, previous_generation=None, before_write=None):
    before = run_record(reader, run_id)
    if before.get('coordinator_handle') == replacement:
        if previous_generation is not None and before['consumer_generation'] <= previous_generation:
            raise CoordinationError('run_binding_unverified')
        return before
    if (before.get('coordinator_handle') != original
            or previous_generation is not None and before['consumer_generation'] != previous_generation):
        raise CoordinationError('run_binding_conflict')
    if before_write is not None:
        before_write()
    reader.query('orchestration', 'run-use', '--id', run_id, '--from', replacement,
                 '--retry-request', request_id, '--full')
    after = run_record(reader, run_id)
    if (after.get('coordinator_handle') != replacement
            or after['consumer_generation'] <= before['consumer_generation']):
        raise CoordinationError('run_binding_unverified')
    return after


def _registry_source(directory, identity):
    if directory is None:
        raise CoordinationError('registry_unverified', reason='directory_unconfigured')
    authority, profile, _ = identity
    sources = [row for row in directory['sources']
               if (row['authority_id'], row['profile_id']) == (authority, profile)]
    if len(sources) != 1:
        raise CoordinationError('registry_unverified', reason='directory_source_error')
    return sources[0]


def registry_args(directory, identity):
    source = _registry_source(directory, identity)
    authority, profile, name = identity
    argv = [directory['ao_cli'], 'agent-registry', '--authority', authority, '--profile', profile]
    if source.get('db'):
        argv.extend(('--db', source['db']))
    return argv, name


def registry_record(directory, identity, reader):
    if directory is not None and directory.get('schema_version') == 2:
        source = _registry_source(directory, identity)
        try:
            scope, db = native_registry_location(source)
            record = AgentRegistry(db, read_only=True).get_agent(scope, identity[2])
            result = dict(record.to_dict(compat_diagnostics=True), view='current-diagnostic') if record else {}
        except (OSError, RegistryError, TypeError):
            raise CoordinationError('registry_unverified', reason='directory_source_error') from None
    else:
        argv, name = registry_args(directory, identity)
        result = _object(json.loads(reader.run([*argv, 'show', '--agent-name', name], timeout=5)))
    if ([result.get(k) for k in ('authority_id', 'profile_id', 'agent_name')] != list(identity)
            or result.get('view') != 'current-diagnostic'):
        raise CoordinationError('registry_unverified', reason='record_missing')
    return result


def registry_rootorc(directory, name, reader):
    if directory is None:
        raise CoordinationError('registry_unverified', reason='directory_unconfigured')
    try:
        snapshot = read_directory(directory, runner=reader.run, private_binding=True)
    except (OSError, ValueError):
        raise CoordinationError('registry_unverified', reason='directory_source_error') from None
    if snapshot.get('status', 'ok') != 'ok' or any(source['status'] != 'ok' for source in snapshot['sources']):
        raise CoordinationError('registry_unverified', reason='directory_source_error')
    if snapshot['classification']['status'] != 'ok':
        raise CoordinationError('registry_unverified', reason='bindings_error')
    named = [agent for agent in snapshot['agents'] if agent['name'] == name and agent['role'] != 'retired']
    local = [agent for agent in named if agent['host_status'] == 'local']
    if len(local) != 1:
        reason = 'multiple_records' if local else 'host_not_local' if named else 'record_missing'
        raise CoordinationError('registry_unverified', reason=reason)
    agent = local[0]
    if agent['role'] != 'rootorc':
        raise CoordinationError('registry_unverified', reason='role_not_rootorc')
    return agent


def _registry_evidence(record):
    evidence = dict(record.get('binding_diagnostics') or {})
    for diagnostic, column in _BINDING_COLUMNS.items():
        value = record.get(column)
        if value is None:
            value = evidence.get(diagnostic)
        evidence[diagnostic] = evidence[column] = value
    return evidence


def registry_matches(record, expected):
    evidence = _registry_evidence(record)
    return all(evidence.get(key) == value for key, value in expected.items())


def registry_binding(reader, row, endpoint, *, previous_host=None):
    binding = {'runtimeId': reader.runtime_id, 'terminalHandle': endpoint.handle,
               'incarnationId': endpoint.incarnation, 'worktreeId': endpoint.workspace,
               'worktreePath': endpoint.path, 'tabId': row['tabId'], 'leafId': row['leafId']}
    host = row.get('executionHostId') or previous_host
    if host is not None:
        binding['executionHostId'] = host
    return binding


def terminal_metadata(row, *, model=None, effort=None, session_id=None):
    return dict(project=row.get('project'), workspace=row.get('workspace'), branch=row.get('branch'),
                tab_title=row.get('title'), session_id=row.get('session_id') or session_id,
                orca_session_id=row.get('orcaSessionId'),
                model=row.get('model') or model, effort=row.get('effort') or effort)


def _bind_native_registry(directory, identity, current, original, replacement, brand, metadata):
    source = _registry_source(directory, identity)
    # Persisted plans can omit tab and leaf. Carry forward the preflight evidence
    # for the CAS, along with the generation, role and brand.
    evidence = _registry_evidence(current)
    expected = {key: evidence.get(key) for key in TERMINAL_ID}
    expected.update(original)
    optional = {}
    for field in ('project', 'workspace', 'branch', 'tab_title', 'session_id', 'orca_session_id', 'model', 'effort'):
        value = metadata.get(field)
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            continue
        if (field == 'model' and not valid_model_id(value, allow_space=False)
                or field == 'effort' and value not in EFFORTS):
            continue
        optional[field] = value
    diagnostics = dict(replacement, surface='terminal', bindingState='live')
    for diagnostic, column in _BINDING_COLUMNS.items():
        if diagnostic in diagnostics:
            optional[column] = diagnostics.pop(diagnostic)
    observation = AgentObservation(
        *identity, brand, datetime.now(timezone.utc), binding_diagnostics=diagnostics, **optional)
    try:
        _, db = native_registry_location(source)
        verified = AgentRegistry(db).compare_and_bind(
            observation, expected_binding=expected, expected_role=current['role'],
            expected_brand=current['brand'], expected_generation=current['binding_generation'],
            rootorc_takeover=current['role'] == 'rootorc')
    except ConflictError as error:
        code = 'registry_binding_unverified' if str(error) == 'registry_readback_mismatch' else 'registry_binding_conflict'
        raise CoordinationError(code) from None
    except (OSError, RegistryError):
        raise CoordinationError('registry_binding_unverified') from None
    if (not registry_matches(verified.to_dict(), replacement) or verified.brand != brand
            or verified.role != current['role']):
        raise CoordinationError('registry_binding_unverified')


def bind_registry(directory, identity, reader, original, replacement, brand, *,
                  role=None, original_brand=None, metadata=None):
    current = registry_record(directory, identity, reader)
    role = current.get('role') if role is None else role
    if current.get('role') != role:
        raise CoordinationError('registry_binding_conflict')
    if registry_matches(current, replacement) and current.get('brand') == brand:
        return
    if (not registry_matches(current, original)
            or original_brand is not None and current.get('brand') != original_brand):
        raise CoordinationError('registry_binding_conflict')
    if directory['schema_version'] == 2:
        _bind_native_registry(directory, identity, current, original, replacement, brand, metadata or {})
        return
    argv, name = registry_args(directory, identity)
    observed_at = datetime.now(timezone.utc).isoformat(timespec='microseconds')
    binding_ref = str(uuid5(NAMESPACE_OID, json.dumps(replacement, sort_keys=True)))
    payload = {k: current[k] for k in ('description', 'role', 'task_ref', 'task_title',
                                       'context_refs', 'knowledge_refs', 'aliases') if current.get(k) is not None}
    payload.update(agent_name=name, brand=brand, binding_ref=binding_ref, observed_at=observed_at,
                   binding_diagnostics=replacement)
    with TemporaryDirectory() as temporary:
        path = Path(temporary) / 'observe.json'
        with path.open('w', encoding='utf-8') as source:
            fchmod_private(source.fileno(), 0o600)
            json.dump(payload, source)
        receipt = _object(json.loads(reader.run([*argv, 'observe', '--input', str(path)], timeout=5)))
    readback = registry_record(directory, identity, reader)
    if (receipt.get('readBackVerified') is not True or receipt.get('result') != 'REGISTERED'
            or not registry_matches(readback, replacement)
            or readback.get('brand') != brand or readback.get('role') != role):
        raise CoordinationError('registry_binding_unverified')
