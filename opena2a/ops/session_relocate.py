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
        if shell.foreground != process.group or any(p.parent == process.pid and p.tty == process.tty
                                                    for p in processes.values()):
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
