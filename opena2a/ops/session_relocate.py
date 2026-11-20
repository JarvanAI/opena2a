"""Preflight and execution evidence for Claude Code session relocation."""

import json
import os
from pathlib import Path
import re

from ..daemon.orca import _endpoint, _identifier, _object, _runs, match_screen
from ..ops.playbooks import load_playbooks
from ..paths import data_dir
from ..runner import CommandError
from ..sessions import get_adapter
from .agy_switch_host import LocalHost, process_chain

_VERSION = re.compile(r'\b(\d+\.\d+\.\d+)\b')
_VALUE_FLAGS = frozenset({'--model', '--effort', '--permission-mode', '--fallback-model'})
_SWITCH_FLAGS = frozenset({'--dangerously-skip-permissions', '--allow-dangerously-skip-permissions'})
_ID_FLAGS = frozenset({'--resume', '-r', '--session-id'})


class RelocateError(ValueError):
    pass


def restart_argv(argv, executable, session_id, plugin=None):
    """Preserve known startup settings and reject unidentified or unsafe flags."""
    result = [executable]
    arguments = iter(argv)
    for item in arguments:
        if item in _SWITCH_FLAGS:
            if item in result:
                raise RelocateError('startup_unverified')
            result.append(item)
            continue
        raw, separator, value = item.partition('=')
        if raw not in _VALUE_FLAGS | _ID_FLAGS and raw != '--plugin-dir':
            raise RelocateError('startup_unverified')
        value = value if separator else next(arguments, '')
        if not value or value.startswith('-') or any(not char.isprintable() for char in value):
            raise RelocateError('startup_unverified')
        if raw == '--plugin-dir':
            if value != plugin or raw in result:
                raise RelocateError('startup_unverified')
            result.extend((raw, value))
        elif raw in _ID_FLAGS:
            if value != session_id:
                raise RelocateError('session_changed')
        elif raw in result:
            raise RelocateError('startup_unverified')
        else:
            result.extend((raw, value))
    return tuple(result)


