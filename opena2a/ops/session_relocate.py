"""Preflight and execution evidence for Claude Code session relocation."""

from collections import deque
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from struct import iter_unpack

from ..daemon.orca import _identifier, _object, _rows, _runs, match_screen
from ..ops.playbooks import load_playbooks
from ..paths import data_dir
from ..runner import CommandError
from ..sessions import get_adapter
from ..sessions.relocation import CLAUDE_EXECUTABLES, RelocationError, claude_config_root, claude_startup
from .agy_switch_host import LocalHost, Process, session_leaders

_VERSION = re.compile(r'\b(\d+\.\d+\.\d+)\b')
_CLAUDE_ENV = ('HOME', 'CLAUDE_CONFIG_DIR', 'ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR')
_CLAUDE_SETUP_PROMPTS = tuple(re.compile(pattern, re.I) for pattern in (
    r'^\W*(?:choose|select)\b.*\b(?:theme|text style)\b',
    r'^\W*(?:welcome to )?(?:claude code )?onboarding\b',
    r'^\W*(?:select (?:(?:a|your) )?login method|login required|(?:sign|log) in to claude)\b',
    r'^\W*(?:not logged in\b.*|please (?:run|use) )?/login\b',
    r'^\W*(?:\d+\.\s*)?(?:workspace trust|(?:yes, i )?trust this (?:folder|workspace))\b',
    r'^\W*is this a project you created or one you trust\?',
    r'^\W*(?:error:\s*)?(?:no conversation found|(?:could not|cannot) find (?:the |a )?conversation)\b',
))


class RelocateError(ValueError):
    def __init__(self, code: str, *, reason: str | None = None):
        super().__init__(code)
        self.code = code
        self.reason = reason


@dataclass(frozen=True, repr=False)
class ClaudeSession:
    process: Process
    shell: Process
    config: Path
    source_env: dict[str, str]
    session: str
    executable: Path | None
    launcher: str
    launcher_identity: dict | None
    launcher_shared_write: bool
    argv: tuple[str, ...] | None
    plugin: str | None


def _ipc_stdio(proc):
    # A stdio server inherits Claude's controlling tty even when neither channel uses it.
    fds = proc / 'fd'
    try:
        if not all(os.readlink(fds / fd).startswith(('pipe:[', 'socket:[')) for fd in ('0', '1')):
            return False
        try:
            stderr = os.readlink(fds / '2')
        except FileNotFoundError:
            return True
        return not stderr.startswith(('/dev/pts/', '/dev/tty'))
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False


def _claude_executable(proc, argv0, *, check_restart):
    try:
        link = os.readlink(proc / 'exe')
        deleted = link.endswith(' (deleted)')
        running = Path(link.removesuffix(' (deleted)'))
        if not running.is_absolute() or running.name not in CLAUDE_EXECUTABLES:
            raise RelocateError('claude_executable_unverified')
        launcher = proc / 'exe'
        if deleted:
            # npm can unlink the running binary while keeping argv[0] as the
            # absolute launcher for the current installation.
            launcher = Path(argv0)
            if launcher.name not in CLAUDE_EXECUTABLES:
                raise RelocateError('claude_executable_unverified')
            if not check_restart:
                return None
            if not launcher.is_absolute():
                raise RelocateError('claude_executable_unverified')
        executable = launcher.resolve(strict=True)
        if executable.name not in CLAUDE_EXECUTABLES:
            raise RelocateError('claude_executable_unverified')
        if deleted:
            info = executable.stat()
            parent = executable.parent.stat()
            allowed_owners = (0, os.getuid())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid not in allowed_owners
                    or info.st_mode & 0o022 or not os.access(executable, os.X_OK)
                    or parent.st_uid not in allowed_owners or parent.st_mode & 0o022):
                raise RelocateError('claude_executable_unverified')
        return executable
    except (OSError, RuntimeError):
        raise RelocateError('claude_executable_unverified') from None


