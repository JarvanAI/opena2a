"""Read configured AO scopes and explicit execution associations."""

from contextlib import nullcontext
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import selectors
import subprocess
import time
from datetime import datetime, timezone

from .platform_compat import is_posix

SOURCE_TIMEOUT = 10
MAX_SOURCE_BYTES = 8 * 1024 * 1024
_PUBLIC_METADATA = ('project', 'workspace', 'branch', 'model', 'effort', 'session_id', 'orca_session_id')
_PUBLIC_AGENT_FIELDS = ('key', 'name', 'brand', 'role', 'description', 'observed_at',
                        'worktree_path', 'host_status', 'binding_state', *_PUBLIC_METADATA)
_PRIVATE_BINDING_FIELDS = ('runtimeId', 'terminalHandle', 'incarnationId', 'worktreeId',
                           'tabId', 'leafId', 'orcaSessionId', 'surface')


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _nullable_text(value):
    return value is None or isinstance(value, str)


def _config_text(value):
    return _text(value) and '\x00' not in value


def _absolute(value):
    return value is None or (_config_text(value) and os.path.isabs(value))


def _worktree_absolute(value):
    return value is None or (
        _text(value) and (os.path.isabs(value) or PurePosixPath(value).is_absolute()
                          or PureWindowsPath(value).is_absolute())
    )


def _keys(value, expected):
    return isinstance(value, dict) and set(value) == set(expected)


def _valid_config(config):
    if not isinstance(config, dict):
        return False
    version = config.get('schema_version')
    if type(version) is not int or version not in (1, 2):
        return False
    keys = ('schema_version', 'current_host_id', 'sources', 'bindings_file')
    if not _keys(config, (*keys, 'ao_cli') if version == 1 else keys):
        return False
    if version == 1 and not _config_text(config['ao_cli']):
        return False
    if not _text(config['current_host_id']) or not _absolute(config['bindings_file']):
        return False
    if not isinstance(config['sources'], list) or not config['sources']:
        return False
    seen = set()
    for source in config['sources']:
        if not _keys(source, ('authority_id', 'profile_id', 'db', 'host_map', 'local_only')):
            return False
        if not _config_text(source['authority_id']) or not _config_text(source['profile_id']) or not _absolute(source['db']) or type(source['local_only']) is not bool:
            return False
        host_map = source['host_map']
        if not isinstance(host_map, dict) or any(not _text(k) or not _text(v) for k, v in host_map.items()):
            return False
        scope = (source['authority_id'], source['profile_id'])
        if scope in seen:
            return False
        seen.add(scope)
    return True


def load_config(path):
    try:
        config = json.loads(Path(path).read_text(encoding='utf-8'))
        if _valid_config(config):
            return config
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        pass
    raise ValueError('config_invalid')


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _read_source(config, source, *, runner=None, private_binding=False):
    from .runner import CommandError, ThreadedPipeReader

    argv = [config['ao_cli'], 'agent-registry', '--authority', source['authority_id'], '--profile', source['profile_id']]
    if source['db'] is not None:
        argv.extend(('--db', source['db']))
    argv.append('list')
    if runner is not None:
        try:
            data = json.loads(runner(argv, timeout=5))
        except CommandError as error:
            return None, 'source_timeout' if error.code == 'timeout' else 'source_unavailable'
        except (ValueError, RecursionError):
            return None, 'source_invalid'
        return _project_source(data, source, config['current_host_id'], native=False, private_binding=private_binding)
    try:
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, shell=False)
    except OSError:
        return None, 'source_unavailable'
    output = bytearray()
    deadline = time.monotonic() + SOURCE_TIMEOUT
    pipe = None
    try:
        with selectors.DefaultSelector() if is_posix() else nullcontext() as selector:
            if selector is None:
                pipe = ThreadedPipeReader(process.stdout)
            else:
                selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None, 'source_timeout'
                if pipe is None:
                    if not selector.select(left):
                        return None, 'source_timeout'
                    chunk = os.read(process.stdout.fileno(), min(65536, MAX_SOURCE_BYTES + 1 - len(output)))
                else:
                    chunk = pipe.read(left)
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > MAX_SOURCE_BYTES:
                    return None, 'source_invalid'
        try:
            if process.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                return None, 'source_unavailable'
        except subprocess.TimeoutExpired:
            return None, 'source_timeout'
        try:
            data = json.loads(output.decode('utf-8'))
        except (ValueError, UnicodeError, RecursionError):
            return None, 'source_invalid'
        return _project_source(data, source, config['current_host_id'], native=False, private_binding=private_binding)
    except TimeoutError:
        return None, 'source_timeout'
    except OSError:
        return None, 'source_unavailable'
    finally:
        if pipe is not None:
            pipe.close()
        if process.poll() is None:
            process.kill()
            process.wait()
        if pipe is None:
            process.stdout.close()