class RelocationHost(LocalHost):
    def __init__(self, **kwargs):
        kwargs.setdefault('root', data_dir() / 'session-relocate')
        super().__init__(**kwargs)

    def target(self, reader, target):
        worktree = _object(reader.query('worktree', 'show', '--worktree', target).get('worktree'))
        path = worktree.get('path')
        identity = worktree.get('id')
        if (not isinstance(identity, str) or not identity or not identity.isprintable()
                or not isinstance(path, str)
                or not Path(path).is_absolute() or not Path(path).is_dir()
                or worktree.get('isBare') is not False or worktree.get('isArchived') is not False
                or worktree.get('hostId') not in (None, 'local')):
            raise RelocateError('target_unverified')
        return worktree['id'], str(Path(path).resolve())

    def endpoint(self, reader, handle):
        rows = self._terminals(reader)
        selected = [row for row in rows if row.get('handle') == handle]
        if len(selected) != 1 or not _identifier(selected[0].get('tabId')):
            raise RelocateError('terminal_unverified')
        row, endpoint = self._verify_pane(reader, selected[0])
        if sum(item.get('tabId') == row['tabId'] for item in rows) != 1:
            raise RelocateError('split_tab')
        return row, endpoint

    def claude(self, row, endpoint, *, require_idle=True):
        processes = self.processes()
        matches = []
        for process in processes.values():
            if process.name != 'claude' or process.foreground != process.group:
                continue
            chain = process_chain(process, processes)
            if chain and self._shell_matches(chain[-1], row):
                matches.append((process, chain[-1]))
        if len(matches) != 1 or endpoint.agent != 'claude' or not endpoint.path:
            raise RelocateError('claude_process_unverified')
        process, shell = matches[0]
        if shell.foreground != process.group or require_idle and any(
            p.parent == process.pid and p.tty == process.tty for p in processes.values()
        ):
            raise RelocateError('session_busy')
        proc = self.proc / str(process.pid)
        if (proc / 'cwd').resolve(strict=True) != Path(endpoint.path).resolve(strict=True):
            raise RelocateError('session_cwd_changed')
        env = {}
        for entry in (proc / 'environ').read_bytes().split(b'\0'):
            key, _, value = entry.partition(b'=')
            if key in (b'HOME', b'CLAUDE_CONFIG_DIR', b'ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR'):
                env[key] = os.fsdecode(value)
        home = Path(env.get(b'HOME', ''))
        config = Path(env.get(b'CLAUDE_CONFIG_DIR') or home / '.claude')
        if not home.is_absolute() or not config.is_absolute() or config.resolve() != config:
            raise RelocateError('claude_config_unverified')
        executable = (proc / 'exe').resolve(strict=True)
        if executable.name != 'claude':
            raise RelocateError('claude_executable_unverified')
        session_file = config / 'sessions' / f'{process.pid}.json'
        if session_file.is_symlink() or not session_file.is_file():
            raise RelocateError('claude_session_unverified')
        with session_file.open(encoding='utf-8') as handle:
            session = json.loads(handle.read(65536))
        if session.get('pid') not in (None, process.pid) or session.get('cwd') != endpoint.path:
            raise RelocateError('claude_session_unverified')
        if require_idle and session.get('status') != 'idle':
            raise RelocateError('session_busy')
        session_id = session.get('sessionId')
        if not isinstance(session_id, str):
            raise RelocateError('claude_session_unverified')
        if require_idle and (session.get('backgroundTasks') or session.get('activeTool')):
            raise RelocateError('session_busy')
        argv = (proc / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
        command = restart_argv(tuple(os.fsdecode(arg) for arg in argv[1:]), str(executable), session_id,
                               plugin=env.get(b'ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR'))
        if self.processes().get(process.pid) != process:
            raise RelocateError('claude_process_unverified')
        return process, shell, config, session_id, command

    def idle(self, reader, endpoint):
        if not endpoint.writable or endpoint.waiting is not False:
            raise RelocateError('session_busy')
        screen = _object(reader.query('terminal', 'read', '--terminal', endpoint.handle,
                                       '--screen', '--limit', '80').get('terminal'))
        tail = screen.get('tail')
        if (screen.get('source') != 'screen' or screen.get('handle') != endpoint.handle
                or screen.get('status') != 'running' or screen.get('truncated') is not False
                or screen.get('limited') is True or screen.get('draft') != '' or not isinstance(tail, list)
                or any(not isinstance(line, str) for line in tail)
                or match_screen('claude', tail[-8:], waiting=True)
                or not any(line.strip() == '❯' for line in tail[-8:])
                or any(re.search(r'background task|\[Pasted text|esc to interrupt', line, re.I)
                       for line in tail[-8:])):
            raise RelocateError('session_busy')

    def inspect(self, handle, target):
        reader = self.reader()
        row, endpoint = self.endpoint(reader, handle)
        worktree, destination = self.target(reader, target)
        if worktree == endpoint.workspace:
            raise RelocateError('destination_conflict')
        process, shell, config, sid, command = self.claude(row, endpoint)
        self.idle(reader, endpoint)
        versions = {}
        for name, executable in (('orca', reader.executable), ('claude', command[0])):
            output = self.runner([executable, '--version'], timeout=3)
            match = _VERSION.search(output)
            versions[name] = match[1] if match else None
        if not load_playbooks()['P-session-relocate'].supports(versions):
            raise RelocateError('unsupported_version')
        files = get_adapter('claude').relocation(config, Path(endpoint.path), Path(destination), sid, command)
        runs = [key for key, run in _runs(reader).items() if run.get('coordinator_handle') == handle]
        if len(runs) > 1:
            raise RelocateError('run_conflict')
        registry = self.registry_identity(reader, endpoint)
        if runs and registry is None:
            raise RelocateError('registry_unverified')
        launch_title = row.get('title')
        return {'runtime': reader.runtime_id, 'handle': handle, 'incarnation': endpoint.incarnation,
                'workspace': endpoint.workspace, 'worktree': endpoint.path, 'tab': row['tabId'],
                'process': list(process.key), 'shell': list(shell.key), 'config': str(config),
                'session': sid, 'argv': list(files.argv), 'files': str(files.source),
                'destination': str(files.destination), 'target': worktree, 'target_path': destination,
                'title': launch_title if isinstance(launch_title, str) and launch_title.isprintable() else 'Claude',
                'run': runs[0] if runs else None, 'registry': registry}

    def registry_identity(self, reader, endpoint):
        from ..directory import read_directory

        if self.config.directory is None:
            return None
        directory = read_directory(self.config.directory, runner=reader.run, private_binding=True)
        if (not directory or directory.get('classification', {}).get('status') != 'ok'
                or any(item.get('status') != 'ok' for item in directory.get('sources', ()))):
            raise RelocateError('registry_unverified')
        found = [agent for agent in directory['agents']
                 if agent.get('orca_binding', {}).get('runtimeId') == reader.runtime_id
                 and agent.get('orca_binding', {}).get('terminalHandle') == endpoint.handle]
        if not found:
            return None
        if (len(found) != 1 or found[0]['orca_binding'].get('incarnationId') != endpoint.incarnation
                or found[0]['orca_binding'].get('worktreeId') != endpoint.workspace
                or found[0]['worktree_path'] != endpoint.path or found[0]['host_status'] != 'local'):
            raise RelocateError('registry_unverified')
        return found[0]['key']

    def exit_source(self, spec, request_id):
        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, spec['handle'])
        process, shell, _, sid, _ = self.claude(row, endpoint)
        self.idle(reader, endpoint)
        if (list(process.key) != spec['process'] or list(shell.key) != spec['shell']
                or endpoint.incarnation != spec['incarnation'] or sid != spec['session']
                or 'terminal.prompt-delivery.v1' not in reader.capabilities):
            raise RelocateError('exit_unverified')
        latest_row, latest = self.endpoint(reader, endpoint.handle)
        if latest != endpoint or latest_row['tabId'] != spec['tab'] or self.processes().get(process.pid) != process:
            raise RelocateError('exit_unverified')
        sent = _object(reader.query('terminal', 'send', '--terminal', endpoint.handle, '--text', '/exit',
                                    '--enter', '--retry-request', request_id).get('send'))
        if (sent.get('accepted') is not True
                or (sent.get('prompt') or {}).get('processIncarnation') != endpoint.incarnation):
            raise RelocateError('exit_result_unknown')

    def source_exited(self, spec):
        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, spec['handle'])
        processes = self.processes()
        process = processes.get(spec['process'][0])
        shell = processes.get(spec['shell'][0])
        if (shell is None or list(shell.key) != spec['shell'] or not self._shell_matches(shell, row)
                or endpoint.workspace != spec['workspace'] or row['tabId'] != spec['tab']):
            raise RelocateError('source_tab_changed')
        return (process is None or list(process.key) != spec['process']) and shell.foreground == shell.group

    def launch_replacement(self, spec, plan_id):
        reader = self.reader(spec['runtime'])
        if self.target(reader, 'id:' + spec['target']) != (spec['target'], spec['target_path']):
            raise RelocateError('target_unverified')
        command = 'opena2a session resume --plan-id ' + plan_id
        terminal = _object(reader.query('terminal', 'create', '--worktree', 'id:' + spec['target'],
                                        '--title', spec['title'], '--command', command).get('terminal'))
        handle = terminal.get('handle')
        if not _identifier(handle):
            raise RelocateError('launch_result_unknown')
        return handle

    def replacement_ready(self, spec, handle):
        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, handle)
        if endpoint.workspace != spec['target']:
            raise RelocateError('target_unverified')
        try:
            _, _, config, sid, argv = self.claude(row, endpoint)
            self.idle(reader, endpoint)
        except RelocateError as error:
            if str(error) in ('claude_process_unverified', 'claude_session_unverified', 'session_busy'):
                return False
            raise
        if sid != spec['session'] or str(config) != spec['config'] or tuple(spec['argv'][:-2]) != argv:
            raise RelocateError('resume_identity_changed')
        return True

    def rebind(self, spec, handle, request_id, *, pid):
        from .coordination import (bind_registry, bind_run, registry_binding, registry_matches, registry_record)

        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, handle)
        old = dict(runtimeId=spec['runtime'], terminalHandle=spec['handle'],
                   incarnationId=spec['incarnation'], worktreeId=spec['workspace'],
                   worktreePath=spec['worktree'])
        new = registry_binding(reader, row, endpoint)
        if spec['registry'] is not None:
            registry = registry_record(self.config.directory, spec['registry'], reader)
            if not registry_matches(registry, old) and not registry_matches(registry, new):
                raise RelocateError('registry_binding_conflict')
        if spec['run'] is not None:
            caller = self.terminal(pid, spec['runtime'])
            if not caller or tuple(caller[:2]) != (endpoint.handle, endpoint.incarnation):
                return False
            bind_run(reader, spec['run'], spec['handle'], endpoint.handle, request_id)
        if spec['registry'] is not None:
            bind_registry(self.config.directory, spec['registry'], reader, old, new, 'claude')
        return True

    def close_source(self, spec):
        reader = self.reader(spec['runtime'])
        live = [r for r in self._terminals(reader) if r.get('tabId') == spec['tab']]
        if not live:
            return
        if not self.source_exited(spec):
            raise RelocateError('source_exit_unverified')
        reader.query('terminal', 'close', '--terminal', spec['handle'], '--tab')
        if any(r.get('tabId') == spec['tab'] for r in self._terminals(reader)):
            raise RelocateError('source_close_unverified')

    def bindings_verified(self, spec, handle):
        from .coordination import registry_matches, registry_record, run_record

        reader = self.reader(spec['runtime'])
        _, endpoint = self.endpoint(reader, handle)
        if spec['run'] and run_record(reader, spec['run']).get('coordinator_handle') != handle:
            return False
        if spec['registry']:
            current = registry_record(self.config.directory, spec['registry'], reader)
            return registry_matches(current, {'runtimeId': spec['runtime'], 'terminalHandle': handle,
                                              'incarnationId': endpoint.incarnation,
                                              'worktreeId': spec['target'], 'worktreePath': spec['target_path']})
        return True

    def rollback_target(self, spec, handle):
        # Once the Run or Registry points to the replacement, keep it available
        # until the owning operator has restored those bindings.
        from .coordination import registry_matches, registry_record, run_record

        reader = self.reader(spec['runtime'])
        if spec['run'] is not None and run_record(reader, spec['run']).get('coordinator_handle') != spec['handle']:
            return False
        if spec['registry'] is not None:
            current = registry_record(self.config.directory, spec['registry'], reader)
            if not registry_matches(current, {'runtimeId': spec['runtime'], 'terminalHandle': spec['handle'],
                                              'incarnationId': spec['incarnation']}):
                return False
        rows = [r for r in self._terminals(reader) if r.get('handle') == handle]
        if not rows:
            return True
        row, endpoint = self.endpoint(reader, handle)
        if endpoint.workspace != spec['target'] or not self.replacement_ready(spec, handle):
            return False
        reader.query('terminal', 'close', '--terminal', handle, '--tab')
        return not any(r.get('tabId') == row['tabId'] for r in self._terminals(reader))


