"""Collect private registry metadata from a fenced Orca runtime and local panes."""

import json
import os
from pathlib import Path
import re
import sys
import tomllib

from ..catalog.inventory import EFFORTS, valid_model_id
from ..daemon.orca import RegistryConfig, RuntimeReader
from ..ops.agy_switch_host import _claims_pane, _parent_chain, default_home, process_chain, read_process, session_leaders
from ..platform_compat import private_owner_ok
from ..runner import CommandError, run_command
from .schema import (
    BOOL_DIAGNOSTICS, LIFTED, TERMINAL_ID, RegistryError, binding_fields, complete_binding,
    endpoint, normalize_brand, required_text,
)


_PROVIDERS = {
    'agy': 'antigravity', 'antigravity': 'antigravity', 'claude': 'claude', 'codex': 'codex',
    'grok': 'grok', 'cursor-agent': 'cursor', 'agent': 'cursor',
}
_SHORT_FLAGS = {
    '-m': '--model', '-c': '--config', '-a': '--ask-for-approval', '-s': '--sandbox', '-C': '--cd',
}
_VALUE_FLAGS = frozenset({
    '--model', '--effort', '--config', '--permission-mode', '--sandbox', '--ask-for-approval',
    '--output-format', '--input-format', '--conversation', '--cwd', '--cd', '--profile', '--settings',
    '--agent', '--session-id', '--add-dir', '--plugin-dir', '--resume',
})
_SWITCHES = frozenset({
    '--dangerously-skip-permissions', '--dangerously-bypass-approvals-and-sandbox', '--full-auto',
    '--allow-dangerously-skip-permissions', '--no-alt-screen', '--continue', '--last',
    '--yolo', '--no-interactive', '--login', '--bare',
})
_IDENTIFIERS = (*TERMINAL_ID[:5], 'ptyId')
_OBSERVATION_LIMIT = '1000'
_EMPTY_PROCESS = (None, None, None)
_PROC = Path('/proc')
_ENV_LIMIT = 64 * 1024
_PANE_MARKERS = (b'ORCA_TERMINAL_HANDLE', b'ORCA_PANE_KEY', b'ORCA_AGENT_PANE')
_MODEL_HEADER = re.compile(r'^\[([^\[\]()\r\n]+) \(([A-Za-z]+)\)\]')
_SESSION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')
_UUID = r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
_AGY_FD_PRESENCE = re.compile(rf'/presence/{_UUID}\.lock$', re.IGNORECASE)
_AGY_FD_CONV = re.compile(rf'/conversations/{_UUID}\.db$', re.IGNORECASE)
_GROK_FD_SESSION = re.compile(rf'/sessions/[^/]+/{_UUID}/events\.jsonl$', re.IGNORECASE)
_CODEX_FD_LOCK = re.compile(rf'/thread-writer-locks/{_UUID}\.lock$', re.IGNORECASE)
_CODEX_FD_ROLLOUT = re.compile(rf'/rollout-[^/]*-{_UUID}\.jsonl$', re.IGNORECASE)


def _valid_session_id(value):
    return value if isinstance(value, str) and _SESSION_ID.fullmatch(value) else None


def _text(value):
    return value if isinstance(value, str) and value.strip() and '\0' not in value else None


def _title_metadata(*titles):
    for title in titles:
        match = _MODEL_HEADER.match(_text(title) or '')
        if match:
            model = '-'.join(match[1].lower().split())
            effort = match[2].lower()
            if valid_model_id(model) and effort in EFFORTS:
                return model, effort
    return None, None


def _config_metadata(brand):
    try:
        if brand == 'codex':
            with (default_home() / '.codex' / 'config.toml').open('rb') as handle:
                config = tomllib.load(handle)
        else:
            config = json.loads((default_home() / '.claude' / 'settings.json').read_text(encoding='utf-8'))
    except (KeyError, OSError, ValueError, RecursionError):
        return None, None
    if not isinstance(config, dict):
        return None, None
    model = config.get('model')
    effort = config.get('model_reasoning_effort') if brand == 'codex' else None
    return model if valid_model_id(model) else None, effort if effort in EFFORTS else None