def native_registry_location(source):
    from .registry import AuthorityScope, default_database_path

    scope = AuthorityScope(source['authority_id'], source['profile_id'])
    return scope, source['db'] if source['db'] is not None else default_database_path(scope)


def _read_native_source(config, source, *, private_binding=False):
    from .registry import AgentRegistry, RegistryError

    try:
        scope, db = native_registry_location(source)
        records = AgentRegistry(db, read_only=True).list_agents(scope)
    except OSError:
        return None, 'source_unavailable'
    except RegistryError as error:
        if str(error) in ('registry_busy', 'registry_database_error'):
            return None, 'source_unavailable'
        return None, 'source_invalid'
    data = {'view': 'current-diagnostic', 'agents': [record.to_dict() for record in records]}
    return _project_source(data, source, config['current_host_id'], native=True, private_binding=private_binding)


def _private_binding(binding):
    from .registry.schema import SURFACES

    return {name: binding[name] for name in _PRIVATE_BINDING_FIELDS
            if _text(binding.get(name)) and (name != 'surface' or binding[name] in SURFACES)}


def _project_source(data, source, current_host, *, native, private_binding=False):
    from .catalog.inventory import EFFORTS
    from .registry.schema import STATES

    if not isinstance(data, dict) or data.get('view') != 'current-diagnostic' or not isinstance(data.get('agents'), list):
        return None, 'source_invalid'
    agents = {}
    for row in data['agents']:
        if not isinstance(row, dict) or row.get('authority_id') != source['authority_id'] or row.get('profile_id') != source['profile_id']:
            return None, 'source_invalid'
        if not _text(row.get('agent_name')) or not _text(row.get('brand')):
            return None, 'source_invalid'
        binding = row.get('binding_diagnostics')
        if binding is None:
            binding = {}
        if not isinstance(binding, dict):
            return None, 'source_invalid'
        path = row.get('worktree_path', binding.get('worktreePath'))
        host_id = row.get('execution_host_id', binding.get('executionHostId'))
        metadata = {field: row.get(field) for field in _PUBLIC_METADATA}
        raw_state = row.get('binding_state', binding.get('bindingState'))
        if (not _worktree_absolute(path) or not _nullable_text(host_id)
                or any(not _nullable_text(row.get(field)) for field in ('role', 'description', 'last_observed_at'))
                or any(not _nullable_text(value) for value in metadata.values())
                or not _nullable_text(raw_state)
                or (native and raw_state not in (None, *STATES))
                or metadata['effort'] not in (None, *EFFORTS)):
            return None, 'source_invalid'
        metadata['binding_state'] = raw_state if raw_state in STATES else None
        if host_id is None:
            host_status = 'local' if source['local_only'] else 'unknown'
        elif host_id not in source['host_map']:
            host_status = 'unknown'
        elif source['host_map'][host_id] == current_host:
            host_status = 'local'
        elif source['local_only']:
            host_status = 'unknown'
        else:
            host_status = 'remote'
        key = [source['authority_id'], source['profile_id'], row['agent_name']]
        agent = {'key': key, 'name': row['agent_name'], 'brand': row['brand'], 'role': row.get('role'),
                 'description': row.get('description'), 'observed_at': row.get('last_observed_at'),
                 'worktree_path': path, 'host_status': host_status, 'memberships': [], **metadata}
        if private_binding:
            agent['orca_binding'] = _private_binding(dict(
                binding, worktreeId=row.get('worktree_id', binding.get('worktreeId')),
                orcaSessionId=row.get('orca_session_id', binding.get('orcaSessionId'))))
        identity = tuple(key)
        signature = (agent, host_id)
        if identity in agents and agents[identity][1] != signature:
            return None, 'source_conflict'
        agents[identity] = (agent, signature)
    return [agent for agent, _ in agents.values()], None


