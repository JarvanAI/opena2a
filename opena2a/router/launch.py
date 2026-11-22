"""Describe public launch steps and resolve isolated agy arguments locally."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
import re
import shlex
import sys
from typing import TYPE_CHECKING

from ..catalog.inventory import EFFORTS
from ..quota.accounts import Account, AccountError, is_account_id, is_agyw_profile, load_accounts
from ..timeutil import utc_now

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
    argv = [
        'orca', 'orchestration', 'worker-start', '--agent', spec.agent, '--model', spec.cli_model_id,
        '--worktree', worktree, '--spec-file', spec_file,
    ]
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


class _LaunchParser(argparse.ArgumentParser):
    def error(self, message):
        raise LaunchError('launch_arguments_invalid')


def agy_launch_main(argv=None):
    from ..daemon.service import LockBusy
    from ..ops.agy_switch_host import launch_fence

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
        with launch_fence(isolated=True):
            account = next((a for a in load_accounts() if a.id == args.account and a.agent == 'antigravity'
                            and a.tracked), None)
            if account is None or not is_agyw_profile(account.agyw_profile):
                raise LaunchError('launch_profile_unavailable')
            guard_paused(account)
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