def _checked_actor(record, host, pid):
    spec = record['spec']
    if host.operator(pid, spec['runtime']):
        return
    terminal = host.terminal(pid, spec['runtime'])
    if terminal and (list(terminal[:2]) == record['approval']['endpoint']
                     or terminal[0] == record.get('replacement')):
        return
    raise RelocateError('operator_required')


def create_plan(store, spec):
    from ..daemon.service import private_lock
    from ..timeutil import utc_now
    from .operation_plan import PlanError

    store._private_root()
    with private_lock(store.root / 'allocation.lock', blocking=False):
        for record in store.records():
            if record['phase'] in ('relocated', 'rolled_back'):
                continue
            if record['phase'] == 'planned' and (
                record['revoked'] or utc_now(store.clock()) >= utc_now(record['expires_at'])
            ):
                continue
            prior = record['spec']
            if {spec['files'], spec['destination']} & {prior['files'], prior['destination']}:
                raise PlanError('relocation_plan_exists')
        return store.create(spec)


def _fsync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy(source, destination):
    import shutil
    import stat

    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as incoming:
        if not stat.S_ISREG(os.fstat(incoming.fileno()).st_mode):
            raise RelocateError('file_unverified')
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as outgoing:
            shutil.copyfileobj(incoming, outgoing)
            outgoing.flush()
            os.fsync(outgoing.fileno())
    _fsync(destination.parent)