def parse_agent_argv(argv):
    """Return (brand, model, effort), stopping before unclassified positional data."""
    if not argv:
        return _EMPTY_PROCESS
    command = Path(argv[0]).name
    start = 1
    if command in ('node', 'nodejs') and len(argv) > 1 and Path(argv[1]).name in ('codex', 'codex.js'):
        command, start = 'codex', 2
    brand = _PROVIDERS.get(command)
    if brand is None:
        return _EMPTY_PROCESS

    model = effort = None
    effort_set = False
    tokens = iter(argv[start:])
    for token in tokens:
        if not token.startswith('-') or token in ('-', '--'):
            break
        flag, equals, value = token.partition('=')
        flag = _SHORT_FLAGS.get(flag, flag)
        if brand == 'codex' and flag == '--managed-daemon':
            return _EMPTY_PROCESS
        if flag == '--effort':
            effort_set = True
        if flag in _SWITCHES:
            continue
        if flag not in _VALUE_FLAGS:
            if equals and flag.startswith('--'):
                continue
            break
        if not equals:
            value = next(tokens, '')
            if not value or value.startswith('-'):
                break
        if flag == '--model':
            model = value
        elif flag == '--effort':
            effort = value
        elif flag == '--config' and brand == 'codex':
            setting, separator, configured = value.partition('=')
            if separator and setting in ('model', 'model_reasoning_effort'):
                configured = configured.strip()
                if len(configured) >= 2 and configured[0] == configured[-1] and configured[0] in ('"', "'"):
                    configured = configured[1:-1]
                if setting == 'model':
                    model = configured
                else:
                    effort, effort_set = configured, True

    if not valid_model_id(model, allow_space=False):
        model = None
    if brand == 'antigravity' and model and not effort_set:
        prefix, _, suffix = model.rpartition('-')
        if suffix in EFFORTS and valid_model_id(prefix, allow_space=False):
            model, effort = prefix, suffix
    return brand, model, effort if effort in EFFORTS else None


def _read_argv(path):
    with (path / 'cmdline').open('rb') as handle:
        data = handle.read(65537)
    if not data or len(data) > 65536 or not data.endswith(b'\0'):
        return ()
    return tuple(os.fsdecode(token) for token in data[:-1].split(b'\0'))


def _owned_process(path):
    if not private_owner_ok(path.stat()):
        raise PermissionError
    return read_process(path)


def _process_snapshot(proc):
    processes = {}
    for path in proc.iterdir():
        if path.name.isdecimal():
            try:
                process = _owned_process(path)
            except (OSError, ValueError, IndexError):
                continue
            processes[process.pid] = process
    return processes


def _pane_markers(process, proc):
    path = proc / str(process.pid)
    try:
        if _owned_process(path) != process:
            return {}
        with (path / 'environ').open('rb') as handle:
            data = handle.read(_ENV_LIMIT + 1)
        if len(data) > _ENV_LIMIT or not data.endswith(b'\0') or _owned_process(path) != process:
            return {}
    except (OSError, ValueError, IndexError):
        return {}

    # Decode only the three pane markers. Other entries stay in this bounded buffer.
    markers = {}
    start = 0
    while start < len(data):
        end = data.index(b'\0', start)
        for key in _PANE_MARKERS:
            prefix = key + b'='
            if data.startswith(prefix, start, end):
                name = key.decode('ascii')
                if name in markers:
                    return {}
                markers[name] = os.fsdecode(data[start + len(prefix):end])
                break
        start = end + 1
    return markers


def _pane_leader(terminal, proc):
    try:
        processes = _process_snapshot(proc)
    except OSError:
        return None
    matches = {process.pid: process for process, markers in
               session_leaders(processes, lambda process: _pane_markers(process, proc))
               if _claims_pane(markers, terminal)}
    # A nested tool PTY can inherit the same markers as the outer pane shell.
    roots = [process for process in matches.values()
             if (chain := _parent_chain(process, processes))
             and not any(parent.pid in matches for parent in chain[1:])]
    return roots[0] if len(roots) == 1 else None


