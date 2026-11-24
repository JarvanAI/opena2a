#!/usr/bin/env python3
"""Run an explicitly selected OpenA2A launch step on the local Orca host."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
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
    from opena2a.quota.accounts import AccountError, load_accounts
    from opena2a.router.launch import LaunchError, LaunchSpec, call_orca, checked_launch, launch_argv, valid_handle
    from opena2a.router.records import ReportError, lookup_candidate
    from opena2a.router.rules import RouteRulesError
    from opena2a.store import StoreError, open_db
except (ImportError, OSError):
    print('launch_opena2a_missing', file=sys.stderr)
    raise SystemExit(2) from None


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
        with closing(open_db()) as conn:
            selected = lookup_candidate(conn, args.route_id, args.candidate_id).data
            spec = LaunchSpec(
                selected['launch']['method'], selected['agent'], selected['account'],
                selected['cli_model_id'], selected['effort'],
            )
            accounts = load_accounts()
            output = {'route_id': args.route_id, 'candidate_id': args.candidate_id}
            create = spec.method == 'agyw' and args.terminal is None
            with checked_launch(conn, spec, accounts, args.account) as account:
                if spec.method == 'orca' and args.terminal is not None:
                    raise LaunchError('launch_terminal_invalid')
                command = launch_argv(
                    spec, worktree=args.worktree, spec_file=args.spec_file, terminal=args.terminal, account=account,
                )
                if not create:
                    caller = os.environ.get('ORCA_TERMINAL_HANDLE')
                    if valid_handle(caller, 'term_'):
                        command.extend(['--from', caller])
                    result = call_orca([*command, '--json'])
            if create:
                # The child launcher takes the isolated fence before exec.
                result = call_orca(command)
                terminal = result.get('terminal')
                handle = terminal.get('handle') if isinstance(terminal, dict) else None
                if not valid_handle(handle, 'term_'):
                    raise LaunchError('launch_receipt_invalid')
                output.update(phase='terminal_created', terminal=handle)
            else:
                dispatch_id, task_id = result.get('dispatchId'), result.get('taskId')
                if not valid_handle(dispatch_id, 'ctx_') or not valid_handle(task_id, 'task_'):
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
