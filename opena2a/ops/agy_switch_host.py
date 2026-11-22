"""Local Linux process evidence and Orca adapter for an agy switch."""

from collections import Counter
from dataclasses import asdict, dataclass
from contextlib import closing, contextmanager
from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import sqlite3
import time
from typing import NamedTuple
from uuid import UUID

from ..daemon.delivery import atomic_private_text
from ..daemon.events import event_view, valid_event_id
from ..daemon.orca import (
    RegistryConfig, RuntimeReader, _activity, _endpoint, _identifier, _object,
    _paged_workers, _registry_owners, _rows, _runs, _same_endpoint, _wait, match_screen,
)
from ..daemon.service import LockBusy, load_daemon_config, private_lock, refresh_after_switch
from ..directory import read_directory
from ..paths import config_dir, data_dir
from ..quota.accounts import AccountError, load_accounts
from ..quota.forecast import load_quota_rules
from ..runner import ORCA_MAIL_SENDER_REJECTIONS, ORCA_MAIL_TARGET_REJECTIONS, CommandError, run_command
from ..store import StoreError, open_db, open_db_readonly
from ..timeutil import format_utc
from .agy_draft_input import clean_draft, draft_cli, draft_fits, send_draft
from .agy_switch import Census, Pane, ProxyCheck, SwitchError, agyw_home, conversation_arg, restore_argv
from .agy_switch_accounts import AgyAccounts
from .agy_switch_routes import AgyRouting


_FOLDED_PASTE = re.compile(r'\[Pasted text #\d+ \+(\d+) lines?\]')
_AGY_VERSIONS = ('1.5.13', '1.5.14')
_ORCA_VERSION = '1.4.263'
_COMPOSER_VERSIONS = tuple((version, _ORCA_VERSION) for version in _AGY_VERSIONS)
_AGY_RULE = re.compile(r'─+')
_MENU_NAVIGATION = ('↑/↓', '←/→')
_AGY_DISCLOSURE = re.compile(r'^▸\s+(?:Thought\b|.*\s+\(ctrl\+o to expand\)$)')
_PROXY_ACTIVITY = re.compile(r'^▸\s*\S|\b(?:background (?:task|process)(?:es|s)?|'
                             r'timer running|esc to interrupt|to edit queued messages)\b', re.I)
_PROXY_INPUT = 'terminal.send-approval-guard.v1'
_RESUME = re.compile(r'agy --conversation=([^\s]+)')
_PROMPT_END = re.compile(r'[$#%❯](?= |$)')
_PROMPT_STATUS = (
    re.compile(r'[✓✗✘](?: +\[[0-9]+\])?'),
    re.compile(r'(?:[01]?[0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?'),
)
_EXIT_TIMEOUT = 10


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    group: int
    session: int
    tty: int
    foreground: int
    start: int
    name: str

    @property
    def key(self):
        return self.pid, self.start


@dataclass(frozen=True)
class PaneBinding:
    root: Process
    lineage: tuple[Process, ...]
    shell_lineage: tuple[Process, ...] = ()

    @property
    def shell(self):
        return self.shell_lineage[0] if self.shell_lineage else self.root


def read_process(path):
    lead, _, rest = (path / 'stat').read_text(errors='surrogateescape').rpartition(') ')
    pid, _, name = lead.partition(' (')
    fields = rest.split()
    return Process(int(pid), *(int(value) for value in fields[1:6]), int(fields[19]), name)