def _foreground_agent(root_pid, brand, *, proc, expected_start):
    """Read a same-UID foreground process in the supplied pane's tty session."""
    if type(root_pid) is not int or root_pid <= 0:
        return None
    try:
        root_path = proc / str(root_pid)
        root = _owned_process(root_path)
        if (root.pid != root.session or not root.tty or root.foreground <= 0
                or expected_start is not None and root.start != expected_start):
            return None
        processes = _process_snapshot(proc)

        matches = []
        for process in processes.values():
            if (process.tty, process.session, process.group, process.foreground) != (
                    root.tty, root.session, root.foreground, root.foreground):
                continue
            chain = process_chain(process, processes)
            if not chain or chain[-1].key != root.key:
                continue
            path = proc / str(process.pid)
            if _owned_process(path) != process:
                continue
            identity = parse_agent_argv(_read_argv(path))
            if _owned_process(path) == process and identity[0] and (brand is None or brand == identity[0]):
                matches.append((process, chain, identity))
        if not matches:
            return None
        # A provider wrapper and its native child can both advertise the same brand.
        newest = max(matches, key=lambda item: len(item[1]))
        if any(item[0] not in newest[1] or item[2][0] != newest[2][0] for item in matches):
            return None
        if _owned_process(root_path) == root and _owned_process(proc / str(newest[0].pid)) == newest[0]:
            return newest[0], newest[2]
    except (OSError, ValueError, IndexError):
        pass
    return None


def parse_agent_session_id(argv, brand=None):
    """Extract a CLI session/conversation ID from a verified agent argv, if explicitly passed."""
    if not argv:
        return None
    command = Path(argv[0]).name
    start = 1
    if command in ('node', 'nodejs') and len(argv) > 1 and Path(argv[1]).name in ('codex', 'codex.js'):
        command, start = 'codex', 2
    detected = _PROVIDERS.get(command)
    brand = brand or detected
    if brand is None or (detected is not None and detected != brand):
        return None
    flags = {
        'antigravity': ('--conversation',),
        'claude': ('--resume', '--session-id'),
        'grok': ('--resume',),
    }.get(brand, ())
    tokens = list(argv[start:])
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == '--':
            break
        if token.startswith('-'):
            flag, equals, value = token.partition('=')
            flag = _SHORT_FLAGS.get(flag, flag)
            if flag in flags:
                if not equals:
                    if index + 1 >= len(tokens):
                        return None
                    value = tokens[index + 1]
                return _valid_session_id(value)
            if not equals and flag in _VALUE_FLAGS:
                index += 2
                continue
            index += 1
            continue
        if brand == 'codex' and token == 'resume' and index + 1 < len(tokens):
            candidate = tokens[index + 1]
            if not candidate.startswith('-'):
                return _valid_session_id(candidate)
        break
    return None


def _fd_targets(path):
    targets = []
    try:
        for entry in (path / 'fd').iterdir():
            try:
                targets.append(os.readlink(entry))
            except OSError:
                continue
    except OSError:
        return ()
    return targets


def _proc_env_value(path, *names):
    try:
        with (path / 'environ').open('rb') as handle:
            data = handle.read(_ENV_LIMIT + 1)
    except OSError:
        return {}
    if len(data) > _ENV_LIMIT or not data.endswith(b'\0'):
        return {}
    values = {}
    for entry in data[:-1].split(b'\0'):
        key, sep, raw = entry.partition(b'=')
        if not sep:
            continue
        decoded = key.decode('ascii', 'ignore')
        if decoded in names and decoded not in values:
            values[decoded] = os.fsdecode(raw)
    return values


def _claude_session_id(path, pid):
    env = _proc_env_value(path, 'CLAUDE_CONFIG_DIR', 'HOME')
    if env.get('CLAUDE_CONFIG_DIR') and Path(env['CLAUDE_CONFIG_DIR']).is_absolute():
        config = Path(env['CLAUDE_CONFIG_DIR'])
    elif env.get('HOME') and Path(env['HOME']).is_absolute():
        config = Path(env['HOME']) / '.claude'
    else:
        config = default_home() / '.claude'
    session_file = config / 'sessions' / f'{pid}.json'
    try:
        if session_file.parent.is_symlink() or session_file.is_symlink() or not session_file.is_file():
            return None
        with session_file.open(encoding='utf-8') as handle:
            payload = json.loads(handle.read(65536))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get('pid') not in (None, pid):
        return None
    return _valid_session_id(payload.get('sessionId'))