def _identity(value):
    if not _keys(value, ('authority_id', 'profile_id', 'agent_name')) or any(not _text(v) for v in value.values()):
        raise ValueError
    return (value['authority_id'], value['profile_id'], value['agent_name'])


def _run_key(value):
    if not _keys(value, ('source', 'session_ref', 'run_id')) or not _text(value['source']) or not _nullable_text(value['session_ref']) or not _text(value['run_id']):
        raise ValueError
    return (value['source'], value['session_ref'], value['run_id'])


def _entities(rows, key_function, required, extra_check):
    result = {}
    for row in rows:
        if not _keys(row, required) or not extra_check(row):
            raise ValueError
        key = key_function(row)
        if key in result and result[key] != row:
            raise ValueError
        result[key] = row
    return result


def _bindings(path, agents):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except OSError:
        return 'bindings_unavailable', 0
    except (UnicodeError, ValueError, RecursionError):
        return 'bindings_invalid', 0
    try:
        return None, apply_bindings(data, agents)
    except (KeyError, TypeError, ValueError):
        return 'bindings_invalid', 0


def apply_bindings(data, agents):
    """Validate schema v1 and project its memberships onto the supplied agents."""
    if not _keys(data, ('schema_version', 'projects', 'runs', 'tasks', 'assignments')) or type(data['schema_version']) is not int or data['schema_version'] != 1:
        raise ValueError
    if any(not isinstance(data[field], list) for field in ('projects', 'runs', 'tasks', 'assignments')):
        raise ValueError
    projects = _entities(data['projects'], lambda row: row['project_id'], ('project_id', 'name'), lambda row: _text(row['project_id']) and _text(row['name']))
    runs = _entities(data['runs'], lambda row: (row['source'], row['session_ref'], row['run_id']),
                     ('source', 'session_ref', 'run_id', 'project_id', 'title', 'origin_ref'),
                     lambda row: _text(row['source']) and _nullable_text(row['session_ref']) and _text(row['run_id']) and _text(row['project_id']) and _text(row['title']) and _text(row['origin_ref']))
    for row in runs.values():
        if row['project_id'] not in projects:
            raise ValueError
    tasks = _entities(data['tasks'], lambda row: (row['source'], row['session_ref'], row['run_id'], row['task_id']),
                      ('source', 'session_ref', 'run_id', 'task_id', 'title', 'origin_ref'),
                      lambda row: _text(row['source']) and _nullable_text(row['session_ref']) and _text(row['run_id']) and _text(row['task_id']) and _text(row['title']) and _text(row['origin_ref']))
    for key in tasks:
        if key[:3] not in runs:
            raise ValueError
    memberships = {tuple(agent['key']): [] for agent in agents}
    unresolved = 0
    seen = set()
    for row in data['assignments']:
        if not _keys(row, ('agent', 'project_id', 'run', 'task_id', 'worktree_path', 'origin_ref')):
            raise ValueError
        identity = _identity(row['agent'])
        if not _text(row['project_id']) or row['project_id'] not in projects or not _worktree_absolute(row['worktree_path']) or not _text(row['origin_ref']):
            raise ValueError
        run_key = None if row['run'] is None else _run_key(row['run'])
        task_id = row['task_id']
        if task_id is not None and (not _text(task_id) or run_key is None):
            raise ValueError
        if run_key is not None and (run_key not in runs or runs[run_key]['project_id'] != row['project_id']):
            raise ValueError
        if task_id is not None and (*run_key, task_id) not in tasks:
            raise ValueError
        signature = json.dumps(row, sort_keys=True, ensure_ascii=False)
        if signature in seen:
            continue
        seen.add(signature)
        if identity not in memberships:
            unresolved += 1
            continue
        project = projects[row['project_id']]
        membership = {'project': {'id': project['project_id'], 'name': project['name']},
                      'run': {'key': list(run_key), 'title': runs[run_key]['title']} if run_key else None,
                      'task': {'key': [*run_key, task_id], 'title': tasks[(*run_key, task_id)]['title']} if task_id else None,
                      'worktree_path': row['worktree_path'], 'origin_ref': row['origin_ref']}
        memberships[identity].append(membership)
    for agent in agents:
        agent['memberships'] = memberships[tuple(agent['key'])]
    return unresolved


