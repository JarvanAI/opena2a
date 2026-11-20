"""Local Linux process evidence and Orca adapter for an agy switch."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from uuid import UUID

from ..daemon.delivery import atomic_private_text
from ..daemon.orca import (
    RegistryConfig, RuntimeReader, _activity, _endpoint, _identifier, _object,
    _paged_workers, _registry_owners, _rows, _runs, _same_endpoint, match_screen,
)
from ..daemon.service import load_daemon_config, private_lock
from ..directory import read_directory
from ..paths import config_dir, data_dir
from ..quota.accounts import load_accounts
from ..runner import CommandError, run_command
from .agy_switch import Census, Pane, SwitchError
from .agy_switch_accounts import AgyAccounts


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


def read_process(path):
    lead, _, rest = (path / 'stat').read_text(errors='surrogateescape').rpartition(') ')
    pid, _, name = lead.partition(' (')
    fields = rest.split()
    return Process(int(pid), *(int(value) for value in fields[1:6]), int(fields[19]), name)


def process_chain(process, processes):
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


def _conversation(argv):
    values = []
    for i, arg in enumerate(argv[1:], 1):
        if arg == '--conversation':
            values.append(argv[i + 1] if i + 1 < len(argv) else '')
        elif arg.startswith('--conversation='):
            values.append(arg.partition('=')[2])
    return values[0] if len(values) == 1 and _identifier(values[0]) else None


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


def launch_fence(home=None):
    # One lock for the default HOME, even when clients override the data directory.
    return private_lock((home or Path.home()).resolve() / '.local/share/opena2a/agy-switch.lock',
                        blocking=False)


def composer_state(screen, handle):
    if (screen.get('handle') != handle or screen.get('source') != 'screen'
            or screen.get('status') != 'running' or screen.get('truncated') is not False
            or screen.get('limited') is True):
        return 'input_unknown'
    tail = screen.get('tail')
    draft = screen.get('draft')
    if (not isinstance(tail, list) or len(tail) > 80 or any(not isinstance(line, str) for line in tail)
            or not isinstance(draft, str) or match_screen('antigravity', tail[-8:], waiting=True)):
        return 'input_unknown'
    if re.search(r'\[Pasted text #\d+ \+\d+ lines?\]', draft):
        return 'folded_paste'
    if draft:
        return 'draft'
    return 'empty' if any(line.strip() == '›' for line in tail[-8:]) else 'input_unknown'


class LocalHost:
    def __init__(self, *, proc=Path('/proc'), runner=run_command, home=None, account_path=None, root=None):
        self.proc = proc
        self.runner = runner
        self.home = (home or Path.home()).resolve()
        self.account_path = account_path or config_dir() / 'accounts.toml'
        self.accounts = AgyAccounts(self.home, self.account_path, runner)
        self.root = root or data_dir() / 'agy-switch'
        self.config = load_daemon_config()
        self.runtime = self.config.runtime_id
        if self.config.environment != 'local':
            raise SwitchError('local_runtime_required')

    def require_target(self, target):
        if not any(account.id == target and account.agent == 'antigravity' and account.tracked
                   for account in load_accounts(self.account_path)):
            raise SwitchError('target_unknown')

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
            if key in (b'HOME', b'ORCA_TERMINAL_HANDLE', b'ORCA_PANE_KEY', b'ORCA_AGENT_PANE'):
                result[key.decode()] = os.fsdecode(value)
        return result

    def _shell_matches(self, shell, row):
        if shell.pid != shell.session or not shell.tty:
            return False
        env = self.environment(shell)
        pane = env.get('ORCA_PANE_KEY') or env.get('ORCA_AGENT_PANE')
        return (pane == f"{row.get('tabId')}:{row.get('leafId')}"
                and env.get('ORCA_TERMINAL_HANDLE') == row.get('handle')
                and row.get('rootProcessId', shell.pid) == shell.pid)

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

    def scan(self):
        reader = self.reader()
        revision = sha256(self.account_path.read_bytes()).hexdigest()
        accounts = load_accounts(self.account_path)
        agyw_homes = {(self.home / '.agyw' / 'homes' / item.agyw_profile).resolve()
                     for item in accounts if item.agyw_profile}
        terminals = self._terminals(reader)
        agents = reader.query('agent', 'list')
        if agents.get('truncated') is not False:
            raise SwitchError('orca_terminal_incomplete')
        states = {(row.get('worktreeId'), row.get('paneKey')): _activity(row.get('state'))
                  for row in _rows(agents.get('agents')) if row.get('kind') == 'terminal'}
        codes = set()
        runs = _runs(reader)
        coordinators = {run.get('coordinator_handle') for run in runs.values()}
        dispatched = {}
        for worker in _paged_workers(reader, None, codes):
            resource = worker.get('resource') or {}
            if (worker.get('terminalState') == 'active'
                    and (worker.get('projection') or {}).get('liveness', {}).get('verdict') == 'live'
                    and worker.get('runId') in runs):
                handle = resource.get('terminalHandle')
                if handle in dispatched:
                    codes.add('orca_worker_incomplete')
                dispatched[handle] = resource.get('endpointIncarnation')
        processes = self.processes()
        panes = []
        for process in sorted(processes.values(), key=lambda value: value.pid):
            if process.name != 'agy':
                continue
            try:
                raw_home = self.environment(process).get('HOME')
                actual_home = Path(raw_home).resolve() if raw_home and Path(raw_home).is_absolute() else None
                home = 'default' if actual_home == self.home else 'isolated' if actual_home in agyw_homes else None
                chain = process_chain(process, processes)
                if home is None:
                    codes.add('account_home_unknown')
                    continue
                matching = [row for row in terminals if chain and self._shell_matches(chain[-1], row)]
                if len(matching) != 1 or process.foreground != process.group:
                    codes.add('orca_process_unbound')
                    continue
                row, endpoint = self._verify_pane(reader, matching[0])
                if endpoint.home is not None and endpoint.home != home:
                    codes.add('account_home_unknown')
                    continue
                path = self.proc / str(process.pid)
                argv = tuple(os.fsdecode(part) for part in (path / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0'))
                cwd = os.readlink(path / 'cwd')
                if read_process(path) != process:
                    codes.add('orca_process_changed')
                    continue
                activity = states.get((endpoint.workspace, f"{row.get('tabId')}:{row.get('leafId')}"))
                state = 'idle' if activity == 'idle' and endpoint.waiting is False else 'observe'
                if endpoint.waiting is True and not (row.get('agentWait') or {}).get('source') == 'hook':
                    state = 'blocked'
                if activity == 'running':
                    state = 'busy'
                conversation = _conversation(argv)
                if conversation is None and not any(arg.startswith('--conversation') for arg in argv[1:]):
                    conversation = _locked_conversation(path, actual_home, process.pid)
                if conversation is None:
                    state = 'conversation_unknown'
                observation = (activity, endpoint.waiting, endpoint.last_output_at)
                panes.append(Pane(endpoint.handle, endpoint.incarnation, chain[-1].key, process.key, home,
                                  state, repr(observation),
                                  endpoint.handle not in coordinators
                                  and dispatched.get(endpoint.handle) == endpoint.incarnation,
                                  argv, cwd, conversation))
            except (FileNotFoundError, ProcessLookupError):
                codes.add('orca_process_changed')
        if len({pane.handle for pane in panes}) != len(panes):
            codes.add('orca_process_unbound')
        if revision != sha256(self.account_path.read_bytes()).hexdigest():
            codes.add('accounts_changed')
        return Census(reader.runtime_id, revision, tuple(panes), tuple(sorted(codes)))

    def operator(self, pid, runtime):
        if self.config.directory is None:
            return None
        try:
            reader = self.reader(runtime)
            processes = self.processes()
            caller = processes.get(pid)
            chain = process_chain(caller, processes) if caller else ()
            matches = [row for row in self._terminals(reader) if chain and self._shell_matches(chain[-1], row)]
            if len(matches) != 1:
                return None
            row, endpoint = self._verify_pane(reader, matches[0])
            controlling_shells = []
            for process in processes.values():
                try:
                    if self._shell_matches(process, row):
                        controlling_shells.append(process.key)
                except FileNotFoundError:
                    continue
            if controlling_shells != [chain[-1].key]:
                return None
            # The terminal's controlling shell and the kernel-identified caller must
            # be in the same session. A CLI-supplied handle or PID has no authority.
            runs = {key: value for key, value in _runs(reader).items()
                    if value.get('coordinator_handle') == endpoint.handle}
            directory = read_directory(self.config.directory, runner=reader.run, private_binding=True)
            owners = _registry_owners(reader, reader.config, directory, runs, {endpoint.handle: endpoint}, set())
            identities = {owner.canonical for owner in owners.values()}
            if len(identities) == 1 and read_process(self.proc / str(pid)).key == caller.key:
                return identities.pop(), endpoint.handle, endpoint.incarnation, chain[-1].key
        except (OSError, ValueError, CommandError):
            return None
        return None

    def _bound_terminal(self, reader, pane):
        listed = [row for row in self._terminals(reader) if row.get('handle') == pane.handle]
        if len(listed) != 1:
            raise SwitchError('orca_endpoint_changed')
        row, endpoint = self._verify_pane(reader, listed[0])
        processes = self.processes()
        shell = processes.get(pane.shell[0])
        if (endpoint.incarnation != pane.incarnation or shell is None or shell.key != pane.shell
                or not self._shell_matches(shell, row)):
            raise SwitchError('orca_endpoint_changed')
        return endpoint, shell, processes

    def exited(self, pane):
        _, shell, processes = self._bound_terminal(self.reader(), pane)
        return pane.process[0] not in processes and shell.foreground == shell.group

    def exit(self, pane, nonce):
        reader = self.reader()
        endpoint, shell, processes = self._bound_terminal(reader, pane)
        process = processes.get(pane.process[0])
        if (process is None or process.key != pane.process or shell.foreground != process.group
                or endpoint.agent != 'antigravity' or not endpoint.writable):
            return 'exit_unverified'
        if endpoint.waiting is not False or 'terminal.prompt-delivery.v1' not in reader.capabilities:
            return 'operator_exit'
        screen = _object(reader.query('terminal', 'read', '--terminal', pane.handle,
                                      '--screen', '--limit', '80').get('terminal'))
        input_status = composer_state(screen, pane.handle)
        if input_status != 'empty':
            return input_status
        current, current_shell, now = self._bound_terminal(reader, pane)
        if (not _same_endpoint(endpoint, current) or current.waiting is not False
                or current.last_output_at != endpoint.last_output_at or not current.writable
                or current_shell.foreground != process.group or now.get(process.pid) != process):
            return 'exit_unverified'
        try:
            result = _object(reader.query(
                'terminal', 'send', '--terminal', pane.handle, '--text', '/exit', '--enter',
                '--retry-request', nonce).get('send'))
        except CommandError as error:
            return 'exit_banner_review' if error.code == 'agent_prompt_blocked' else 'exit_unknown'
        prompt = result.get('prompt')
        if (result.get('accepted') is True and isinstance(prompt, dict)
                and prompt.get('provider') != 'old-host' and prompt.get('processIncarnation') == pane.incarnation):
            return 'exit_sent'
        return 'exit_unknown'

    def record(self, plan):
        record = {'view': plan.view(), 'runtime': plan.census.runtime, 'revision': plan.census.revision,
                  'tabs': {key: asdict(pane) for key, pane in plan.tabs.items()}}
        atomic_private_text(self.root / (plan.id + '.json'), json.dumps(record))