def read_pane_session_id(root_pid, brand, *, proc=_PROC, expected_start=None):
    """Read the provider CLI session/conversation ID from a verified local foreground agent."""
    agent = _foreground_agent(root_pid, brand, proc=proc, expected_start=expected_start)
    if agent is None:
        return None
    process, identity = agent
    detected_brand = identity[0]
    path = proc / str(process.pid)
    session_id = None
    try:
        if detected_brand == 'claude':
            session_id = _claude_session_id(path, process.pid)
        elif detected_brand == 'antigravity':
            targets = _fd_targets(path)
            for pattern in (_AGY_FD_PRESENCE, _AGY_FD_CONV):
                found = sorted({match[1] for target in targets if (match := pattern.search(target))})
                if len(found) == 1:
                    session_id = _valid_session_id(found[0])
                    break
        elif detected_brand == 'grok':
            targets = _fd_targets(path)
            found = sorted({match[1] for target in targets if (match := _GROK_FD_SESSION.search(target))})
            if len(found) == 1:
                session_id = _valid_session_id(found[0])
        elif detected_brand == 'codex':
            targets = _fd_targets(path)
            for pattern in (_CODEX_FD_LOCK, _CODEX_FD_ROLLOUT):
                found = sorted({match[1] for target in targets if (match := pattern.search(target))})
                if len(found) == 1:
                    session_id = _valid_session_id(found[0])
                    break
        if session_id is None:
            session_id = parse_agent_session_id(_read_argv(path), detected_brand)
        if _owned_process(path) != process:
            return None
    except (OSError, ValueError, IndexError):
        return None
    return session_id


def read_pane_metadata(root_pid, brand, *, proc=_PROC, expected_start=None):
    agent = _foreground_agent(root_pid, brand, proc=proc, expected_start=expected_start)
    return agent[1] if agent else _EMPTY_PROCESS


def read_pane_home(terminal, identity):
    """Read only HOME from the verified local foreground process."""
    leader = _pane_leader(terminal, _PROC)
    if leader is None:
        return None
    agent = _foreground_agent(leader.pid, identity[0], proc=_PROC, expected_start=leader.start)
    if agent is None or agent[1] != identity:
        return None
    process = agent[0]
    path = _PROC / str(process.pid)
    try:
        with (path / 'environ').open('rb') as handle:
            data = handle.read(_ENV_LIMIT + 1)
        if len(data) > _ENV_LIMIT or not data.endswith(b'\0') or _owned_process(path) != process:
            return None
        homes = [os.fsdecode(item[5:]) for item in data.split(b'\0') if item.startswith(b'HOME=')]
        if len(homes) == 1 and Path(homes[0]).is_absolute():
            return Path(homes[0]).resolve()
    except (OSError, ValueError, IndexError):
        pass
    return None


def _caller_pane_pid(terminal, *, proc=_PROC):
    """Resolve the outer pane even when the caller is in a nested tool PTY."""
    if (not _claims_pane(os.environ, terminal)
            or os.environ.get('ORCA_WORKTREE_ID') != terminal['worktreeId']):
        return None
    processes = {}
    caller = pid = os.getpid()
    while pid > 1 and pid not in processes and len(processes) < 64:
        try:
            process = _owned_process(proc / str(pid))
        except (OSError, ValueError, IndexError):
            break
        if process.pid != pid:
            return None
        processes[pid] = process
        pid = process.parent
    return next((process.pid for process in reversed(_parent_chain(processes.get(caller), processes))
                 if process.pid == process.session and process.tty), None)


def _terminal_binding(runtime, row):
    diag = {key: _text(row.get('handle' if key == 'terminalHandle' else key)) for key in _IDENTIFIERS}
    diag.update((key, row.get(key) if type(row.get(key)) is bool else None) for key in BOOL_DIAGNOSTICS)
    diag.update(runtimeId=runtime, surface='terminal', bindingState='unavailable')
    meta = {column: _text(row.get(key)) for key, column in LIFTED.items()}
    if (diag['connected'] is True and diag['writable'] is True and diag['orphaned'] is False
            and complete_binding(binding_fields(diag, meta))):
        diag['bindingState'] = 'live'
    return diag, meta


def _tabs(layout):
    if isinstance(layout, dict):
        if isinstance(layout.get('tabId'), str) and isinstance(layout.get('title'), str):
            yield layout
        else:
            for child in layout.values():
                yield from _tabs(child)
    elif isinstance(layout, list):
        for child in layout:
            yield from _tabs(child)


