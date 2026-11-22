"""Describe public launch steps and resolve isolated agy arguments locally."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
from typing import TYPE_CHECKING

from ..catalog.inventory import EFFORTS
from ..quota.accounts import Account, AccountError, is_account_id, is_agyw_profile, load_accounts
from ..quota.collect import latest_active
from ..quota.forecast import load_quota_rules
from ..runner import resolve_orca
from ..timeutil import format_utc, utc_now

if TYPE_CHECKING:
    from .recommend import Candidate

_MODEL_TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}')
_TERMINAL = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
_GENERIC_AGENTS = frozenset({'antigravity', 'codex', 'cursor'})
_AGY_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')


class LaunchError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def valid_model_id(value: object, *, allow_space: bool = False) -> bool:
    if not isinstance(value, str) or len(value) > 128:
        return False
    parts = value.split(' ') if allow_space else [value]
    return all(_MODEL_TOKEN.fullmatch(part) for part in parts)


def guard_paused(account: Account):
    if account.is_paused(utc_now().astimezone().date()):
        raise LaunchError('launch_account_paused')


@dataclass(frozen=True)
class LaunchSpec:
    method: str
    agent: str
    account: str
    cli_model_id: str
    effort: str | None

    def __post_init__(self):
        supported = (
            (self.method == 'existing_rootorc' and self.agent == 'claude')
            or (self.method == 'launch_unverified' and self.agent in ('grok', 'dsh'))
            or (self.method == 'orca' and self.agent in _GENERIC_AGENTS)
            or (self.method == 'agyw' and self.agent == 'antigravity')
        )
        if (not supported or not is_account_id(self.account) or not valid_model_id(self.cli_model_id, allow_space=True)
                or (self.effort is not None and self.effort not in EFFORTS)):
            raise LaunchError('launch_spec_invalid')

    def to_payload(self) -> dict:
        steps = []
        if self.method == 'agyw':
            steps = [
                _isolated_terminal(self, '<worktree>'),
                _terminal_dispatch('<terminal>', '<spec-file>'),
            ]
        elif self.method == 'orca':
            steps = [_generic_dispatch(self, '<worktree>', '<spec-file>')]
        return {'method': self.method, 'steps': steps}


def launch_for(candidate: Candidate, *, use_agyw: bool) -> LaunchSpec:
    if 'rootorc' in candidate.covers and candidate.agent == 'claude':
        method = 'existing_rootorc'
    elif use_agyw:
        method = 'agyw'
    elif candidate.agent in _GENERIC_AGENTS:
        method = 'orca'
    else:
        method = 'launch_unverified'
    return LaunchSpec(method, candidate.agent, candidate.account, candidate.cli_model_id, candidate.effort)


def _agy_model_args(model, effort):
    argv = ['--model', model]
    if effort in _AGY_EFFORTS:
        argv.extend(['--effort', effort])
    return argv


def _isolated_terminal(spec: LaunchSpec, worktree: str) -> list[str]:
    command = shlex.join(['opena2a', 'agy-launch', '--account', spec.account,
                          *_agy_model_args(spec.cli_model_id, spec.effort)])
    return ['orca', 'terminal', 'create', '--worktree', worktree, '--command', command, '--json']


def _terminal_dispatch(terminal: str, spec_file: str) -> list[str]:
    return ['orca', 'orchestration', 'worker-start', '--terminal', terminal, '--spec-file', spec_file]


def _generic_dispatch(spec: LaunchSpec, worktree: str, spec_file: str) -> list[str]:
    return ['orca', 'orchestration', 'worker-start',
            *worker_selection(spec, options=('--worktree', worktree, '--spec-file', spec_file))]


def worker_selection(spec: LaunchSpec, *, options=()) -> list[str]:
    argv = ['--agent', spec.agent, '--model', spec.cli_model_id, *options]
    if spec.agent == 'codex' and spec.effort is not None:
        argv.extend(['--effort', spec.effort])
    return argv


def launch_argv(
    spec: LaunchSpec, *, worktree: str, spec_file: str, terminal: str | None = None,
    account: Account | None = None,
) -> list[str]:
    if account is not None and (account.id, account.agent) != (spec.account, spec.agent):
        raise LaunchError('launch_account_mismatch')
    if spec.method == 'agyw':
        if account is None or not is_agyw_profile(account.agyw_profile):
            raise LaunchError('launch_profile_unavailable')
        if terminal is None:
            return _isolated_terminal(spec, worktree)
        if not _TERMINAL.fullmatch(terminal):
            raise LaunchError('launch_terminal_invalid')
        return _terminal_dispatch(terminal, spec_file)
    if spec.method == 'orca':
        if terminal is not None:
            raise LaunchError('launch_terminal_invalid')
        return _generic_dispatch(spec, worktree, spec_file)
    raise LaunchError(spec.method)


def valid_handle(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r'[A-Za-z0-9_-]{1,96}', value) is not None


def call_orca(argv, *, timeout=120):
    executable = resolve_orca()
    if executable is None:
        raise LaunchError('launch_orca_unavailable')
    try:
        proc = subprocess.run([executable, *argv[1:]], stdin=None if '-' in argv else subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout, check=False)
        reply = json.loads(proc.stdout)
    except subprocess.TimeoutExpired:
        raise LaunchError('launch_outcome_unknown') from None
    except (ValueError, UnicodeError):
        raise LaunchError('launch_receipt_invalid') from None
    except OSError:
        raise LaunchError('launch_orca_unavailable') from None
    if not isinstance(reply, dict) or not isinstance(reply.get('result'), dict):
        raise LaunchError('launch_failed' if proc.returncode else 'launch_receipt_invalid')
    result = reply['result']
    if proc.returncode or reply.get('ok') is not True:
        if result.get('state') == 'outcome_unknown':
            dispatch = result.get('dispatchId')
            suffix = f' {dispatch}' if valid_handle(dispatch, 'ctx_') else ''
            raise LaunchError('launch_outcome_unknown' + suffix)
        raise LaunchError('launch_failed')
    return result


@contextmanager
def checked_launch(conn, spec, accounts, account_id, *, now=None, quota_rules=None):
    from ..ops.agy_switch_host import launch_fence

    isolated = spec.method == 'agyw'
    linux = sys.platform.startswith('linux')
    if isolated and not linux:
        raise LaunchError('launch_unverified')
    fence = launch_fence(isolated=isolated) if spec.agent == 'antigravity' and linux else nullcontext()
    with fence:
        account = next((item for item in accounts if item.id == account_id and item.agent == spec.agent
                        and item.tracked and item.id == spec.account), None)
        if account is None:
            raise LaunchError('launch_account_mismatch')
        guard_paused(account)
        if spec.method == 'orca' and spec.agent in ('antigravity', 'codex'):
            rules = quota_rules or load_quota_rules()
            active = latest_active(conn, accounts, now or format_utc(), rules)[spec.agent]
            if active.account != account.id:
                raise LaunchError('launch_active_account_changed')
        yield account


class _LaunchParser(argparse.ArgumentParser):
    def error(self, message):
        raise LaunchError('launch_arguments_invalid')


def _safe_display_command(value):
    command = value.get('command') if isinstance(value, dict) else None
    if not isinstance(command, str):
        return False
    try:
        tokens = shlex.split(command)
        if not tokens or not os.path.isabs(tokens[0]):
            return False
        executable = tokens[0]
        metadata = os.stat(executable)
        return (stat.S_ISREG(metadata.st_mode) and metadata.st_uid == os.getuid()
                and not metadata.st_mode & 0o022 and os.access(executable, os.X_OK))
    except (OSError, ValueError):
        return False


def _settings_revision(metadata):
    return metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns


def _copy_agy_display_settings(home, profile):
    from ..daemon.delivery import atomic_private_text
    from ..ops.agy_switch import agyw_home

    settings = Path('.gemini/antigravity-cli/settings.json')
    try:
        target = agyw_home(Path.home().resolve(), profile) / settings
        if target.parent.resolve() != target.parent:
            raise ValueError
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            original, current = None, {}
        else:
            with os.fdopen(fd, encoding='utf-8') as handle:
                metadata = os.fstat(handle.fileno())
                if not stat.S_ISREG(metadata.st_mode):
                    raise ValueError
                original = _settings_revision(metadata)
                current = json.load(handle)
        if not isinstance(current, dict):
            raise ValueError
        missing = [key for key in ('statusLine', 'title') if key not in current]
        if not missing:
            return

        source = home / settings
        if not source.is_file():
            raise ValueError
        defaults = json.loads(source.read_text(encoding='utf-8'))
        if not isinstance(defaults, dict):
            raise ValueError
        updates = {key: defaults[key] for key in missing if _safe_display_command(defaults.get(key))}
        if updates:
            # Another agy process may have updated the settings during the read.
            try:
                latest = _settings_revision(target.lstat())
            except FileNotFoundError:
                latest = None
            if latest != original:
                raise ValueError
            atomic_private_text(target, json.dumps({**current, **updates}, indent=2, allow_nan=False) + '\n')
        if len(updates) == len(missing):
            return
    except (OSError, RuntimeError, ValueError):
        pass
    print('launch_statusline_skipped', file=sys.stderr)


def agy_launch_main(argv=None):
    from ..daemon.service import LockBusy
    from ..ops.agy_switch_host import default_home, launch_fence

    parser = _LaunchParser(prog='opena2a agy-launch', description='Start an isolated agy process locally.')
    parser.add_argument('--account', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--effort', choices=_AGY_EFFORTS)
    try:
        args = parser.parse_args(argv)
        if not is_account_id(args.account) or not valid_model_id(args.model, allow_space=True):
            raise LaunchError('launch_arguments_invalid')
        if not sys.platform.startswith('linux'):
            raise LaunchError('launch_unverified')
        home = default_home()
        with launch_fence(home, isolated=True):
            account = next((a for a in load_accounts() if a.id == args.account and a.agent == 'antigravity'
                            and a.tracked), None)
            if account is None or not is_agyw_profile(account.agyw_profile):
                raise LaunchError('launch_profile_unavailable')
            guard_paused(account)
            _copy_agy_display_settings(home, account.agyw_profile)
            os.execvp('agyw', ['agyw', 'exec', account.agyw_profile, '--dangerously-skip-permissions',
                              *_agy_model_args(args.model, args.effort)])
    except LockBusy as error:
        print('launch_agy_writeback_review' if str(error) == 'agy_writeback_blocked'
              else 'launch_agy_switch_in_progress', file=sys.stderr)
        return 2
    except LaunchError as error:
        print(error.code, file=sys.stderr)
        return 2
    except AccountError:
        print('launch_profile_unavailable', file=sys.stderr)
        return 2
    except OSError:
        print('launch_unavailable', file=sys.stderr)
        return 2
    return 0
