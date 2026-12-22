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
import shutil
import stat
import subprocess
import sys
from typing import TYPE_CHECKING

from ..catalog.inventory import EFFORTS, valid_model_id
from ..platform_compat import open_nofollow, private_mode_ok, private_owner_ok
from ..quota.accounts import Account, AccountError, is_account_id, is_agyw_profile, load_accounts
from ..quota.collect import latest_active
from ..quota.forecast import load_quota_rules
from ..runner import resolve_orca
from ..timeutil import format_utc, utc_now

if TYPE_CHECKING:
    from .recommend import Candidate

_TERMINAL = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
_GENERIC_AGENTS = frozenset({'antigravity', 'claude', 'codex', 'cursor', 'grok', 'opencode'})
_AGY_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
_CONVERSATION = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
_AGY_STATE = Path('.gemini/antigravity-cli')


class LaunchError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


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
            or (self.method == 'launch_unverified' and self.agent == 'dsh')
            or (self.method == 'orca' and self.agent in _GENERIC_AGENTS)
            or (self.method == 'agyw' and self.agent == 'antigravity')
        )
        if (not supported or not is_account_id(self.account)
                or not valid_model_id(self.cli_model_id, allow_space=True, allow_params=True)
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
    if spec.agent in ('claude', 'codex', 'grok') and spec.effort is not None:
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
        if terminal is None:
            return _generic_dispatch(spec, worktree, spec_file)
        if not valid_handle(terminal, 'term_'):
            raise LaunchError('launch_terminal_invalid')
        return _terminal_dispatch(terminal, spec_file)
    raise LaunchError(spec.method)


def valid_handle(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r'[A-Za-z0-9_-]{1,96}', value) is not None


def call_orca(argv, *, timeout=120):
    executable = resolve_orca()
    if executable is None:
        raise LaunchError('launch_orca_unavailable')
    try:
        proc = subprocess.run([executable, *argv[1:]], stdin=None if '-' in argv else subprocess.DEVNULL,
                              capture_output=True, encoding='utf-8', timeout=timeout, check=False)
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
                        and (item.tracked or item.agent == 'opencode') and item.id == spec.account), None)
        if account is None:
            raise LaunchError('launch_account_mismatch')
        guard_paused(account)
        if spec.method == 'orca' and spec.agent in ('antigravity', 'codex', 'grok'):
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
        return (stat.S_ISREG(metadata.st_mode) and private_owner_ok(metadata)
                and private_mode_ok(metadata, 0o022) and os.access(executable, os.X_OK))
    except (OSError, ValueError):
        return False


def _settings_revision(metadata):
    return metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns


def sync_agy_display_settings(home, profile, *, bootstrapped_only=False):
    """Fill a missing statusLine or title in an agyw profile HOME from the default HOME.

    agyw keeps settings.json per profile, so a HOME bootstrapped with plain
    `agyw exec` starts without them. Returns whether both keys are present,
    or True for a profile HOME that agy never started in when `bootstrapped_only`.
    """
    from ..daemon.delivery import atomic_private_text
    from ..ops.agy_switch import agyw_home

    settings = Path('.gemini/antigravity-cli/settings.json')
    try:
        target = agyw_home(Path.home().resolve(), profile) / settings
        if bootstrapped_only and not target.parent.is_dir():
            return True
        if target.parent.resolve() != target.parent:
            raise ValueError
        try:
            fd = open_nofollow(target, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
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
            return True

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
        return len(updates) == len(missing)
    except (OSError, RuntimeError, ValueError):
        return False


def _conversation_running(conversation):
    ids = {conversation.encode(), f'--conversation={conversation}'.encode()}
    for cmdline in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            if ids & set(cmdline.read_bytes().split(b'\0')):
                return True
        except OSError:
            continue
    return False


def _adopt_conversation(home, profile, conversation):
    """Copy a stopped conversation from the one other agy HOME that holds it."""
    from ..ops.agy_switch import agyw_home

    target = agyw_home(home, profile) / _AGY_STATE
    if (target / 'conversations' / f'{conversation}.db').is_file():
        return
    homes = (home / '.agyw' / 'homes')
    sources = {}
    for state in (home / _AGY_STATE, *(path / _AGY_STATE for path in sorted(homes.glob('*')))):
        if (state / 'conversations' / f'{conversation}.db').is_file():
            sources.setdefault((state / 'conversations').resolve(), state)
    if len(sources) != 1:
        raise LaunchError('launch_conversation_unavailable')
    if _conversation_running(conversation):
        raise LaunchError('launch_conversation_busy')
    source, = sources.values()
    copies = [(path, target / 'conversations' / path.name)
              for path in (source / 'conversations').glob(f'{conversation}.db*')]
    copies.append((source / 'annotations' / f'{conversation}.pbtxt',
                   target / 'annotations' / f'{conversation}.pbtxt'))
    try:
        for path, destination in copies:
            if path.is_file() and not destination.exists():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
        brain = source / 'brain' / conversation
        if brain.is_dir() and not (target / 'brain' / conversation).exists():
            shutil.copytree(brain, target / 'brain' / conversation, symlinks=True)
    except OSError:
        raise LaunchError('launch_conversation_unavailable') from None


def agy_launch_main(argv=None):
    from ..daemon.service import LockBusy
    from ..ops.agy_switch_host import default_home, launch_fence
    from ..ops.repairs import report_failure

    parser = _LaunchParser(prog='opena2a agy-launch', description='Start an isolated agy process locally.')
    parser.add_argument('--account', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--effort', choices=_AGY_EFFORTS)
    parser.add_argument('--conversation', help='resume this conversation; copied from another agy HOME if needed')
    try:
        args = parser.parse_args(argv)
        if (not is_account_id(args.account) or not valid_model_id(args.model, allow_space=True)
                or args.conversation is not None and not _CONVERSATION.fullmatch(args.conversation)):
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
            if not sync_agy_display_settings(home, account.agyw_profile):
                print('launch_statusline_skipped', file=sys.stderr)
                report_failure('agy_launch', 'launch_statusline_skipped')
            resume = []
            if args.conversation is not None:
                _adopt_conversation(home, account.agyw_profile, args.conversation)
                resume = ['--conversation', args.conversation]
            os.execvp('agyw', ['agyw', 'exec', account.agyw_profile, '--dangerously-skip-permissions',
                              *resume, *_agy_model_args(args.model, args.effort)])
    except LockBusy as error:
        print('launch_agy_writeback_review' if str(error) == 'agy_writeback_blocked'
              else 'launch_agy_switch_in_progress', file=sys.stderr)
        return 2
    except LaunchError as error:
        print(error.code, file=sys.stderr)
        if error.code == 'launch_conversation_unavailable':
            report_failure('agy_launch', error.code)
        return 2
    except AccountError:
        print('launch_profile_unavailable', file=sys.stderr)
        return 2
    except OSError:
        print('launch_unavailable', file=sys.stderr)
        report_failure('agy_launch', 'launch_unavailable')
        return 2
    return 0