def _tab_titles(layouts):
    titles = {}
    for tab in _tabs(layouts):
        tab_id, title = tab['tabId'], tab['title']
        titles[tab_id] = title if titles.get(tab_id, title) == title else None
    return titles


def terminal_projection(agents, worktree_id, tab_id, leaf_id):
    pane = f'{tab_id}:{leaf_id}'
    return [row for row in agents if row.get('kind') == 'terminal'
            and row.get('worktreeId') == worktree_id and row.get('paneKey') == pane]


class OrcaCollector:
    """Reuse the daemon's pinned JSON runtime reader for one topology observation."""

    def __init__(self, environment='local', *, runner=run_command, runtime_id=None):
        self.environment = required_text(environment, 'environment')
        self.reader = RuntimeReader(RegistryConfig(None, environment, runtime_id, b''), runner, b'', budget=120)
        if runner is not run_command and self.reader.executable is None:
            self.reader.executable = 'orca'
        try:
            self.reader.fence()
        except CommandError as error:
            raise RegistryError(error.code) from None
        self.runtime_id = self.reader.runtime_id
        self._worktrees = {}
        self._repos = None
        self._agents = None

    def _query(self, *args):
        try:
            result = self.reader.query(*args)
        except CommandError as error:
            raise RegistryError(error.code) from None
        if result.get('truncated') is True:
            raise RegistryError('orca_topology_incomplete')
        return result

    @staticmethod
    def _rows(result, key):
        rows = result.get(key)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise RegistryError('orca_topology_invalid')
        return rows

    def worktrees(self):
        result = self._query('worktree', 'list', '--limit', _OBSERVATION_LIMIT)
        scope = result.get('hostScope', {})
        if not isinstance(scope, dict):
            raise RegistryError('orca_topology_invalid')
        rows = self._rows(result, 'worktrees')
        self._worktrees = {row['id']: row for row in rows if isinstance(row.get('id'), str)}
        return rows, scope.get('omittedHostIds', [])

    def terminals(self, worktree_id):
        result = self._query('terminal', 'list', '--worktree', worktree_id, '--limit',
                             _OBSERVATION_LIMIT, '--include-visual-layouts')
        terminals = self._rows(result, 'terminals')
        if any(row.get('worktreeId') != worktree_id for row in terminals):
            raise RegistryError('orca_topology_invalid')
        return terminals, result.get('visualLayouts', [])

    def terminal_census(self):
        """Return the handles and tabs present in one runtime-wide terminal list."""
        result = self._query('terminal', 'list', '--limit', _OBSERVATION_LIMIT)
        terminals = self._rows(result, 'terminals')
        scope = result.get('hostScope', {})
        if not isinstance(scope, dict):
            raise RegistryError('orca_topology_invalid')
        if scope.get('omittedHostIds') or result.get('totalCount', len(terminals)) != len(terminals):
            raise RegistryError('orca_topology_incomplete')
        handles = {_text(row.get('handle')) for row in terminals}
        if None in handles:
            raise RegistryError('orca_topology_invalid')
        tabs = {tab for row in terminals if (tab := _text(row.get('tabId')))}
        return handles, tabs

    def _show(self, kind, selector):
        result = self._query(kind, 'show', f'--{kind}', selector)
        row = result.get(kind)
        if not isinstance(row, dict):
            raise RegistryError('orca_topology_invalid')
        return row

    def live(self, row):
        return _terminal_binding(self.runtime_id, row)[0]['bindingState'] == 'live'

    def _check_terminal(self, diag, meta, row):
        other, other_meta = _terminal_binding(self.runtime_id, row)
        if (other['bindingState'] != 'live' or diag['ptyId'] != other['ptyId']
                or endpoint(binding_fields(diag, meta)) != endpoint(binding_fields(other, other_meta))):
            raise RegistryError('orca_terminal_changed')

    def collect_terminal(self, terminal_handle, *, topology=None, include_sources=False):
        shown = self._show('terminal', terminal_handle)
        diag, meta = _terminal_binding(self.runtime_id, shown)
        worktree_id = meta['worktree_id']
        if diag['bindingState'] != 'live' or diag['terminalHandle'] != terminal_handle:
            raise RegistryError('orca_terminal_unverified')
        terminals, layouts = topology if topology is not None else self.terminals(worktree_id)
        matches = [row for row in terminals if row.get('handle') == terminal_handle]
        if len(matches) != 1:
            raise RegistryError('orca_terminal_changed')
        listed = matches[0]
        self._check_terminal(diag, meta, listed)

        workspace = self._worktrees.get(worktree_id) or self._show('worktree', worktree_id)
        if workspace.get('id') != worktree_id:
            raise RegistryError('orca_worktree_changed')
        if self._repos is None:
            self._repos = self._rows(self._query('repo', 'list'), 'repos')
        if self._agents is None:
            self._agents = self._rows(self._query('agent', 'list'), 'agents')
        repos = [repo for repo in self._repos if repo.get('id') == workspace.get('repoId')]
        agents = [row for row in terminal_projection(self._agents, worktree_id, diag['tabId'], diag['leafId'])
                  if row.get('hostId', meta['execution_host_id']) == meta['execution_host_id']]
        agent = agents[0] if len(agents) == 1 else {}
        brand = _text(shown.get('agentIdentity')) or _text(agent.get('agent'))
        brand = normalize_brand(brand) if brand and brand == brand.strip() else None
        brand_source = 'orca' if brand else 'none'
        title = _tab_titles(layouts).get(diag['tabId'])
        session = _text(agent.get('orcaSessionId'))
        model = effort = session_id = None
        local = self.environment == 'local' and meta['execution_host_id'] == 'local'
        if local and sys.platform.startswith('linux'):
            pid = shown.get('ptyPid')
            leader = None
            if type(pid) is not int or pid <= 0 or pid != listed.get('ptyPid'):
                pid = _caller_pane_pid(shown, proc=_PROC)
                if pid is None and shown.get('ptyPid') is None and listed.get('ptyPid') is None:
                    leader = _pane_leader(shown, _PROC)
                    pid = leader.pid if leader else None
            if pid:
                process_brand, model, effort = read_pane_metadata(
                    pid, brand, proc=_PROC, expected_start=leader.start if leader else None)
                session_id = read_pane_session_id(
                    pid, process_brand or brand, proc=_PROC, expected_start=leader.start if leader else None)
                after = self._show('terminal', terminal_handle)
                self._check_terminal(diag, meta, after)
                if shown.get('ptyPid') != after.get('ptyPid'):
                    raise RegistryError('orca_terminal_changed')
                if process_brand and process_brand != brand:
                    brand, brand_source = process_brand, 'cmdline'
        model_source = 'cmdline' if model is not None else 'none'
        effort_source = 'cmdline' if effort is not None else 'none'
        session_id_source = 'process' if session_id is not None else 'none'
        if brand == 'antigravity' and model is None:
            model, title_effort = _title_metadata(agent.get('title'), shown.get('title'))
            if model is not None:
                model_source = 'orca_title'
                if effort is None:
                    effort, effort_source = title_effort, 'orca_title'
        if local and (brand == 'codex' and (model is None or effort is None)
                      or brand == 'claude' and model is None):
            config_model, config_effort = _config_metadata(brand)
            if model is None and config_model is not None:
                model, model_source = config_model, 'config'
            if effort is None and config_effort is not None:
                effort, effort_source = config_effort, 'config'

        project = _text(repos[0].get('displayName')) if len(repos) == 1 else None
        project = project or _text(agent.get('repo'))
        if project is None and meta.get('worktree_path'):
            project = _text(Path(meta['worktree_path']).name)
        data = dict(
            meta, binding_diagnostics=diag, brand=brand, model=model, effort=effort, project=project,
            workspace=_text(agent.get('workspace')) or _text(workspace.get('displayName')),
            branch=_text(shown.get('branch')) or _text(workspace.get('branch')),
            tab_title=title if title is not None else _text(shown.get('title')),
            session_id=session_id,
            orca_session_id=session,
        )
        if include_sources:
            diag['staleReason'] = None
            sources = {key: 'orca' if value is not None else 'none' for key, value in data.items()}
            sources.update(brand=brand_source, model=model_source, effort=effort_source, session_id=session_id_source)
            data.update(communication_ready=bool(agents), collected_sources=sources)
        return data