def _launcher_stat(info):
    return dict(device=info.st_dev, inode=info.st_ino, mtime_ns=info.st_mtime_ns, size=info.st_size)


def _shared_write(path, info):
    # On Linux the group bits are the ACL mask when an access ACL is present.
    if not info.st_mode & stat.S_IWGRP:
        return False
    try:
        acl = os.getxattr(path, 'system.posix_acl_access', follow_symlinks=False)
    except OSError:
        return True
    # The mask permits write. Check whether an owning group, named group or
    # named user actually has it. The owner has a separate, unmasked entry.
    user, group_obj, group = 0x02, 0x04, 0x08
    return any(perm & 2 and (tag in (group_obj, group) or tag == user and who != info.st_uid)
               for tag, perm, who in iter_unpack('<HHI', acl[4:]))


def _launcher_identity(entry):
    """Resolve the entry while keeping the lstat evidence realpath discards."""
    allowed_owners = (0, os.getuid())
    pending = deque(('/', *entry.parts[1:]))
    directory = Path('/')
    links = []
    shared = False
    while pending:
        component = pending.popleft()
        if component == '..':
            directory = directory.parent
            continue
        path = directory / component
        info = path.lstat()
        if info.st_uid not in allowed_owners:
            break
        mode = info.st_mode
        if stat.S_ISLNK(mode):
            # Linux ignores permission bits on a symlink. Its containing
            # directories control whether the link can be replaced.
            if len(links) == 40:
                break
            value = os.readlink(path)
            links.append(dict(_launcher_stat(info), path=str(path), destination=value))
            destination = Path(value)
            if destination.is_absolute():
                pending.extendleft(reversed(('/', *destination.parts[1:])))
            else:
                pending.extendleft(reversed(destination.parts))
            continue
        if stat.S_ISDIR(mode):
            if mode & stat.S_IWOTH and not mode & stat.S_ISVTX:
                break
            shared = shared or _shared_write(path, info)
            directory = path
            continue
        if (pending or not stat.S_ISREG(mode) or mode & stat.S_IWOTH
                or not os.access(entry, os.X_OK) or Path(os.path.realpath(entry, strict=True)) != path):
            break
        current = entry.stat()
        target = _launcher_stat(info)
        if _launcher_stat(current) != target or current.st_uid != info.st_uid or current.st_mode != mode:
            break
        target.update(path=str(path), mode=stat.S_IMODE(mode))
        return {'links': links, 'target': target}, shared or _shared_write(path, info)
    raise RelocateError('launcher_unverified')


def _claude_launcher(shell_proc):
    try:
        raw = (shell_proc / 'environ').read_bytes().split(b'\0')
        path = next((os.fsdecode(item[5:]) for item in raw if item.startswith(b'PATH=')), None)
        if path is None:
            raise RelocateError('launcher_unverified')
        for component in path.split(os.pathsep):
            directory = Path(component)
            if not directory.is_absolute():
                directory = (shell_proc / 'cwd').resolve(strict=True) / directory
            entry = directory / 'claude'
            try:
                entry.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if not str(entry).isprintable():
                break
            identity, shared = _launcher_identity(entry)
            return entry, identity, shared
    except (OSError, RuntimeError):
        pass
    raise RelocateError('launcher_unverified')


def _require_launcher_pin(spec):
    if (spec.get('launcher') not in ('wrapped', 'direct') or not isinstance(spec.get('launcher_identity'), dict)
            or not isinstance(spec.get('launcher_shared_write'), bool)):
        raise RelocateError('launcher_unverified')


def _config_root(env):
    home = Path(env.get('HOME', ''))
    if not home.is_absolute():
        raise RelocateError('claude_config_unverified')
    try:
        return claude_config_root(env.get('CLAUDE_CONFIG_DIR') or home / '.claude')
    except RelocationError as error:
        raise RelocateError(str(error)) from None


