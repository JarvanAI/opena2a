#!/usr/bin/env python3
"""Run an explicitly selected OpenA2A launch step on the local Orca host."""

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

try:
    try:
        import opena2a
    except ModuleNotFoundError as error:
        if error.name != 'opena2a':
            raise
        # The installed Skill can link to <repo>/skills/opena2a/scripts.
        parents = Path(__file__).resolve().parents
        if len(parents) < 4:
            raise
        sys.path.insert(0, str(parents[3]))
    from opena2a.cli_recommend import FixedErrorParser, print_route_error
    from opena2a.daemon.service import LockBusy
    from opena2a.ops.agy_switch_host import launch_fence
    from opena2a.quota.accounts import AccountError, load_accounts
    from opena2a.quota.collect import latest_active, orca_command
    from opena2a.quota.forecast import load_quota_rules
    from opena2a.router.launch import LaunchError, LaunchSpec, guard_paused, launch_argv
    from opena2a.router.records import ReportError, lookup_candidate
    from opena2a.router.rules import RouteRulesError
    from opena2a.store import StoreError, open_db
    from opena2a.timeutil import format_utc
except (ImportError, OSError):
    print('launch_opena2a_missing', file=sys.stderr)
    raise SystemExit(2) from None


def _handle(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r'[A-Za-z0-9_-]{1,96}', value) is not None


def _run_orca(argv):
    command = orca_command()
    if command is None:
        raise LaunchError('launch_orca_unavailable')
    try:
        proc = subprocess.run(
            [command[0], *argv[1:]], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=120, check=False,
        )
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
    if result.get('state') == 'outcome_unknown':
        raise LaunchError('launch_outcome_unknown')
    if proc.returncode or reply.get('ok') is not True:
        raise LaunchError('launch_failed')
    return result


def main(argv=None):
    parser = FixedErrorParser(description=__doc__)
    parser.add_argument('--route-id', required=True)
    parser.add_argument('--candidate-id', required=True)
    parser.add_argument('--account', required=True, help='Confirmed account placeholder')
    parser.add_argument('--worktree', required=True)
    parser.add_argument('--spec-file', required=True)
    parser.add_argument('--terminal', help='Previously created and confirmed isolated agy terminal')
    try:
        args = parser.parse_args(argv)
        with ExitStack() as stack:
            conn = stack.enter_context(closing(open_db()))
            selected = lookup_candidate(conn, args.route_id, args.candidate_id).data
            spec = LaunchSpec(
                selected['launch']['method'], selected['agent'], selected['account'],
                selected['cli_model_id'], selected['effort'],
            )
            if spec.agent == 'antigravity' and sys.platform == 'linux':
                fence = stack.enter_context(ExitStack())
                fence.enter_context(launch_fence(isolated=spec.method == 'agyw'))
            else:
                fence = None
            accounts = load_accounts()
            account = next((item for item in accounts if item.id == args.account), None)
            if account is None or (account.id, account.agent) != (spec.account, spec.agent) or not account.tracked:
                raise LaunchError('launch_account_mismatch')
            guard_paused(account)
            if spec.method == 'orca' and spec.agent in ('antigravity', 'codex'):
                rules = load_quota_rules()
                active = latest_active(conn, accounts, format_utc(), rules.max_age_minutes)[spec.agent]
                if active.account != account.id:
                    raise LaunchError('launch_active_account_changed')
            if spec.method == 'agyw' and not sys.platform.startswith('linux'):
                raise LaunchError('launch_unverified')
            command = launch_argv(
                spec, worktree=args.worktree, spec_file=args.spec_file, terminal=args.terminal, account=account,
            )
            output = {'route_id': args.route_id, 'candidate_id': args.candidate_id}
            if spec.method == 'agyw' and args.terminal is None:
                # The child launcher takes the isolated fence itself before exec.
                if fence is not None:
                    fence.close()
                result = _run_orca(command)
                terminal = result.get('terminal')
                handle = terminal.get('handle') if isinstance(terminal, dict) else None
                if not _handle(handle, 'term_'):
                    raise LaunchError('launch_receipt_invalid')
                output.update(phase='terminal_created', terminal=handle)
            else:
                caller = os.environ.get('ORCA_TERMINAL_HANDLE')
                if _handle(caller, 'term_'):
                    command.extend(['--from', caller])
                result = _run_orca([*command, '--json'])
                dispatch_id, task_id = result.get('dispatchId'), result.get('taskId')
                if not _handle(dispatch_id, 'ctx_') or not _handle(task_id, 'task_'):
                    raise LaunchError('launch_receipt_invalid')
                status = 'ready' if result.get('state') == 'ready' else 'review'
                output.update(phase='dispatched', dispatch_id=dispatch_id, task_id=task_id, status=status)
        print(json.dumps(output))
        return 0
    except LockBusy as error:
        print('launch_agy_writeback_review' if str(error) == 'agy_writeback_blocked'
              else 'launch_agy_switch_in_progress', file=sys.stderr)
        return 2
    except LaunchError as error:
        print(error.code, file=sys.stderr)
        return 2
    except (AccountError, RouteRulesError, ReportError, StoreError, sqlite3.Error, OSError,
            ValueError, KeyError, TypeError) as error:
        return print_route_error(error)


if __name__ == '__main__':
    raise SystemExit(main())