def read_directory(config, previous=None, *, runner=None, private_binding=False):
    if not _valid_config(config):
        raise ValueError('config_invalid')
    checked_at = _now()
    old_sources = {}
    old_agents = {}
    if isinstance(previous, dict):
        for row in previous.get('sources', []):
            if isinstance(row, dict):
                old_sources[(row.get('authority_id'), row.get('profile_id'))] = row
        for row in previous.get('agents', []):
            if isinstance(row, dict) and isinstance(row.get('key'), list) and len(row['key']) == 3:
                old_agents[tuple(row['key'])] = row
    sources = []
    agents = []
    for source in config['sources']:
        scope = (source['authority_id'], source['profile_id'])
        if config['schema_version'] == 2:
            rows, error = _read_native_source(config, source, private_binding=private_binding)
        else:
            rows, error = _read_source(config, source, runner=runner, private_binding=private_binding)
        old = old_sources.get(scope, {})
        last_success = checked_at if error is None else old.get('last_success_at')
        retained = []
        if error is not None and last_success and old.get('status') in ('ok', 'stale'):
            for key, row in old_agents.items():
                if key[:2] != scope:
                    continue
                agent = {field: row.get(field) for field in _PUBLIC_AGENT_FIELDS}
                agent['memberships'] = []
                if private_binding:
                    agent['orca_binding'] = _private_binding(row.get('orca_binding') or {})
                retained.append(agent)
        status = 'ok' if error is None else 'stale' if retained or (last_success and old.get('status') in ('ok', 'stale')) else 'error'
        sources.append({'authority_id': scope[0], 'profile_id': scope[1], 'status': status,
                        'last_success_at': last_success, 'error_code': error})
        agents.extend(rows if error is None else retained)
    if config['bindings_file'] is None:
        classification = {'status': 'not-configured', 'error_code': None}
        unresolved = 0
    else:
        error, unresolved = _bindings(config['bindings_file'], agents)
        classification = {'status': 'error' if error else 'ok', 'error_code': error}
    counts = {'local_registered': sum(a['host_status'] == 'local' for a in agents),
              'host_unknown': sum(a['host_status'] == 'unknown' for a in agents),
              'remote_excluded': sum(a['host_status'] == 'remote' for a in agents)}
    return {'schema_version': 1, 'checked_at': checked_at, 'sources': sources, 'classification': classification,
            'counts': counts, 'agents': agents, 'unresolved_assignments': unresolved}


def filter_agents(agents, project_id=None, run_key=None, worktree_path=None):
    """Filter a snapshot using one assignment for Project and Run, and Registry directory for Worktree."""
    selected = []
    for agent in agents:
        if worktree_path is not None and agent['worktree_path'] != worktree_path:
            continue
        if project_id is not None or run_key is not None:
            if not any((project_id is None or m['project']['id'] == project_id) and
                       (run_key is None or m['run'] is not None and m['run']['key'] == list(run_key))
                       for m in agent['memberships']):
                continue
        selected.append(agent)
    return selected
