"""Start and record one supervised Orca dispatch."""

from contextlib import closing, nullcontext
import os
import sqlite3
import sys

from .cli_recommend import FixedErrorParser, _clock, choose, print_route_error
from .daemon.service import LockBusy
from .quota.accounts import AccountError, load_accounts
from .quota.collect import latest_quota
from .quota.forecast import load_quota_rules
from .router.launch import LaunchError, call_orca, checked_launch, launch_argv, valid_handle, worker_selection
from .router.recommend import RouteRequest
from .router.records import Deviation, DispatchLink, ReportError, record_start
from .router.rules import ROLES, load_route_rules
from .store import StoreError, open_db

_START = ['orca', 'orchestration', 'worker-start']


def _remove_option(argv, name):
    value = None
    for index, item in enumerate(argv):
        if item.startswith(name + '='):
            return item.split('=', 1)[1], argv[:index] + argv[index + 1:]
        if item == name:
            if index + 1 >= len(argv) or argv[index + 1].startswith('--'):
                raise LaunchError('dispatch_arguments_invalid')
            value = argv[index + 1]
            return value, argv[:index] + argv[index + 2:]
    return value, argv


def _start_worker(conn, candidate, deviation, arguments, accounts, quota_rules, now):
    spec = candidate.launch if candidate else None
    terminal, worker_args = _remove_option(arguments, '--terminal')
    if terminal is not None and not valid_handle(terminal, 'term_'):
        raise LaunchError('dispatch_terminal_invalid')
    flags = [item.partition('=')[0] for item in worker_args if item.startswith('--')]
    owned = {'--agent', '--model', '--effort', '--terminal', '--json', '--full', '--help'}
    if owned.intersection(flags) or len({'--spec', '--spec-file', '--task'}.intersection(flags)) != 1:
        raise LaunchError('dispatch_arguments_invalid')
    timeout_ms, _ = _remove_option(worker_args, '--timeout-ms')
    try:
        timeout = max(120, int(timeout_ms) / 1000 + 30) if timeout_ms is not None else 120
    except (ValueError, OverflowError):
        raise LaunchError('dispatch_arguments_invalid') from None
    if '--from' not in flags and valid_handle(os.environ.get('ORCA_TERMINAL_HANDLE'), 'term_'):
        worker_args.extend(['--from', os.environ['ORCA_TERMINAL_HANDLE']])
    if deviation:
        launch_args = ['--terminal', terminal] if terminal else [
            '--agent', deviation.agent, '--model', deviation.model, '--effort', deviation.effort,
        ]
        check = nullcontext()
    elif spec.method == 'agyw':
        check = checked_launch(conn, spec, accounts, spec.account, now=now, quota_rules=quota_rules)
        if not terminal:
            worktree, worker_args = _remove_option(worker_args, '--worktree')
            if {'--repo', '--name', '--base-branch', '--on', '--setup', '--display-name', '--comment'}.intersection(flags):
                raise LaunchError('dispatch_agy_worktree_required')
            with check as account:
                create = launch_argv(spec, worktree=worktree or 'current', spec_file='-', account=account)
            for flag in ('--environment', '--pairing-code'):
                value, _ = _remove_option(worker_args, flag)
                if value:
                    create.extend([flag, value])
            result = call_orca(create)
            row = result.get('terminal')
            terminal = row.get('handle') if isinstance(row, dict) else None
            if not valid_handle(terminal, 'term_'):
                raise LaunchError('launch_receipt_invalid')
            check = checked_launch(conn, spec, accounts, spec.account, now=now, quota_rules=quota_rules)
        launch_args = ['--terminal', terminal]
    elif spec.method == 'orca' and not terminal:
        check = checked_launch(conn, spec, accounts, spec.account, now=now, quota_rules=quota_rules)
        launch_args = worker_selection(spec)
    else:
        raise LaunchError('launch_unavailable')
    with check:
        result = call_orca([*_START, *launch_args, *worker_args, '--json'], timeout=timeout)
    dispatch_id = result.get('dispatchId')
    if not valid_handle(dispatch_id, 'ctx_') or not valid_handle(result.get('taskId'), 'task_'):
        raise LaunchError('launch_receipt_invalid')
    # Orca returns success for a durable dispatch whose first turn is unobserved.
    if result.get('state') not in ('ready', 'outcome_unknown', 'turn_start_unobserved', 'start_unconfirmed'):
        raise LaunchError(f'launch_outcome_unknown {dispatch_id}')
    return result


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == 'audit':
        from .router.dispatch_audit import audit_main

        return audit_main(argv[1:])
    parser = FixedErrorParser(prog='opena2a dispatch', description='Recommend, start and record a worker.')
    parser.add_argument('--role', required=True, choices=ROLES)
    parser.add_argument('--task', required=True)
    parser.add_argument('--specialty')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--candidate')
    selection.add_argument('--deviate', action='store_true')
    parser.add_argument('--agent')
    parser.add_argument('--model')
    parser.add_argument('--effort')
    parser.add_argument('--reason')
    try:
        divider = argv.index('--') if '--' in argv else len(argv)
        args = parser.parse_args(argv[:divider])
        worker_args = argv[divider + 1:]
        fields = (args.agent, args.model, args.effort, args.reason)
        if not worker_args or (not all(fields) if args.deviate else any(field is not None for field in fields)):
            parser.error('worker arguments and valid selection are required')
        deviation = Deviation(*fields) if args.deviate else None
        now, today = _clock()
        rules, accounts, quota_rules = load_route_rules(), load_accounts(), load_quota_rules()
        with closing(open_db()) as conn:
            choice, _ = choose(conn, RouteRequest(args.role, args.task, args.specialty), rules, accounts,
                               quota_rules, now, today, brief=True)
            candidate = None
            if not deviation:
                candidate = choice.primary
                if args.candidate:
                    ranked = (choice.primary, *choice.fallbacks)
                    candidates = (item for root in ranked if root for item in (root, root.worker) if item)
                    candidate = next((item for item in candidates if item.candidate_id == args.candidate), None)
                if candidate is None:
                    raise ReportError('candidate_unknown' if args.candidate else 'no_eligible_candidate')
            result = _start_worker(conn, candidate, deviation, worker_args, accounts, quota_rules, now)
            candidate_id = 'deviation' if deviation else candidate.candidate_id
            dispatch_id = result['dispatchId']
            expected = deviation or candidate
            cli_model = deviation.model if deviation else candidate.cli_model_id
            if (result.get('agent') not in (None, expected.agent)
                    or result.get('model') not in (None, expected.model, cli_model)
                    or (expected.effort is not None and result.get('effort') not in (None, expected.effort))):
                raise LaunchError(f'dispatch_identity_mismatch {dispatch_id} {choice.route_id} {candidate_id}')
            try:
                link = DispatchLink(dispatch_id, result.get('runId'), deviation)
                started, _ = _clock()
                windows = [] if deviation else latest_quota(conn, accounts, started, quota_rules)
                record_start(conn, choice.route_id, candidate_id, started, windows, link=link)
            except (OSError, ValueError, sqlite3.Error):
                print(f'dispatch_record_failed {dispatch_id} {choice.route_id} {candidate_id}', file=sys.stderr)
                return 2
        label = f'deviation:{deviation.reason}' if deviation else candidate_id
        print(f'dispatched {dispatch_id} route {choice.route_id} {label}')
        return 0
    except (LaunchError, LockBusy) as error:
        print(error, file=sys.stderr)
        return 2
    except (AccountError, StoreError, OSError, ValueError, sqlite3.Error, KeyError, TypeError, OverflowError) as error:
        return print_route_error(error)