def _approved_config_env(spec):
    env = spec.get('source_env')
    if (not isinstance(env, dict) or any(not isinstance(value, str) for value in env.values())
            or str(_config_root(env)) != spec.get('config')):
        raise RelocateError('claude_config_unverified')
    return env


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
        return worktree['id'], str(Path(path).resolve(strict=True))

    def endpoint(self, reader, handle):
        rows = self._terminals(reader)
        selected = [row for row in rows if row.get('handle') == handle]
        if len(selected) != 1 or not _identifier(selected[0].get('tabId')):
            raise RelocateError('terminal_unverified')
        listed = selected[0]
        row, endpoint = self._verify_pane(reader, listed)
        if sum(item.get('tabId') == row['tabId'] for item in rows) != 1:
            raise RelocateError('split_tab')
        if (root := listed.get('rootProcessId')) is not None:
            if row.get('rootProcessId') not in (None, root):
                raise RelocateError('terminal_unverified')
            row = dict(row, rootProcessId=root)
        return row, endpoint

    def claude(self, row, endpoint, *, require_idle=True, check_restart=True):
        processes = self.processes()
        matches = []
        for process in processes.values():
            if process.name not in CLAUDE_EXECUTABLES or process.foreground != process.group:
                continue
            bound = self._pane_binding(process.pid, processes, (row,))
            if bound is not None:
                _, binding = bound
                if (process != binding.shell and process.tty == binding.root.tty
                        and process.session == binding.root.session):
                    matches.append((process, binding))
        if len(matches) != 1 or endpoint.agent != 'claude' or not endpoint.path:
            raise RelocateError('claude_process_unverified')
        process, binding = matches[0]
        shell = binding.shell
        if binding.root.foreground != process.group or require_idle and any(
            p.parent == process.pid and p.tty == process.tty and p.session == process.session
            and not _ipc_stdio(self.proc / str(p.pid))
            for p in processes.values()
        ):
            raise RelocateError('session_busy')
        proc = self.proc / str(process.pid)
        if (proc / 'cwd').resolve(strict=True) != Path(endpoint.path).resolve(strict=True):
            raise RelocateError('session_cwd_changed')
        env = {}
        for entry in (proc / 'environ').read_bytes().split(b'\0'):
            key, _, value = os.fsdecode(entry).partition('=')
            if key in _CLAUDE_ENV:
                env[key] = value
        config = _config_root(env)
        session_file = config / 'sessions' / f'{process.pid}.json'
        if session_file.parent.is_symlink() or session_file.is_symlink() or not session_file.is_file():
            raise RelocateError('claude_session_unverified')
        with session_file.open(encoding='utf-8') as handle:
            session = json.loads(handle.read(65536))
        if (session.get('pid') not in (None, process.pid) or not isinstance(session.get('cwd'), str)
                or Path(session['cwd']).resolve(strict=True) != Path(endpoint.path).resolve(strict=True)):
            raise RelocateError('claude_session_unverified')
        if require_idle and session.get('status') != 'idle':
            raise RelocateError('session_busy')
        session_id = session.get('sessionId')
        if not isinstance(session_id, str):
            raise RelocateError('claude_session_unverified')
        if require_idle and (session.get('backgroundTasks') or session.get('activeTool')):
            raise RelocateError('session_busy')
        raw_argv = (proc / 'cmdline').read_bytes().removesuffix(b'\0').split(b'\0')
        argv0, *args = map(os.fsdecode, raw_argv)
        wrapped = binding.root != shell or process.parent != shell.pid or shell.foreground != process.pid
        launcher_kind = 'wrapped' if wrapped else 'direct'
        executable = _claude_executable(proc, argv0, check_restart=check_restart)
        command = used_plugin = launcher_identity = None
        launcher_shared_write = False
        if check_restart:
            launcher, launcher_identity, launcher_shared_write = _claude_launcher(self.proc / str(shell.pid))
            if wrapped:
                try:
                    inner = executable.stat()
                    target = launcher_identity['target']
                    if (target['device'], target['inode']) == (inner.st_dev, inner.st_ino):
                        raise RelocateError('launcher_unverified')
                except OSError:
                    raise RelocateError('launcher_unverified') from None
            try:
                command, used_plugin = claude_startup(
                    (str(launcher), *args), session_id, plugin=env.get('ORCA_CLAUDE_AGENT_VIEW_PLUGIN_DIR'),
                )
            except RelocationError as error:
                raise RelocateError(str(error)) from None
        if not self._pane_binding_unchanged(binding) or self.processes().get(process.pid) != process:
            raise RelocateError('claude_process_unverified')
        return ClaudeSession(process, shell, config, env, session_id, executable, launcher_kind,
                             launcher_identity, launcher_shared_write, command, used_plugin)

    def idle(self, reader, endpoint, *, check_onboarding=False):
        can_resume = endpoint.writable and endpoint.waiting is False
        if not can_resume and not check_onboarding:
            raise RelocateError('session_busy')
        screen = _object(reader.query('terminal', 'read', '--terminal', endpoint.handle,
                                       '--screen', '--limit', '80').get('terminal'))
        tail = screen.get('tail')
        draft = screen.get('draft')
        if (screen.get('source') != 'screen' or screen.get('handle') != endpoint.handle
                or screen.get('status') != 'running' or not isinstance(tail, list)
                or any(not isinstance(line, str) for line in tail)):
            raise RelocateError('session_busy')
        if check_onboarding:
            markers = match_screen('claude', tail, waiting=True)
            if ('trust_wait' in markers or 'authentication_failed' in markers
                    or any(pattern.search(line) for pattern in _CLAUDE_SETUP_PROMPTS for line in tail)):
                raise RelocateError('replacement_onboarding')
        if (not can_resume or screen.get('truncated') is not False
                or screen.get('limited') is True or draft not in (None, '')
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
        observed = self.claude(row, endpoint)
        self.idle(reader, endpoint)
        versions = {}
        for name, executable in (('orca', reader.executable), ('claude', str(observed.executable))):
            output = self.runner([executable, '--version'], timeout=3)
            match = _VERSION.search(output)
            versions[name] = match[1] if match else None
        if not load_playbooks()['P-session-relocate'].supports(versions):
            raise RelocateError('unsupported_version')
        source_path = Path(endpoint.path).resolve(strict=True)
        files = get_adapter('claude').relocation(observed.config, source_path,
                                                Path(destination).resolve(strict=True), observed.session, observed.argv)
        runs = [key for key, run in _runs(reader).items() if run.get('coordinator_handle') == handle]
        if len(runs) > 1:
            raise RelocateError('run_conflict')
        registry = self.registry_identity(reader, endpoint)
        if runs and registry is None:
            raise RelocateError('registry_unverified', reason=self._missing_registry_reason())
        launch_title = row.get('title')
        return {'runtime': reader.runtime_id, 'handle': handle, 'incarnation': endpoint.incarnation,
                'workspace': endpoint.workspace, 'worktree': str(source_path), 'tab': row['tabId'],
                'process': list(observed.process.key), 'shell': list(observed.shell.key),
                'config': str(observed.config), 'source_env': observed.source_env, 'session': observed.session,
                'argv': list(files.argv), 'base_argv': list(files.base_argv),
                'launcher': observed.launcher, 'launcher_identity': observed.launcher_identity,
                'launcher_shared_write': observed.launcher_shared_write,
                'plugin_dir': observed.plugin, 'files': str(files.source),
                'destination': str(files.destination), 'target': worktree, 'target_path': destination,
                'memory': memory_inventory(files.source_memory, files.destination_memory),
                'title': launch_title if (isinstance(launch_title, str) and launch_title.isprintable()
                                          and not launch_title.startswith('-')) else 'Claude',
                'run': runs[0] if runs else None, 'registry': registry}

    def registry_identity(self, reader, endpoint, *, run=None):
        from ..directory import filter_agents, read_directory

        if self.config.directory is None:
            return None
        directory = read_directory(self.config.directory, runner=reader.run, private_binding=True)
        agent = self._registry_agent(reader, endpoint, directory, require_rootorc=run is not None)
        if agent is None:
            return None
        if run is not None:
            if directory.get('unresolved_assignments'):
                raise RelocateError('registry_unverified', reason='unresolved_assignments')
            if not filter_agents([agent], run_key=('orca', reader.runtime_id, run)):
                raise RelocateError('registry_unverified', reason='run_membership_missing')
        return agent['key']

    def _missing_registry_reason(self):
        return 'directory_unconfigured' if self.config.directory is None else 'record_missing'

    @staticmethod
    def _registry_agent(reader, endpoint, directory, *, require_rootorc=False, require_bindings=True):
        if not directory or any(item.get('status') != 'ok' for item in directory['sources']):
            raise RelocateError('registry_unverified', reason='directory_source_error')
        if require_bindings and directory['classification']['status'] != 'ok':
            raise RelocateError('registry_unverified', reason='bindings_error')
        found = [agent for agent in directory['agents']
                 if agent.get('role') != 'retired'
                 and agent.get('orca_binding', {}).get('runtimeId') == reader.runtime_id
                 and agent.get('orca_binding', {}).get('terminalHandle') == endpoint.handle]
        if not found:
            return None
        if len(found) != 1:
            raise RelocateError('registry_unverified', reason='multiple_records')
        agent = found[0]
        if (agent['orca_binding'].get('incarnationId') != endpoint.incarnation
                or agent['orca_binding'].get('worktreeId') != endpoint.workspace
                or agent['worktree_path'] != endpoint.path):
            raise RelocateError('registry_unverified', reason='binding_mismatch')
        if agent['host_status'] != 'local':
            raise RelocateError('registry_unverified', reason='host_not_local')
        if require_rootorc and agent['role'] != 'rootorc':
            raise RelocateError('registry_unverified', reason='role_not_rootorc')
        return agent

    def exit_source(self, spec, request_id):
        reader = self.reader(spec['runtime'])
        row, endpoint = self.endpoint(reader, spec['handle'])
        if spec['registry'] is None or self.registry_identity(reader, endpoint) != spec['registry']:
            raise RelocateError('operator_exit_required')
        observed = self.claude(row, endpoint)
        self.idle(reader, endpoint)
        if (list(observed.process.key) != spec['process'] or list(observed.shell.key) != spec['shell']
                or endpoint.incarnation != spec['incarnation'] or observed.session != spec['session']
                or 'terminal.prompt-delivery.v1' not in reader.capabilities):
            raise RelocateError('exit_unverified')
        latest_row, latest = self.endpoint(reader, endpoint.handle)
        if (latest != endpoint or latest_row['tabId'] != spec['tab']
                or self.processes().get(observed.process.pid) != observed.process):
            raise RelocateError('exit_unverified')
        sent = _object(reader.query('terminal', 'send', '--terminal', endpoint.handle, '--text', '/exit',
                                    '--enter', '--retry-request', request_id).get('send'))
        prompt = sent.get('prompt') or {}
        if (sent.get('accepted') is not True or prompt.get('provider') == 'old-host'
                or prompt.get('processIncarnation') != endpoint.incarnation):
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
        if (process is not None and list(process.key) == spec['process']) or shell.foreground != shell.group:
            return False
        return self._exclusive_shell(row, processes, shell)

    def _exclusive_shell(self, row, processes, shell):
        bound = self._pane_binding(shell.pid, processes, (row,))
        if bound is None:
            return False
        _, binding = bound
        return binding.root == binding.shell == shell and self._pane_binding_unchanged(binding)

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
        row, endpoint = self.endpoint(reader, handle)
        if (endpoint.workspace != spec['target'] or
                terminal.get('incarnationId', endpoint.incarnation) != endpoint.incarnation):
            raise RelocateError('launch_result_unknown')
        processes = self.processes()
        shells = []
        for process in processes.values():
            try:
                if self._shell_matches(process, row):
                    shells.append(process)
            except (FileNotFoundError, ProcessLookupError):
                continue
        if len(shells) != 1:
            raise RelocateError('launch_result_unknown')
        if not self._exclusive_shell(row, processes, shells[0]):
            raise RelocateError('launch_result_unknown')
        return {'handle': handle, 'incarnation': endpoint.incarnation, 'shell': list(shells[0].key)}

    def _replacement_endpoint(self, reader, spec, replacement):
        row, endpoint = self.endpoint(reader, replacement['handle'])
        if (endpoint.workspace != spec['target'] or endpoint.incarnation != replacement['incarnation']
                or not endpoint.path or Path(endpoint.path).resolve(strict=True) != Path(spec['target_path'])):
            raise RelocateError('replacement_changed')
        return row, endpoint

    def replacement_ready(self, spec, replacement):
        reader = self.reader(spec['runtime'])
        row, endpoint = self._replacement_endpoint(reader, spec, replacement)
        try:
            self.idle(reader, endpoint, check_onboarding=True)
            observed = self.claude(row, endpoint)
        except RelocateError as error:
            if str(error) in ('claude_process_unverified', 'claude_session_unverified', 'session_busy'):
                return False
            raise
        if (observed.session != spec['session'] or str(observed.config) != spec['config']
                or observed.source_env != spec['source_env']
                or tuple(spec['base_argv']) != observed.argv or list(observed.shell.key) != replacement['shell']
                or observed.launcher != spec['launcher'] or observed.launcher_identity != spec['launcher_identity']
                or observed.launcher_shared_write != spec['launcher_shared_write']
                or spec['plugin_dir'] is not None and spec['plugin_dir'] != observed.plugin):
            raise RelocateError('resume_identity_changed')
        return True

    def rebind(self, spec, replacement, request_id, *, pid):
        from .coordination import (
            bind_registry, bind_run, registry_binding, registry_matches, registry_record, terminal_metadata,
        )
        from ..registry.collect import parse_agent_argv

        reader = self.reader(spec['runtime'])
        row, endpoint = self._replacement_endpoint(reader, spec, replacement)
        old = dict(runtimeId=spec['runtime'], terminalHandle=spec['handle'],
                   incarnationId=spec['incarnation'], worktreeId=spec['workspace'],
                   worktreePath=spec['worktree'])
        if spec['registry'] is not None:
            registry = registry_record(self.config.directory, spec['registry'], reader)
            previous_host = (registry.get('binding_diagnostics') or {}).get('executionHostId')
            new = registry_binding(reader, row, endpoint, previous_host=previous_host)
            if not registry_matches(registry, old) and not registry_matches(registry, new):
                raise RelocateError('registry_binding_conflict')
        if spec['run'] is not None:
            caller = self.terminal(pid, spec['runtime'])
            if not caller or tuple(caller[:2]) != (endpoint.handle, endpoint.incarnation):
                return False
            bind_run(reader, spec['run'], spec['handle'], endpoint.handle, request_id)
        if spec['registry'] is not None:
            _, model, effort = parse_agent_argv(spec['base_argv'])
            bind_registry(self.config.directory, spec['registry'], reader, old, new, 'claude',
                          metadata=terminal_metadata(row, model=model, effort=effort))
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

    def bindings_verified(self, spec, replacement):
        from .coordination import registry_matches, registry_record, run_record

        reader = self.reader(spec['runtime'])
        _, endpoint = self._replacement_endpoint(reader, spec, replacement)
        if spec['run'] and run_record(reader, spec['run']).get('coordinator_handle') != endpoint.handle:
            return False
        if spec['registry']:
            current = registry_record(self.config.directory, spec['registry'], reader)
            return registry_matches(current, {'runtimeId': spec['runtime'], 'terminalHandle': endpoint.handle,
                                              'incarnationId': endpoint.incarnation,
                                              'worktreeId': spec['target'], 'worktreePath': spec['target_path']})
        return True

    def rollback_target(self, spec, replacement):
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
        inventory = reader.query('terminal', 'list', '--limit', '1000')
        terminals = _rows(inventory.get('terminals'))
        if (inventory.get('truncated') is not False or inventory.get('totalCount', len(terminals)) != len(terminals)
                or (inventory.get('hostScope') or {}).get('omittedHostIds')):
            raise RelocateError('replacement_unverified')
        rows = [row for row in terminals if row.get('handle') == replacement['handle']]
        row, endpoint = self._replacement_endpoint(reader, spec, replacement) if rows else (None, None)
        processes = self.processes()
        shell_pid, shell_start = replacement['shell']
        shell = processes.get(shell_pid)
        if any(process.pid != shell_pid and process.session == shell_pid and process.tty
               for process in processes.values()):
            return False
        if not rows:
            if any(process.pid != shell_pid and env.get('ORCA_TERMINAL_HANDLE') == replacement['handle']
                   for process, env in session_leaders(processes, self.environment)):
                return False
            return shell is None or shell.key != (shell_pid, shell_start)
        if (shell is None or shell.key != (shell_pid, shell_start) or not self._exclusive_shell(row, processes, shell)
                or shell.foreground != shell.group):
            return False
        reader.query('terminal', 'close', '--terminal', endpoint.handle, '--tab')
        return not any(r.get('tabId') == row['tabId'] for r in self._terminals(reader))


def _checked_actor(record, host, pid, *, applying=False):
    spec = record['spec']
    operator = host.operator(pid, spec['runtime'])
    terminal = operator[1:3] if operator else host.terminal(pid, spec['runtime'])
    if applying and terminal and terminal[0] == spec['handle']:
        raise RelocateError('self_relocation')
    if operator:
        return
    replacement = record.get('replacement')
    if terminal and (list(terminal[:2]) == record['approval']['endpoint'] or
                     replacement and tuple(terminal[:2]) == (replacement['handle'], replacement['incarnation'])):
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


def _memory_target(destination, relative):
    target = destination / relative
    bounded = [target, *(p for p in target.parents if p == destination or p.is_relative_to(destination))]
    if any(path.is_symlink() for path in bounded):
        raise RelocateError('memory_path_unverified')
    collision = target.exists() or any(path.exists() and not path.is_dir() for path in bounded[1:])
    return target, collision


def memory_inventory(source, destination):
    files = []
    conflicts = []
    if source.is_symlink() or destination.is_symlink():
        raise RelocateError('memory_path_unverified')
    for path in sorted(source.rglob('*')):
        if path.is_symlink():
            raise RelocateError('memory_path_unverified')
        if path.is_file():
            relative = path.relative_to(source).as_posix()
            files.append(relative)
            if _memory_target(destination, relative)[1]:
                conflicts.append(relative)
    return {'files': files, 'conflicts': conflicts}


def _memory(store, record, source, destination):
    created = record.setdefault('memory', {})
    conflicts = record.setdefault('memory_conflicts', [])
    planned = record['spec']['memory']
    current = memory_inventory(source, destination)
    if (current['files'] != planned['files']
            or set(current['conflicts']) - created.keys() != set(planned['conflicts'])):
        raise RelocateError('plan_changed')
    for relative in current['files']:
        if relative in created:
            continue
        target, collision = _memory_target(destination, relative)
        if collision != (relative in planned['conflicts']):
            raise RelocateError('plan_changed')
        if collision:
            if relative not in conflicts:
                conflicts.append(relative)
            continue
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            _copy(source / relative, target)
        except FileExistsError:
            raise RelocateError('plan_changed') from None
        created[relative] = [*_inode(target), _file_digest(target)]
        store.save(record)
    store.save(record)


@contextmanager
def _relocation_locked(store, plan_id):
    from ..daemon.service import private_lock

    with store.locked(plan_id) as record, ExitStack() as locks:
        spec = record['spec']
        for field in ('session', 'target'):
            digest = sha256(json.dumps((field, spec['runtime'], spec[field])).encode()).hexdigest()
            locks.enter_context(private_lock(store.root / ('relocation-' + digest + '.lock'), blocking=False))
        yield record


def execute(store, plan_id, host, *, pid):
    from uuid import NAMESPACE_OID, uuid5

    with _relocation_locked(store, plan_id) as record:
        if record['phase'] in ('relocated', 'rolled_back'):
            return record['phase']
        store.require(record)
        _checked_actor(record, host, pid, applying=True)
        if record['phase'] == 'replacement_onboarding':
            return record['phase']
        spec = record['spec']
        _require_launcher_pin(spec)
        _approved_config_env(spec)
        source, target = Path(spec['files']), Path(spec['destination'])

        def phase(value):
            record['phase'] = value
            store.save(record)

        def request(step):
            return str(uuid5(NAMESPACE_OID, f'{plan_id}:{step}'))

        def replacement_blocker():
            try:
                return None if host.replacement_ready(spec, record['replacement']) else 'waiting_for_resume'
            except RelocateError as error:
                if str(error) != 'replacement_onboarding':
                    raise
                phase('replacement_onboarding')
                return record['phase']

        if record['phase'] == 'planned':
            try:
                current = host.inspect(spec['handle'], 'id:' + spec['target'])
            except RelocateError as error:
                if str(error) == 'launcher_unverified':
                    raise RelocateError('launcher_changed') from None
                raise
            if current['launcher_identity'] != spec['launcher_identity']:
                raise RelocateError('launcher_changed')
            if current != spec:
                raise RelocateError('plan_changed')
            _backup(source, store.root / (plan_id + '.pre-exit'))
            phase('exit_pending')
            if spec['registry'] is not None:
                host.exit_source(spec, request('exit'))
            else:
                return 'operator_exit_required'
        if record['phase'] == 'exit_pending':
            if not host.source_exited(spec):
                return 'waiting_for_exit' if spec['registry'] is not None else 'operator_exit_required'
            if memory_inventory(source.parent / 'memory', target.parent / 'memory') != spec['memory']:
                raise RelocateError('plan_changed')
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
            if blocker := replacement_blocker():
                return blocker
            store.require(record)
            phase('rebind_pending')
            if not host.rebind(spec, record['replacement'], request('bind'), pid=pid):
                return 'continue_from_replacement'
            phase('close_pending')
        if record['phase'] == 'close_pending':
            store.require(record)
            if blocker := replacement_blocker():
                return blocker
            if not host.bindings_verified(spec, record['replacement']):
                raise RelocateError('binding_changed')
            host.close_source(spec)
            phase('relocated')
        return record['phase']


def rollback(store, plan_id, host, *, pid):
    with _relocation_locked(store, plan_id) as record:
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
                path, _ = _memory_target(destination.parent / 'memory', relative)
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
    replacement = record['replacement']
    if (not caller or tuple(caller[:2]) != (replacement['handle'], replacement['incarnation'])
            or list(caller[2]) != replacement['shell']
            or Path.cwd().resolve(strict=True) != Path(spec['target_path'])):
        raise RelocateError('target_unverified')
    _require_launcher_pin(spec)
    if host.terminal(pid, spec['runtime']) != caller:
        raise RelocateError('target_unverified')
    source_env = _approved_config_env(spec)
    env = {name: value for name, value in os.environ.items() if name not in _CLAUDE_ENV}
    env.update((name, source_env[name]) for name in _CLAUDE_ENV if name in source_env)
    argv = list(spec['argv'])
    if spec['plugin_dir'] is not None:
        argv.extend(('--plugin-dir', spec['plugin_dir']))
    # Reopen the current approval and recheck the target shell's PATH at exec.
    store.require(store.read(plan_id))
    try:
        launcher, identity, shared = _claude_launcher(host.proc / str(replacement['shell'][0]))
    except RelocateError:
        raise RelocateError('launcher_changed') from None
    if (str(launcher) != argv[0] or identity != spec['launcher_identity']
            or shared != spec['launcher_shared_write']):
        raise RelocateError('launcher_changed')
    os.execve(argv[0], argv, env)