def _inode(path):
    metadata = path.lstat()
    return [metadata.st_dev, metadata.st_ino]


def _file_digest(path):
    from hashlib import file_digest

    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def _backup(source, destination):
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=destination.parent) as directory:
        staging = Path(directory) / 'session.jsonl'
        _copy(source, staging)
        os.replace(staging, destination)
        _fsync(destination.parent)


def _move(source, destination, inode):
    if source.is_symlink() or destination.is_symlink() or destination.parent.is_symlink():
        raise RelocateError('file_unverified')
    if not source.exists():
        if destination.is_file() and _inode(destination) == inode:
            return
        raise RelocateError('file_unverified')
    if not source.is_file() or _inode(source) != inode:
        raise RelocateError('file_unverified')
    if destination.exists():
        if not destination.samefile(source):
            raise RelocateError('destination_conflict')
    else:
        try:
            os.link(source, destination, follow_symlinks=False)
        except FileExistsError:
            raise RelocateError('destination_conflict') from None
        _fsync(destination.parent)
    source.unlink()
    _fsync(source.parent)


def _memory(store, record, source, destination):
    created = record.setdefault('memory', {})
    conflicts = record.setdefault('memory_conflicts', [])
    if not source.is_dir() or source.is_symlink():
        return
    for path in sorted(source.rglob('*')):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(source)
        target = destination / relative
        if target.is_symlink() or any(parent.is_symlink() for parent in target.parents):
            raise RelocateError('memory_path_unverified')
        if str(relative) in created:
            continue
        if target.exists():
            if str(relative) not in conflicts:
                conflicts.append(str(relative))
            continue
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            _copy(path, target)
        except FileExistsError:
            conflicts.append(str(relative))
            continue
        created[str(relative)] = [*_inode(target), _file_digest(target)]
        store.save(record)
    store.save(record)