def _process_argv(path):
    return tuple(os.fsdecode(part) for part in (path / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0'))


def _open_pidfd(pid):
    if hasattr(os, 'pidfd_open'):
        return os.pidfd_open(pid)
    # Some Python distributions omit the binding even on Linux with pidfd support.
    import ctypes

    opener = ctypes.CDLL(None, use_errno=True).pidfd_open
    opener.argtypes = (ctypes.c_int, ctypes.c_uint)
    opener.restype = ctypes.c_int
    fd = opener(pid, 0)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return fd


def process_chain(process, processes):
    """Find the controlling shell for operations that require foreground tty evidence."""
    chain = []
    tty, session = process.tty, process.session
    while process and process.tty == tty and tty and process.session == session:
        if chain and (process.pid == chain[-1].pid or process.start > chain[-1].start):
            break
        chain.append(process)
        if process.pid == session:
            return tuple(chain)
        process = processes.get(process.parent)
    return ()


def _parent_chain(process, processes):
    """Walk the same-user process snapshot across tty and session boundaries."""
    chain = []
    seen = set()
    while process is not None:
        if process.pid in seen or (chain and process.start > chain[-1].start):
            return ()
        chain.append(process)
        seen.add(process.pid)
        process = processes.get(process.parent)
    return tuple(chain)


def _claims_pane(env, row):
    handle, tab, leaf = row.get('handle'), row.get('tabId'), row.get('leafId')
    pane = env.get('ORCA_PANE_KEY') or env.get('ORCA_AGENT_PANE')
    return (_identifier(handle) and _identifier(tab) and _identifier(leaf)
            and pane == f'{tab}:{leaf}' and env.get('ORCA_TERMINAL_HANDLE') == handle)


def session_leaders(processes, environment):
    for process in processes.values():
        if process.pid != process.session or not process.tty:
            continue
        try:
            yield process, environment(process)
        except (FileNotFoundError, ProcessLookupError):
            continue


def _process_present(processes, key):
    process = processes.get(key[0])
    return process is not None and process.key == key


def _locked_conversation(process_path, home, pid):
    # Accept a single UUID-named agy lock actually held by this process.
    root = home / '.gemini' / 'antigravity-cli'
    found = set()
    for entry in (process_path / 'fd').iterdir():
        try:
            target = Path(os.readlink(entry)).resolve()
            if not target.is_relative_to(root) or target.suffix != '.lock':
                continue
            conversation = str(UUID(target.stem))
            info = (process_path / 'fdinfo' / entry.name).read_text()
            if re.search(rf'^lock:\s+\d+:\s+(?:FLOCK|POSIX)\s+ADVISORY\s+WRITE\s+{pid}\b', info, re.M):
                found.add(conversation)
        except (FileNotFoundError, ValueError):
            continue
    return next(iter(found)) if len(found) == 1 else None


def _state_root(home):
    return home / '.local/share/opena2a'


def _hold_file(home):
    return _state_root(home) / 'agy-switch-hold.json'


def switch_fence(home):
    return private_lock(_state_root(home) / 'agy-operation.lock', blocking=False)


@contextmanager
def launch_fence(home=None, *, isolated=False, maintenance=False):
    # One lock for the default HOME, even when clients override the data directory.
    name = 'agy-isolated-switch.lock' if isolated else 'agy-switch.lock'
    home = (home or default_home()).resolve()
    with private_lock(_state_root(home) / name, blocking=False):
        if not maintenance:
            try:
                hold = json.loads(_hold_file(home).read_text(encoding='utf-8'))
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                raise LockBusy('agy_writeback_blocked') from None
            else:
                if not isolated or not isinstance(hold, dict) or hold.get('scope') != 'default-home':
                    raise LockBusy('agy_writeback_blocked')
        yield


def default_home():
    from pwd import getpwuid

    return Path(getpwuid(os.getuid()).pw_dir).resolve()


class ComposerFrame(NamedTuple):
    state: str
    draft: str | None = None
    top: int | None = None


class InputProbe(NamedTuple):
    state: str
    draft: str | None
    reason: str
    cursor: int | None = None


class ExitShell(NamedTuple):
    conversation: str
    output_revision: str | int | None
    cursor: int
    prompt_prefix: str | None = None


def _shell_prompt_prefix(line, prefix=None):
    if not line.isprintable():
        return None
    if prefix is None:
        end = _PROMPT_END.search(line)
        if end is None:
            return None
        prefix = line[:end.end()]
    if not line.startswith(prefix):
        return None
    suffix = line[len(prefix):]
    status = suffix.strip()
    if not status or (suffix.startswith(' ') and any(pattern.fullmatch(status) for pattern in _PROMPT_STATUS)):
        return prefix
    return None


def _cursor(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,20}', value):
        return int(value)
    return None


def _screen_bound(screen, pane):
    return (screen.get('handle') == pane.handle and screen.get('status') == 'running'
            and screen.get('incarnationId', pane.incarnation) == pane.incarnation)


def composer_state(screen, pane, versions):
    unknown = ComposerFrame('input_unknown')
    if (versions not in _COMPOSER_VERSIONS
            or screen.get('source') != 'screen' or not _screen_bound(screen, pane)):
        return unknown
    lines, rows = screen.get('tail'), screen.get('tailRows')
    if (not isinstance(lines, list) or not 4 <= len(lines) <= 80
            or any(not isinstance(line, str) for line in lines)
            or not isinstance(rows, list) or len(rows) != len(lines)):
        return unknown
    rules = [i for i, line in enumerate(lines) if _AGY_RULE.fullmatch(line)]
    if len(rules) < 2:
        return unknown
    top, bottom = rules[-2:]
    width = len(lines[bottom])
    if bottom <= top + 1 or len(lines[top]) != width:
        return unknown
    for row in rows[top:bottom + 1]:
        if (not isinstance(row, dict) or type(row.get('wrapped')) is not bool
                or type(row.get('trailingSpaces')) is not int or not 0 <= row['trailingSpaces'] <= width):
            return unknown
    if (rows[top]['wrapped'] or rows[top + 1]['wrapped'] or rows[bottom]['wrapped']
            or rows[top]['trailingSpaces'] or rows[bottom]['trailingSpaces']):
        return unknown

    fragments = []
    for i in range(top + 1, bottom):
        line = lines[i] + ' ' * rows[i]['trailingSpaces']
        prefix = '> ' if i == top + 1 else '  '
        if i == top + 1 and line == '>':
            fragments.append('')
            continue
        if not line.startswith(prefix):
            return unknown
        # Orca copies xterm's isWrapped onto the continuation row.
        if fragments and not rows[i]['wrapped']:
            fragments.append('\n')
        fragments.append(line[len(prefix):])

    suffix = lines[bottom + 1:]
    if not suffix:
        return unknown
    draft = ''.join(fragments)
    if 'draft' in screen and screen['draft'] != draft:
        return unknown
    if len(suffix) != 1 or not suffix[0].startswith('? '):
        menu_controls = any(marker in line for line in suffix for marker in _MENU_NAVIGATION)
        if suffix[0].startswith('? ') and not menu_controls:
            return unknown  # Historical frame followed by unrelated output.
        readable = menu_controls and not _FOLDED_PASTE.search(draft)
        return ComposerFrame('menu_open', draft if readable else None, top)
    if _FOLDED_PASTE.search(draft):
        return ComposerFrame('folded_paste', draft, top)
    return ComposerFrame('draft' if draft else 'empty', draft, top)


def _proxy_activity(screen, top):
    if not top:
        return False
    # The queue and activity display abut the composer, so a separate
    # transcript row ends the search. Include any physical wrap of this row.
    start = top - 1
    rows = screen['tailRows']
    while start and isinstance(rows[start], dict) and rows[start].get('wrapped') is True:
        start -= 1
    line = ' '.join(screen['tail'][start:top]).strip()
    return not _AGY_DISCLOSURE.match(line) and bool(_PROXY_ACTIVITY.search(line))


class LocalHost:
    def __init__(self, *, proc=Path('/proc'), runner=run_command, home=None, account_path=None, root=None):
        self.proc = proc
        self.runner = runner
        self.home = (home or default_home()).resolve()
        if home is None and self.home != Path.home().resolve():
            raise SwitchError('default_home_required')
        self.account_path = account_path or config_dir() / 'accounts.toml'
        self.accounts = AgyAccounts(self.home, self.account_path, runner)
        self.agy_versions = {}
        self.exit_shells = {}
        self.refreshed_switches = set()
        self.routing = AgyRouting(self.account_path, runner=self.accounts.tool)
        self.root = root or data_dir() / 'agy-switch'
        self.config = load_daemon_config()
        self.runtime = self.config.runtime_id
        if self.config.environment != 'local':
            raise SwitchError('local_runtime_required')

    def require_target(self, target):
        if not any(account.id == target and account.agent == 'antigravity' and account.tracked
                   for account in load_accounts(self.account_path)):
            raise SwitchError('target_unknown')

    def require_event(self, event_id):
        if not valid_event_id(event_id):
            raise SwitchError('event_unavailable')
        try:
            with closing(open_db_readonly()) as conn:
                view = event_view(conn, event_id)
        except sqlite3.Error:
            raise SwitchError('event_unavailable') from None
        if view is None or view['playbook'] != 'P-agy-global-switch' or view['status'] != 'open':
            raise SwitchError('event_unavailable')
        return {'id': view['id'], 'account': view.get('account')}

    def claim_terminal_continuation(self, event_id):
        if not valid_event_id(event_id):
            return False
        path = self.root / 'events' / (event_id + '.terminal')
        path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            return False
        os.close(fd)
        return True

    def hold_launches(self, plan):
        atomic_private_text(_hold_file(self.home), json.dumps({'plan_id': plan.id, 'scope': plan.scope}))

    def release_launches(self, view, pid):
        if view.get('launches_held') is not True or not view.get('plan_id'):
            raise SwitchError('hold_unverified')
        current = self.reader().runtime_id
        if self.operator(pid, current) is None:
            raise SwitchError('operator_required')
        with launch_fence(self.home, maintenance=True):
            marker = _hold_file(self.home)
            try:
                hold = json.loads(marker.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                raise SwitchError('hold_unverified') from None
            if not isinstance(hold, dict) or hold.get('plan_id') != view['plan_id']:
                raise SwitchError('hold_unverified')
            if self.accounts.active_account() not in (view['target'], view['original']):
                raise SwitchError('hold_unverified')
            marker.unlink()
        return 'hold_released'

    def reader(self, runtime=None):
        config = RegistryConfig(self.config.directory, 'local', self.runtime or runtime, b'')
        reader = RuntimeReader(config, self.runner, b'', budget=60)
        reader.fence()
        self.runtime = reader.runtime_id
        return reader

    def processes(self):
        result = {}
        for path in self.proc.iterdir():
            if not path.name.isdecimal():
                continue
            try:
                if path.stat().st_uid == os.getuid():
                    process = read_process(path)
                    result[process.pid] = process
            except ProcessLookupError:
                continue
            except FileNotFoundError:
                continue
        return result

    def environment(self, process):
        result = {}
        for item in (self.proc / str(process.pid) / 'environ').read_bytes().split(b'\0'):
            key, _, value = item.partition(b'=')
            if key in (b'HOME', b'PATH', b'ORCA_TERMINAL_HANDLE', b'ORCA_PANE_KEY', b'ORCA_AGENT_PANE'):
                result[key.decode()] = os.fsdecode(value)
        return result

    def _shell_matches(self, shell, row):
        if shell.pid != shell.session or not shell.tty:
            return False
        return (_claims_pane(self.environment(shell), row)
                and row.get('rootProcessId') in (None, shell.pid))

    def _terminals(self, reader):
        result = reader.query('terminal', 'list', '--limit', '1000')
        rows = _rows(result.get('terminals'))
        if (result.get('truncated') is not False or result.get('totalCount', len(rows)) != len(rows)
                or (result.get('hostScope') or {}).get('omittedHostIds')):
            raise SwitchError('orca_terminal_incomplete')
        return [row for row in rows if row.get('connected') is True and row.get('orphaned') is False
                and row.get('executionHostId') in ('local', None)]

    def _verify_pane(self, reader, row):
        expected = _endpoint(row)
        detail = _object(reader.query('terminal', 'show', '--terminal', expected.handle).get('terminal'))
        current = _endpoint(detail)
        if (not _same_endpoint(expected, current) or not current.connected
                or any(row.get(key) != detail.get(key) for key in ('tabId', 'leafId', 'ptyId'))):
            raise SwitchError('orca_endpoint_changed')
        return detail, current

    @staticmethod
    def _agent_states(reader):
        agents = reader.query('agent', 'list')
        if agents.get('truncated') is not False:
            raise SwitchError('orca_terminal_incomplete')
        return {(row.get('worktreeId'), row.get('paneKey')): _activity(row.get('state'))
                for row in _rows(agents.get('agents')) if row.get('kind') == 'terminal'}

    def scan(self, *, scope, target, operator_proxy=False):
        reader = self.reader()
        revision = sha256(self.account_path.read_bytes()).hexdigest()
        accounts = load_accounts(self.account_path)
        agyw_homes = {}
        for item in accounts:
            if item.agyw_profile:
                home = agyw_home(self.home, item.agyw_profile)
                if home.resolve() == home:
                    agyw_homes[home] = item.id
        terminals = self._terminals(reader)
        states = self._agent_states(reader)
        codes = set()
        runs = _runs(reader)
        coordinators = {run.get('coordinator_handle') for run in runs.values()}
        dispatched = {}
        for worker in _paged_workers(reader, None, codes, runs=runs):
            resource = worker.get('resource') or {}
            if (worker.get('terminalState') == 'active'
                    and (worker.get('projection') or {}).get('liveness', {}).get('verdict') == 'live'
                    and worker.get('runId') in runs):
                handle = resource.get('terminalHandle')
                if handle in dispatched:
                    codes.add('orca_worker_incomplete')
                dispatch = tuple(worker.get(key) for key in ('dispatchId', 'taskId', 'runId'))
                if all(_identifier(key) for key in dispatch):
                    dispatched[handle] = resource.get('endpointIncarnation'), dispatch
        processes = self.processes()
        panes = []
        unmanaged = set()
        updaters = []
        for process in sorted(processes.values(), key=lambda value: value.pid):
            if process.name != 'agy':
                continue
            home = None
            try:
                raw_home = self.environment(process).get('HOME')
                actual_home = Path(raw_home).resolve() if raw_home and Path(raw_home).is_absolute() else None
                account = agyw_homes.get(actual_home)
                home = 'default' if actual_home == self.home else 'isolated' if account is not None else None
                if home is None:
                    if operator_proxy:
                        unmanaged.add(process.key)
                    else:
                        codes.add('account_home_unknown')
                    continue
                if home == 'isolated' and (scope == 'default-home' or account == target):
                    continue
                path = self.proc / str(process.pid)
                parent = processes.get(process.parent)
                if (not process.tty and parent is not None and parent.name == 'agy'
                        and _process_argv(path)[1:2] == ('--bg-updater',) and read_process(path) == process):
                    updaters.append((process, parent.key, home))
                    continue
                if operator_proxy and home == 'default':
                    bound = self._pane_binding(process.pid, processes, terminals)
                    if bound is None:
                        unmanaged.add(process.key)
                        continue
                    listed, binding = bound
                    root, shell = binding.root, binding.shell
                    row, endpoint = self._verify_pane(reader, listed)
                    if (shell == process or process.tty != root.tty or process.session != root.session
                            or process.foreground <= 0 or endpoint.agent != 'antigravity'
                            or row.get('rootProcessId') not in (None, shell.pid)
                            or not self._pane_binding_unchanged(binding)):
                        unmanaged.add(process.key)
                        continue
                else:
                    chain = process_chain(process, processes)
                    matching = [row for row in terminals if chain and self._shell_matches(chain[-1], row)]
                    if len(matching) != 1 or process.foreground <= 0:
                        codes.add('orca_process_unbound')
                        continue
                    root = shell = chain[-1]
                    row, endpoint = self._verify_pane(reader, matching[0])
                if endpoint.home is not None and endpoint.home != home:
                    if operator_proxy and home == 'default':
                        unmanaged.add(process.key)
                    else:
                        codes.add('account_home_unknown')
                    continue
                argv = _process_argv(path)
                cwd = os.readlink(path / 'cwd')
                if read_process(path) != process:
                    if operator_proxy and home == 'default':
                        unmanaged.add(process.key)
                    else:
                        codes.add('orca_process_changed')
                    continue
                pane_key = endpoint.workspace, f"{row.get('tabId')}:{row.get('leafId')}"
                activity = states.get(pane_key)
                agent_unprojected = operator_proxy and home == 'default' and pane_key not in states
                state = 'idle' if activity == 'idle' and endpoint.waiting is False else 'observe'
                if endpoint.waiting is True and not (row.get('agentWait') or {}).get('source') == 'hook':
                    state = 'blocked'
                conversation = conversation_arg(argv)
                if conversation is None and not any(arg.startswith('--conversation') for arg in argv[1:]):
                    conversation = _locked_conversation(path, actual_home, process.pid)
                if conversation is None and home == 'default':
                    state = 'conversation_unknown'
                if (activity == 'running' or process.foreground != process.group
                        or root.foreground != process.group):
                    state = 'busy'
                observation = (activity, endpoint.waiting, endpoint.last_output_at)
                worker_incarnation, dispatch = dispatched.get(endpoint.handle, (None, None))
                permitted = endpoint.handle not in coordinators and worker_incarnation == endpoint.incarnation
                panes.append(Pane(endpoint.handle, endpoint.incarnation, shell.key, process.key, home,
                                  state, repr(observation), permitted, argv, cwd, conversation,
                                  dispatch if permitted else None, account, agent_unprojected=agent_unprojected))
            except (FileNotFoundError, ProcessLookupError):
                if operator_proxy and home != 'isolated':
                    unmanaged.add(process.key)
                else:
                    codes.add('orca_process_changed')
            except SwitchError as error:
                if not operator_proxy or home != 'default' or str(error) != 'orca_endpoint_changed':
                    raise
                unmanaged.add(process.key)
            except CommandError as error:
                if not operator_proxy or home != 'default' or error.code != 'orca_endpoint_unknown':
                    raise
                unmanaged.add(process.key)
            except (OSError, ValueError, RuntimeError):
                if not operator_proxy or home == 'isolated':
                    raise
                unmanaged.add(process.key)
        duplicates = {handle for handle, count in Counter(pane.handle for pane in panes).items() if count > 1}
        if duplicates:
            for pane in panes:
                if pane.handle in duplicates:
                    if operator_proxy and pane.home == 'default':
                        unmanaged.add(pane.process)
                    else:
                        codes.add('orca_process_unbound')
            if operator_proxy:
                panes = [pane for pane in panes if pane.handle not in duplicates]
        matched = {pane.process for pane in panes}
        for updater, parent, home in updaters:
            if parent not in matched:
                if operator_proxy and home == 'default':
                    unmanaged.add(updater.key)
                else:
                    codes.add('orca_process_unbound')
        if revision != sha256(self.account_path.read_bytes()).hexdigest():
            codes.add('accounts_changed')
        return Census(reader.runtime_id, revision, tuple(panes), tuple(sorted(codes)), len(unmanaged))

    def _pane_binding(self, pid, processes, terminals):
        chain = _parent_chain(processes.get(pid), processes)
        if not chain:
            return None

        environment = cache(self.environment)
        for root in chain:
            if root.pid != root.session or not root.tty:
                continue
            matches = [row for row in terminals if _claims_pane(environment(root), row)]
            if matches:
                break
        else:
            return None
        if len(matches) != 1:
            return None
        row = matches[0]
        handle = row['handle']
        if (sum(item.get('handle') == handle for item in terminals) != 1
                or any(environment(process).get('ORCA_TERMINAL_HANDLE') not in (None, '', handle)
                       for process in chain)):
            return None

        # A wrapper can launch the Agent on its own pty outside the Orca shell's lineage.
        peers = [process for process, env in session_leaders(processes, environment)
                 if process != root and _claims_pane(env, row)]
        if len(peers) > 1:
            return None
        shell = peers[0] if peers else root
        shell_lineage = ()
        if peers:
            shell_lineage = _parent_chain(shell, processes)
            if (not shell_lineage or shell in chain or root.start < shell.start
                    or any(environment(parent).get('ORCA_TERMINAL_HANDLE') for parent in shell_lineage[1:])):
                return None

        if row.get('rootProcessId') not in (None, shell.pid):
            return None
        return row, PaneBinding(root, chain, shell_lineage)

    def _caller(self, pid, runtime):
        reader = self.reader(runtime)
        if reader.runtime_id != runtime:
            return None
        terminals = self._terminals(reader)
        bound = self._pane_binding(pid, self.processes(), terminals)
        if bound is None:
            return None
        row, caller = bound
        detail, endpoint = self._verify_pane(reader, row)
        if (detail.get('rootProcessId') in (None, caller.shell.pid)
                and self._pane_binding_unchanged(caller)):
            return reader, endpoint, caller
        return None

    def _pane_binding_unchanged(self, binding):
        for observed in binding.lineage + binding.shell_lineage:
            current = read_process(self.proc / str(observed.pid))
            if (current.key, current.parent, current.session, current.tty) != (
                observed.key, observed.parent, observed.session, observed.tty,
            ):
                return False
        return True

    def terminal(self, pid, runtime):
        try:
            binding = self._caller(pid, runtime)
            if binding is not None:
                _, endpoint, caller = binding
                return endpoint.handle, endpoint.incarnation, caller.root.key
        except (OSError, ValueError, CommandError):
            return None
        return None

    def operator(self, pid, runtime):
        if self.config.directory is None:
            return None
        try:
            binding = self._caller(pid, runtime)
            if binding is None:
                return None
            reader, endpoint, caller = binding
            runs = _runs(reader)
            if not any(run.get('coordinator_handle') == endpoint.handle for run in runs.values()):
                return None
            directory = read_directory(self.config.directory, runner=reader.run, private_binding=True)
            codes = set()
            owners = _registry_owners(reader, reader.config, directory, runs, {endpoint.handle: endpoint}, codes,
                                      coordinator_handle=endpoint.handle)
            if codes or not owners or any(owner.endpoint != endpoint for owner in owners.values()):
                return None
            identities = {owner.canonical for owner in owners.values()}
            if len(identities) == 1 and self._pane_binding_unchanged(caller):
                return identities.pop(), endpoint.handle, endpoint.incarnation, caller.root.key
        except (OSError, ValueError, CommandError):
            return None
        return None

    def _bound_terminal(self, reader, pane, *, require_foreground=False):
        listed = [row for row in self._terminals(reader) if row.get('handle') == pane.handle]
        if len(listed) != 1:
            raise SwitchError('orca_endpoint_changed')
        row, endpoint = self._verify_pane(reader, listed[0])
        processes = self.processes()
        shell = processes.get(pane.shell[0])
        if (endpoint.incarnation != pane.incarnation or shell is None or shell.key != pane.shell
                or not self._shell_matches(shell, row)):
            raise SwitchError('orca_endpoint_changed')
        if require_foreground:
            bound = self._pane_binding(pane.process[0], processes, listed)
            process = processes.get(pane.process[0])
            if (bound is None or process is None or process.key != pane.process
                    or bound[1].shell != shell or process.tty != bound[1].root.tty
                    or process.session != bound[1].root.session
                    or not self._pane_binding_unchanged(bound[1])):
                raise SwitchError('orca_endpoint_changed')
            if bound[1].root.foreground != process.group or process.foreground != process.group:
                raise SwitchError('waiting_idle')
        return endpoint, shell, processes

    def exited(self, pane):
        if pane.home == 'isolated':
            # The operator can close an isolated pane altogether. A fresh
            # complete census independently checks for replacement sessions.
            return not _process_present(self.processes(), pane.process)
        _, shell, processes = self._bound_terminal(self.reader(), pane)
        return not _process_present(processes, pane.process) and shell.foreground == shell.group

    @staticmethod
    def _read_screen(reader, pane):
        return _object(reader.query('terminal', 'read', '--terminal', pane.handle,
                                    '--screen', '--limit', '80').get('terminal'))

    def _agy_version(self, pane):
        proc = self.proc / str(pane.process[0])
        try:
            if read_process(proc).key != pane.process:
                return None
            version, _ = self._binary_version(proc / 'exe')
            return version if read_process(proc).key == pane.process else None
        except (CommandError, OSError, SwitchError, ValueError):
            return None

    @staticmethod
    def _binary_key(executable):
        stat = executable.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    def _binary_version(self, executable):
        key = self._binary_key(executable)
        if key not in self.agy_versions:
            version = self.accounts.tool([str(executable), '--version'], timeout=5).strip()
            if self._binary_key(executable) != key:
                raise SwitchError('agy_binary_changed')
            self.agy_versions[key] = version
        return self.agy_versions[key], key

    def _composer(self, reader, pane, screen):
        # Orca 1.4.263 omits the screen incarnation. Callers bracket any
        # terminal write with the D44 endpoint and process checks.
        frame = composer_state(screen, pane, (self._agy_version(pane), reader.version))
        if frame.top is not None and match_screen(
                'antigravity', screen['tail'][max(0, frame.top - 8):], waiting=True):
            return ComposerFrame('waiting_confirmation', top=frame.top)
        return frame

    def _proxy_input(self, reader, pane, *, expected=None, restored=False, attested=False, close_menu=None):
        foreground = True
        try:
            endpoint, _, processes = self._bound_terminal(reader, pane, require_foreground=True)
        except SwitchError as error:
            if str(error) != 'waiting_idle':
                raise
            # A busy process still may have a visible folded paste or draft.
            foreground = False
            endpoint, _, processes = self._bound_terminal(reader, pane)
        process = processes.get(pane.process[0])
        if process is None or process.key != pane.process or endpoint.agent != 'antigravity':
            return InputProbe('waiting_idle', None, 'process_binding')
        screen = self._read_screen(reader, pane)
        frame = self._composer(reader, pane, screen)
        state, draft = frame.state, frame.draft
        if endpoint.waiting is True:
            return InputProbe('waiting_confirmation', None, 'endpoint_waiting')
        if state == 'waiting_confirmation':
            return InputProbe(state, None, 'confirmation_marker')
        if (state == 'menu_open' and (draft is None or endpoint.output_revision is None)
                or state == 'folded_paste' and not restored):
            return InputProbe(state, None, state)
        if state == 'input_unknown':
            return InputProbe('waiting_idle', None, state)
        if not foreground:
            return InputProbe('waiting_idle', None, 'not_foreground')
        if not (pane.proxy_idle_candidate or attested and pane.state == 'observe'):
            return InputProbe('waiting_idle', None, 'agent_state')
        if endpoint.waiting is not False:
            return InputProbe('waiting_idle', None, 'endpoint_waiting')
        if not endpoint.writable:
            return InputProbe('waiting_idle', None, 'endpoint_unwritable')
        if _PROXY_INPUT not in reader.capabilities:
            return InputProbe('waiting_idle', None, 'capability_missing')
        if any(child.parent == process.pid for child in processes.values()):
            return InputProbe('waiting_idle', None, 'child_process')
        if _proxy_activity(screen, frame.top):
            return InputProbe('waiting_idle', None, 'activity_marker')
        # Orca can omit a live agy pane from agent list. Require a known
        # output timestamp to corroborate the pinned composer in that case.
        if pane.agent_unprojected and endpoint.last_output_at is None:
            return InputProbe('waiting_idle', None, 'output_unavailable')
        # An expected folded paste is accepted only for the current composer
        # and with the same line count as the bracketed paste.
        fold = _FOLDED_PASTE.fullmatch(draft) if state == 'folded_paste' else None
        matching_fold = (restored and fold and expected is not None and '\n' in expected
                         and int(fold[1]) in (expected.count('\n'), expected.count('\n') + 1))
        if expected is not None and draft != expected and not matching_fold:
            return InputProbe('waiting_idle', None, 'draft_mismatch')
        if not matching_fold and state not in ('empty', 'draft', 'menu_open'):
            return InputProbe('waiting_idle', None, 'input_unknown')
        current, _, processes = self._bound_terminal(reader, pane, require_foreground=True)
        if not _same_endpoint(endpoint, current) or current.agent != 'antigravity':
            return InputProbe('waiting_idle', None, 'endpoint_changed')
        if current.waiting is not False:
            return InputProbe('waiting_idle', None, 'endpoint_waiting')
        if not current.writable:
            return InputProbe('waiting_idle', None, 'endpoint_unwritable')
        if current.output_revision != endpoint.output_revision:
            return InputProbe('waiting_idle', None, 'output_changed')
        if processes.get(process.pid) != process:
            return InputProbe('waiting_idle', None, 'process_changed')
        if any(child.parent == process.pid for child in processes.values()):
            return InputProbe('waiting_idle', None, 'child_process')
        if state == 'menu_open':
            if close_menu is None:
                return InputProbe('menu_open', None, 'menu_closable')
            return close_menu(lambda: self._dismiss_menu(reader, pane, draft)) or InputProbe(
                'menu_open', None, 'menu_open')
        reason = 'idle_without_agent_state' if pane.agent_unprojected else 'idle'
        return InputProbe('idle', draft, reason, _cursor(screen.get('latestCursor')))

    def _dismiss_menu(self, reader, pane, draft):
        try:
            sent = _object(reader.query('terminal', 'send', '--terminal', pane.handle,
                                        '--text', '\x1b').get('send'))
            if sent.get('accepted') is True:
                probe = self._proxy_input(reader, pane, expected=draft)
                if probe.state == 'idle':
                    return probe
        except (CommandError, OSError, SwitchError, UnicodeError):
            pass
        return InputProbe('menu_open', None, 'menu_open')

    def proxy_idle(self, pane, *, close_menu=None):
        try:
            reader = self.reader()
            probe = self._proxy_input(reader, pane, close_menu=close_menu)
            if probe.state == 'idle' and probe.draft:
                if not draft_fits(probe.draft):
                    return ProxyCheck('draft_unreadable', 'draft_unreadable')
                try:
                    draft_cli(reader)
                except SwitchError as error:
                    return ProxyCheck(str(error), str(error))
            return ProxyCheck(probe.state, probe.reason)
        except SwitchError as error:
            reason = {'waiting_idle': 'not_foreground', 'orca_endpoint_changed': 'endpoint_changed'}.get(
                str(error), 'probe_unavailable')
            return ProxyCheck('waiting_idle', reason)
        except (CommandError, OSError, UnicodeError):
            return ProxyCheck('waiting_idle', 'probe_unavailable')

    @staticmethod
    def _exit_shell_key(pane):
        return pane.handle, pane.incarnation, pane.shell

    def _verify_signal_exit(self, reader, pane, cursor, deadline):
        expected = conversation_arg(restore_argv(pane))
        exited = False
        while time.monotonic() < deadline:
            first, shell, processes = self._bound_terminal(reader, pane)
            exited = not _process_present(processes, pane.process)
            if exited and shell.foreground == shell.group:
                output = _object(reader.query('terminal', 'read', '--terminal', pane.handle,
                                              '--cursor', str(cursor), '--limit', '80').get('terminal'))
                oldest = _cursor(output.get('oldestCursor'))
                latest = _cursor(output.get('latestCursor'))
                lines = output.get('tail')
                if (not _screen_bound(output, pane) or output.get('source') != 'stream'
                        or output.get('truncated') is not False or output.get('limited') is not False
                        or oldest is None or latest is None or not oldest <= cursor <= latest
                        or _cursor(output.get('nextCursor')) != latest
                        or not isinstance(lines, list) or any(not isinstance(line, str) for line in lines)):
                    return 'exit_review'
                current, shell, processes = self._bound_terminal(reader, pane)
                if (not _same_endpoint(first, current) or _process_present(processes, pane.process)
                        or shell.foreground != shell.group):
                    return 'exit_review'
                if time.monotonic() >= deadline:
                    break
                if latest > cursor and current.output_revision == first.output_revision:
                    hints = [(index, hit[1]) for index, line in enumerate(lines)
                             if (hit := _RESUME.fullmatch(line.strip()))]
                    if len(hints) != 1 or hints[0][1] != expected:
                        return 'exit_review'
                    next_row = hints[0][0] + 1
                    prefix = _shell_prompt_prefix(lines[next_row]) if next_row < len(lines) else None
                    self.exit_shells[self._exit_shell_key(pane)] = ExitShell(
                        expected, current.output_revision, latest, prefix)
                    return 'exit_sent'
            time.sleep(0.1)
        return 'exit_review' if exited else 'exit_unknown'

    def exit(self, pane, *, remember=None, attested=False, close_menu=None):
        if pane.home != 'default':
            return 'operator_exit'
        reader = self.reader()
        probe = self._proxy_input(reader, pane, attested=attested, close_menu=close_menu)
        if probe.state != 'idle':
            return probe.state
        if probe.cursor is None:
            return 'exit_unverified'
        restore_argv(pane)
        if probe.draft:
            if remember is None or not draft_fits(probe.draft):
                return 'draft_unreadable'
            try:
                draft_cli(reader)
            except SwitchError as error:
                return str(error)
            probe = self._proxy_input(reader, pane, expected=probe.draft, attested=attested,
                                      close_menu=close_menu)
            if probe.state != 'idle':
                return probe.state
            if probe.cursor is None:
                return 'exit_unverified'
        try:
            fd = _open_pidfd(pane.process[0])
        except (OSError, AttributeError, OverflowError):
            return 'exit_unverified'
        try:
            proc = self.proc / str(pane.process[0])
            try:
                process = read_process(proc)
                if process.key != pane.process or process.name != 'agy' or process.foreground != process.group:
                    return 'exit_unverified'
            except (OSError, ValueError):
                return 'exit_unverified'
            if probe.draft:
                remember(clean_draft(probe.draft))
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            self.exit_shells.pop(self._exit_shell_key(pane), None)
            deadline = time.monotonic() + _EXIT_TIMEOUT
            try:
                signal.pidfd_send_signal(fd, signal.SIGTERM)
                if not poller.poll(max(0, int((deadline - time.monotonic()) * 1000))):
                    return 'exit_unknown'
            except (OSError, AttributeError):
                return 'exit_unknown'
            try:
                return self._verify_signal_exit(reader, pane, probe.cursor, deadline)
            except (CommandError, OSError, SwitchError):
                return 'exit_review'
        finally:
            os.close(fd)

    def restore_draft(self, pane, draft, *, send):
        try:
            reader = self.reader()
            if send and draft:
                transport = draft_cli(reader)
                if self._proxy_input(reader, pane, expected='').state != 'idle':
                    return 'draft_restore_review'
                # Always verify; a transport failure may still have delivered the paste.
                send_draft(reader, pane, draft, transport)
            listed = next(row for row in self._terminals(reader) if row.get('handle') == pane.handle)
            key = listed.get('worktreeId'), f"{listed.get('tabId')}:{listed.get('leafId')}"
            states = self._agent_states(reader)
            if states.get(key) == 'idle' or (pane.agent_unprojected and key not in states):
                state = self._proxy_input(reader, pane, expected=draft, restored=True).state
                if state == 'idle':
                    return 'draft_restored'
        except (CommandError, OSError, StopIteration, SwitchError, UnicodeError):
            pass
        return 'draft_restore_review'

    def _restore_launcher(self, shell):
        path = self.environment(shell).get('PATH')
        if path is None:
            return None
        cwd = (self.proc / str(shell.pid) / 'cwd').resolve(strict=True)
        search = os.pathsep.join(str(cwd / entry) for entry in path.split(os.pathsep))
        launcher = shutil.which('agy', path=search)
        if launcher is None or not launcher.isprintable():
            return None
        version, key = self._binary_version(Path(launcher))
        return (launcher, key) if version in _AGY_VERSIONS else None

    @staticmethod
    def _shell_ready(pane, endpoint, shell, processes):
        return (shell.foreground == shell.group and endpoint.writable and endpoint.waiting is False
                and endpoint.agent in (None, 'shell') and not _process_present(processes, pane.process)
                and not any(child.parent == shell.pid for child in processes.values()))

    def _restore_prompt(self, reader, pane, proof, *, prefix=None):
        screen = self._read_screen(reader, pane)
        lines, rows = screen.get('tail'), screen.get('tailRows')
        if (not _screen_bound(screen, pane) or screen.get('source') != 'screen'
                or not isinstance(lines, list) or len(lines) < 2
                or not all(isinstance(line, str) for line in lines)
                or not isinstance(rows, list) or len(rows) != len(lines)):
            return None
        hint = 'agy --conversation=' + proof.conversation
        if lines[-2].strip() != hint:
            hint_at = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip() == hint), None)
            if hint_at is not None and sum(
                    isinstance(row, dict) and row.get('wrapped') is False for row in rows[hint_at + 1:]) > 1:
                raise SwitchError('shell_input_leak')
            return None
        if (_cursor(screen.get('latestCursor')) != proof.cursor
                or not all(isinstance(row, dict) and row.get('wrapped') is False for row in rows[-2:])):
            return None
        return _shell_prompt_prefix(lines[-1], prefix or proof.prompt_prefix)

    def restore(self, pane, argv, nonce):
        try:
            reader = self.reader()
            proof = self.exit_shells.get(self._exit_shell_key(pane))
            if (proof is None or proof.output_revision is None or argv != restore_argv(pane)
                    or conversation_arg(argv) != proof.conversation or reader.version != _ORCA_VERSION
                    or _PROXY_INPUT not in reader.capabilities):
                return 'restore_review'
            first, shell, processes = self._bound_terminal(reader, pane)
            if not self._shell_ready(pane, first, shell, processes):
                return 'restore_review'
            prompt = self._restore_prompt(reader, pane, proof)
            if prompt is None or first.output_revision != proof.output_revision:
                return 'restore_review'
            launcher = self._restore_launcher(shell)
            current, shell, processes = self._bound_terminal(reader, pane)
            if (launcher is None or not _same_endpoint(first, current)
                    or not self._shell_ready(pane, current, shell, processes)
                    or current.output_revision != proof.output_revision):
                return 'restore_review'
        except SwitchError as error:
            if str(error) == 'shell_input_leak':
                raise
            return 'restore_review'
        except (CommandError, OSError):
            return 'restore_review'

        try:
            cleared = _object(reader.query('terminal', 'send', '--terminal', pane.handle,
                                           '--text', '\x15').get('send'))
            if cleared.get('accepted') is not True:
                return 'restore_unknown'
            # Ctrl+U can redraw the existing prompt. Require the same
            # visible prompt and stream cursor, with no intervening output.
            current, shell, processes = self._bound_terminal(reader, pane)
            if (not _same_endpoint(first, current) or not self._shell_ready(pane, current, shell, processes)
                    or self._restore_prompt(reader, pane, proof, prefix=prompt) != prompt
                    or self._restore_launcher(shell) != launcher):
                return 'restore_review'
            latest, shell, processes = self._bound_terminal(reader, pane)
            if (not _same_endpoint(current, latest) or latest.output_revision != current.output_revision
                    or not self._shell_ready(pane, latest, shell, processes)):
                return 'restore_review'
            command = 'cd -- ' + shlex.quote(pane.cwd) + ' && ' + shlex.join((launcher[0], *argv[1:]))
            sent = _object(reader.query('terminal', 'send', '--terminal', pane.handle, '--text', command,
                                        '--enter', '--retry-request', nonce).get('send'))
        except SwitchError as error:
            if str(error) == 'shell_input_leak':
                raise
            return 'restore_unknown'
        except (CommandError, OSError):
            return 'restore_unknown'
        return 'restore_sent' if sent.get('accepted') is True else 'restore_unknown'

    def _continuation_target(self, reader, original, current):
        if original.dispatch is None or original.dispatch != current.dispatch or current.state not in ('idle', 'observe'):
            raise SwitchError('continuation_target_unverified')
        dispatch_id, task_id, run_id = original.dispatch
        run = _object(reader.query('orchestration', 'run-show', '--id', run_id, '--full').get('run'))
        endpoint, shell, processes = self._bound_terminal(reader, current)
        process = processes.get(current.process[0])
        proof = reader.query('orchestration', 'worker-show', '--dispatch', dispatch_id, '--full')
        dispatch = _object(proof.get('dispatch'))
        observed = _object(proof.get('observation'))
        worker = _object(proof.get('worker', {}))
        coordinator = run.get('coordinator_handle')
        if (run.get('id') != run_id or not _identifier(coordinator) or coordinator == endpoint.handle
                or not endpoint.writable or endpoint.agent != 'antigravity'
                or not _same_endpoint(endpoint, _endpoint(_object(proof.get('terminal'))))
                or process is None or process.key != current.process or shell.foreground != process.group
                or tuple(dispatch.get(key) for key in ('id', 'taskId', 'runId', 'assigneeHandle', 'processIncarnation'))
                != (dispatch_id, task_id, run_id, endpoint.handle, endpoint.incarnation)
                or dispatch.get('status') in ('completed', 'failed') or worker.get('done') is True
                or _activity(worker.get('stage')) not in ('idle', 'stalled')
                or observed.get('exactWorker') is not True or _wait(observed) is not False
                or endpoint.waiting is not False):
            raise SwitchError('continuation_target_unverified')
        return endpoint, coordinator

    def continue_mail(self, original, current, sender, text, nonce, *, attested=False):
        reader = self.reader()
        try:
            _, coordinator = self._continuation_target(reader, original, current)
            if sender != coordinator:
                return 'mail_coordinator_required'
            screen = self._read_screen(reader, current)
            state = self._composer(reader, current, screen).state
            if state != 'empty' and not (attested and state == 'input_unknown' and 'draft' not in screen):
                return 'mail_input_review'
            _, coordinator = self._continuation_target(reader, original, current)
            if sender != coordinator:
                return 'mail_coordinator_required'
        except (CommandError, SwitchError):
            return 'mail_input_review'
        try:
            mail = reader.query('orchestration', 'send', '--type', 'status', '--from', sender,
                                '--to', 'dispatch:' + original.dispatch[0],
                                '--subject', 'OpenA2A agy continuation', '--body', text,
                                '--retry-request', nonce, '--full')
            message = mail.get('message')
            if isinstance(message, dict) and _identifier(message.get('id')):
                return 'mail_accepted'
        except CommandError as error:
            if error.code in ORCA_MAIL_SENDER_REJECTIONS:
                return 'mail_coordinator_required'
            if error.code in ORCA_MAIL_TARGET_REJECTIONS:
                return 'mail_failed'
        return 'mail_unknown'

    def continuation_input(self, original, current):
        reader = self.reader()
        try:
            self._continuation_target(reader, original, current)
            screen = self._read_screen(reader, current)
            state = self._composer(reader, current, screen).state
            if state == 'empty' and 'terminal.prompt-delivery.v1' not in reader.capabilities:
                return 'input_unknown'
            return 'input_blocked' if state == 'input_unknown' and 'draft' in screen else state
        except (CommandError, SwitchError):
            return 'continuation_target_unverified'

    def continue_terminal(self, original, current, text, nonce):
        reader = self.reader()
        try:
            first, _ = self._continuation_target(reader, original, current)
            if ('terminal.prompt-delivery.v1' not in reader.capabilities
                    or self._composer(reader, current, self._read_screen(reader, current)).state != 'empty'):
                return 'terminal_unverified'
            later, _ = self._continuation_target(reader, original, current)
            if later.last_output_at != first.last_output_at:
                return 'terminal_unverified'
            send = _object(reader.query('terminal', 'send', '--terminal', current.handle, '--text', text,
                                        '--enter', '--retry-request', nonce).get('send'))
            prompt = send.get('prompt')
            if (send.get('accepted') is True and isinstance(prompt, dict)
                    and prompt.get('provider') != 'old-host' and prompt.get('processIncarnation') == current.incarnation):
                return 'terminal_sent'
        except (CommandError, SwitchError):
            pass
        return 'terminal_unknown'

    def record(self, plan):
        record = {'view': plan.view(), 'runtime': plan.census.runtime, 'revision': plan.revision,
                  'approval': plan.approval, 'revocation': plan.revocation,
                  'tabs': {key: asdict(pane) for key, pane in plan.tabs.items()},
                  'restored': {key: pane.process for key, pane in plan.restored.items()}}
        atomic_private_text(self.root / (plan.id + '.json'), json.dumps(record))
        if (plan.finished and plan.verified_account and plan.original != plan.verified_account
                and plan.id not in self.refreshed_switches):
            try:
                root = self.root.parent
                with closing(open_db(root / 'opena2a.sqlite')) as conn:
                    refresh_after_switch(conn, root=root, accounts=load_accounts(self.account_path),
                                         quota_rules=load_quota_rules(), agent='antigravity',
                                         account=plan.verified_account, runner=self.runner)
                self.refreshed_switches.add(plan.id)
            except (AccountError, StoreError, CommandError, sqlite3.Error, OSError, ValueError):
                # A completed operation retains its receipt even when quota refresh is unavailable.
                pass
        if plan.event and plan.confirmed:
            observation = record['view']['observation']['state']
            if observation == 'writeback':
                state = 'writeback'
            elif plan.finished:
                state = 'rolled_back' if 'rollback' in plan.account_steps or plan.recovery_only else 'restored'
            else:
                state = 'in_progress'
            event_id = plan.event['id']
            atomic_private_text(self.root / 'events' / (event_id + '.json'), json.dumps({
                'event_id': event_id, 'state': state, 'observation': observation, 'updated_at': format_utc(),
            }))
