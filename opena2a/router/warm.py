"""Find a verified idle terminal without mutating the Registry or Orca."""

import os
from pathlib import Path
import sys

from ..daemon.orca import RegistryConfig, RuntimeReader, _object, _paged_workers, _rows, _runs, _wait
from ..daemon.service import load_daemon_config
from ..directory import load_config, native_registry_location
from ..ops.agy_switch import agyw_home
from ..ops.agy_switch_host import default_home
from ..paths import config_dir
from ..quota.accounts import is_agyw_profile
from ..registry import AgentRegistry
from ..registry.collect import _terminal_binding, read_pane_home, terminal_projection
from ..runner import CommandError, run_command
from .launch import valid_handle


def _location(config_path):
    if config_path is not None:
        return load_config(config_path), 'local', None
    config = load_daemon_config()
    directory = config.directory
    if directory is None:
        path = config_dir() / 'ao-directory.json'
        directory = load_config(path) if path.is_file() else None
    return directory, config.environment, config.runtime_id


def _worktree_path(reader, selector):
    path = Path(selector).expanduser()
    if isinstance(selector, os.PathLike) or path.is_absolute():
        return path.resolve()
    workspace = _object(reader.query('worktree', 'show', '--worktree', str(selector)).get('worktree'))
    path = Path(workspace['path'])
    if not path.is_absolute():
        raise CommandError('orca_worktree_unverified')
    return path.resolve()


def _busy_handles(reader, runs):
    problems = set()
    workers = _paged_workers(reader, None, problems, runs=runs)
    if problems:
        raise CommandError('orca_worker_incomplete')
    busy = set()
    for worker in workers:
        if worker.get('terminalState') == 'active' or worker.get('dispatchStatus') not in (
            'completed', 'failed', 'cancelled', 'abandoned',
        ):
            resource = _object(worker.get('resource') or {})
            busy.update((worker.get('agentTerminalHandle'), resource.get('terminalHandle')))
    return busy


def _live_terminal(reader, record, worktree_path):
    diag = record.binding_diagnostics
    terminal = _object(reader.query('terminal', 'show', '--terminal', diag['terminalHandle']).get('terminal'))
    live, meta = _terminal_binding(reader.runtime_id, terminal)
    if (terminal.get('surface', 'terminal') == 'terminal' and terminal.get('bindingState', 'live') == 'live'
            and terminal.get('runtimeId', reader.runtime_id) == reader.runtime_id
            and live['bindingState'] == 'live'
            and all(live[key] == diag.get(key) for key in ('runtimeId', 'terminalHandle', 'incarnationId',
                                                          'tabId', 'leafId'))
            and meta['worktree_id'] == record.worktree_id
            and Path(meta['worktree_path']).resolve() == worktree_path):
        return terminal
    return None


def _account_matches(spec, candidate, account, terminal, environment):
    local_linux = (environment == 'local' and terminal.get('executionHostId') == 'local'
                   and sys.platform.startswith('linux'))
    if spec.method == 'orca':
        mode = terminal.get('accountHomeMode')
        if mode == 'isolated':
            return False
        if not local_linux:
            return mode == 'default'
        expected = default_home().resolve()
    else:
        if (not local_linux or account is None or (account.id, account.agent) != (spec.account, spec.agent)
                or not is_agyw_profile(account.agyw_profile)):
            return False
        expected = agyw_home(default_home(), account.agyw_profile).resolve()
    return read_pane_home(terminal, (candidate.agent, candidate.model, candidate.effort)) == expected


def find_warm_terminal(candidate, *, worktree_path, account=None, runner=None, config_path=None):
    """Return (handle, None) or (None, safe reason code)."""
    spec = candidate.launch
    if spec.method not in ('orca', 'agyw') or candidate.model is None or candidate.effort is None:
        return None, 'warm_candidate_unverified'
    if worktree_path in (None, 'new-child', 'new-top-level'):
        return None, 'warm_worktree_unavailable'
    try:
        directory, environment, runtime = _location(config_path)
        if directory is None or (directory['schema_version'] == 1 and directory['ao_cli'] not in ('builtin', 'opena2a')):
            return None, 'warm_registry_unconfigured'
        if environment != (os.environ.get('ORCA_ENVIRONMENT') or 'local') or os.environ.get('ORCA_PAIRING_CODE'):
            return None, 'warm_runtime_unverified'
        records = []
        for source in directory['sources']:
            scope, database = native_registry_location(source)
            records.extend(AgentRegistry(database, read_only=True).list_agents(scope))
    except (OSError, ValueError):
        return None, 'warm_registry_unavailable'

    caller = os.environ.get('ORCA_TERMINAL_HANDLE')
    candidates = []
    for record in records:
        diag = record.binding_diagnostics
        handle = diag.get('terminalHandle')
        if (record.role not in ('rootorc', 'retired') and handle != caller and valid_handle(handle, 'term_')
                and (record.brand, record.model, record.effort) == (candidate.agent, candidate.model, candidate.effort)
                and record.worktree_path and diag.get('surface') == 'terminal' and diag.get('bindingState') == 'live'):
            candidates.append(record)
    if not candidates:
        return None, 'warm_no_match'

    reader = RuntimeReader(RegistryConfig(None, environment, runtime, b''), runner or run_command, b'')
    if runner is not None and reader.executable is None:
        reader.executable = 'orca'
    try:
        reader.fence()
        path = _worktree_path(reader, worktree_path)
        candidates = [record for record in candidates if Path(record.worktree_path).resolve() == path]
        if not candidates:
            return None, 'warm_no_match'
        runs = _runs(reader)
        coordinators = {run.get('coordinator_handle') for run in runs.values()}
        projection = reader.query('agent', 'list')
        if projection.get('truncated') is not False:
            return None, 'warm_orca_unverified'
        agents = _rows(projection.get('agents'))
        busy = _busy_handles(reader, runs)
        reason = 'warm_no_match'
        for record in sorted(candidates, key=lambda item: item.last_observed_at, reverse=True):
            diag = record.binding_diagnostics
            handle = diag['terminalHandle']
            if handle in coordinators:
                continue
            if handle in busy:
                reason = 'warm_terminal_busy'
                continue
            idle = terminal_projection(agents, record.worktree_id, diag.get('tabId'), diag.get('leafId'))
            if len(idle) != 1 or idle[0].get('state') not in ('idle', 'done') or _wait(idle[0]) is True:
                reason = 'warm_terminal_busy'
                continue
            terminal = _live_terminal(reader, record, path)
            if terminal is None:
                reason = 'warm_binding_unverified'
                continue
            if _wait(terminal) is True:
                reason = 'warm_terminal_busy'
                continue
            if spec.agent == 'antigravity' and not _account_matches(spec, candidate, account, terminal, environment):
                reason = 'warm_account_unverified'
                continue
            return handle, None
        return None, reason
    except (CommandError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None, 'warm_orca_unverified'