def execute(store, plan_id, host, *, pid):
    from uuid import NAMESPACE_OID, uuid5

    with store.locked(plan_id) as record:
        if record['phase'] in ('relocated', 'rolled_back'):
            return record['phase']
        store.require(record)
        _checked_actor(record, host, pid)
        spec = record['spec']
        source, target = Path(spec['files']), Path(spec['destination'])

        def phase(value):
            record['phase'] = value
            store.save(record)

        def request(step):
            return str(uuid5(NAMESPACE_OID, f'{plan_id}:{step}'))

        if record['phase'] == 'planned':
            if host.inspect(spec['handle'], spec.get('target')) != spec:
                raise RelocateError('plan_changed')
            _backup(source, store.root / (plan_id + '.pre-exit'))
            phase('exit_pending')
            host.exit_source(spec, request('exit'))
        if record['phase'] == 'exit_pending':
            if not host.source_exited(spec):
                return 'waiting_for_exit'
            _backup(source, store.root / (plan_id + '.post-exit'))
            record['moved_inode'] = _inode(source)
            target.parent.mkdir(mode=0o700, parents=False, exist_ok=True)
            phase('move_pending')
        if record['phase'] == 'move_pending':
            if not host.source_exited(spec):
                raise RelocateError('source_exit_unverified')
            _move(source, target, record['moved_inode'])
            _memory(store, record, source.parent / 'memory', target.parent / 'memory')
            phase('moved')
        if record['phase'] == 'moved':
            store.require(record)
            phase('launch_pending')
            record['replacement'] = host.launch_replacement(spec, plan_id)
            phase('launched')
        if record['phase'] == 'launch_pending':
            return 'launch_result_unknown'
        if record['phase'] in ('launched', 'rebind_pending'):
            if not host.replacement_ready(spec, record['replacement']):
                return 'waiting_for_resume'
            store.require(record)
            phase('rebind_pending')
            if not host.rebind(spec, record['replacement'], request('bind'), pid=pid):
                return 'continue_from_replacement'
            phase('close_pending')
        if record['phase'] == 'close_pending':
            store.require(record)
            if not host.replacement_ready(spec, record['replacement']):
                return 'waiting_for_resume'
            if not host.bindings_verified(spec, record['replacement']):
                raise RelocateError('binding_changed')
            host.close_source(spec)
            phase('relocated')
        return record['phase']


def rollback(store, plan_id, host, *, pid):
    with store.locked(plan_id) as record:
        if record['phase'] in ('relocated', 'rolled_back'):
            return record['phase']
        store.require(record, recovery=True)
        _checked_actor(record, host, pid)
        spec = record['spec']
        if record['phase'] == 'launch_pending':
            return 'launch_result_unknown'
        if record.get('replacement') and not host.rollback_target(spec, record['replacement']):
            return 'restore_binding_or_stop_replacement'
        if record['phase'] not in ('planned', 'exit_pending'):
            source, destination = Path(spec['files']), Path(spec['destination'])
            if destination.exists():
                _move(destination, source, record['moved_inode'])
            for relative, receipt in record.get('memory', {}).items():
                path = destination.parent / 'memory' / relative
                if path.exists() and not path.is_symlink():
                    if [*_inode(path), _file_digest(path)] == receipt:
                        path.unlink()
                        _fsync(path.parent)
                    else:
                        record.setdefault('memory_conflicts', []).append(relative)
        record['phase'] = 'rolled_back'
        store.save(record)
        return 'rolled_back'


def resume(store, plan_id, host, *, pid):
    from time import monotonic, sleep

    deadline = monotonic() + 15
    while monotonic() < deadline:
        record = store.read(plan_id)
        store.require(record)
        if record['phase'] == 'launched':
            break
        if record['phase'] != 'launch_pending':
            raise RelocateError('launch_unverified')
        sleep(0.1)
    else:
        raise RelocateError('launch_unverified')
    spec = record['spec']
    caller = host.terminal(pid, spec['runtime'])
    if not caller or caller[0] != record['replacement'] or Path.cwd() != Path(spec['target_path']):
        raise RelocateError('target_unverified')
    # Reopen the current approval immediately before starting Claude.
    store.require(store.read(plan_id))
    env = dict(os.environ, CLAUDE_CONFIG_DIR=spec['config'])
    os.execve(spec['argv'][0], spec['argv'], env)
