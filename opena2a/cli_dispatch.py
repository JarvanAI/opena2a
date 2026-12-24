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
from .router.reservations import ReservationError, acquire_reservation, limiting_window, release_reservation
from .router.rules import DIFFICULTIES, ROLES, load_route_rules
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


def _start_worker(conn, candidate, deviation, arguments, accounts, quota_rules, now, *, reuse_warm=False):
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
    warm_terminal = None
    if reuse_warm and not terminal and candidate is not None:
        from .router.warm import find_warm_terminal

        worktree, cold_args = _remove_option(worker_args, '--worktree')
        placement = {'--on', '--environment', '--pairing-code', '--repo', '--name',
                     '--base-branch', '--display-name', '--comment', '--setup'}
        if not placement.intersection(flags):
            account = next(item for item in accounts if item.id == candidate.account)
            warm_terminal, reason = find_warm_terminal(candidate, worktree_path=worktree or 'current', account=account)
            sender, _ = _remove_option(worker_args, '--from')
            if warm_terminal and warm_terminal == sender:
                warm_terminal, reason = None, 'warm_terminal_is_sender'
            if warm_terminal:
                terminal, worker_args = warm_terminal, cold_args
            elif reason:
                print(f'Warning {reason}', file=sys.stderr)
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
    elif spec.method == 'orca' and (not terminal or warm_terminal):
        check = checked_launch(conn, spec, accounts, spec.account, now=now, quota_rules=quota_rules)
        launch_args = ['--terminal', warm_terminal] if warm_terminal else worker_selection(spec)
    else:
        raise LaunchError('launch_unavailable')
    with check:
        try:
            result = call_orca([*_START, *launch_args, *worker_args, '--json'], timeout=timeout)
        except LaunchError as error:
            if error.code == 'launch_receipt_invalid':
                raise LaunchError('launch_outcome_unknown') from None
            raise
    dispatch_id = result.get('dispatchId')
    if not valid_handle(dispatch_id, 'ctx_') or not valid_handle(result.get('taskId'), 'task_'):
        raise LaunchError('launch_outcome_unknown')
    # Orca returns success for a durable dispatch whose first turn is unobserved.
    if result.get('state') not in ('ready', 'outcome_unknown', 'turn_start_unobserved', 'start_unconfirmed'):
        raise LaunchError(f'launch_outcome_unknown {dispatch_id}')
    return result


def _estimated_points(candidate, rules):
    window = limiting_window(candidate.quota)
    if window and window.estimate.median_points is not None:
        return window.estimate.median_points
    return rules.min_unknown_remaining_points


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == 'audit':
        from .router.dispatch_audit import audit_main

        return audit_main(argv[1:])
    parser = FixedErrorParser(prog='opena2a dispatch', description='Recommend, start and record a worker.')
    parser.add_argument('--role', required=True, choices=ROLES)
    parser.add_argument('--task', required=True)
    parser.add_argument('--difficulty', choices=DIFFICULTIES, default=None)
    parser.add_argument('--domain', default=None,
                        help='Optional domain overlay configured in the active strategy.')
    parser.add_argument('--specialty')
    parser.add_argument('--reuse-warm', action='store_true', help='Reuse a verified idle terminal when available.')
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
        if args.domain is not None and args.specialty is not None and args.domain != args.specialty:
            parser.error('domain and specialty conflict')
        worker_args = argv[divider + 1:]
        fields = (args.agent, args.model, args.effort, args.reason)
        if not worker_args or (not all(fields) if args.deviate else any(field is not None for field in fields)):
            parser.error('worker arguments and valid selection are required')
        deviation = Deviation(*fields) if args.deviate else None
        now, today = _clock()
        rules, accounts, quota_rules = load_route_rules(), load_accounts(), load_quota_rules()
        with closing(open_db()) as conn:
            choice, _ = choose(
                conn, RouteRequest(args.role, args.task, args.specialty, difficulty=args.difficulty, domain=args.domain),
                rules, accounts, quota_rules, now, today, brief=True,
            )
            candidate = reservation_id = None
            if not deviation:
                candidate = choice.primary
                if args.candidate:
                    ranked = (choice.primary, *choice.fallbacks)
                    candidates = (item for root in ranked if root for item in (root, root.worker) if item)
                    candidate = next((item for item in candidates if item.candidate_id == args.candidate), None)
                if candidate is None:
                    raise ReportError('candidate_unknown' if args.candidate else 'no_eligible_candidate')
                ranked = (candidate,) if args.candidate else (candidate, *choice.fallbacks)
                now, _ = _clock()
                reservation_id, candidate = acquire_reservation(
                    conn, candidates=ranked, estimated_points_fn=lambda item: _estimated_points(item, rules),
                    holder=os.environ.get('ORCA_TERMINAL_HANDLE'), now=now,
                )
            try:
                result = _start_worker(conn, candidate, deviation, worker_args, accounts, quota_rules, now,
                                       reuse_warm=args.reuse_warm)
            except (LaunchError, LockBusy) as error:
                if reservation_id and not str(error).startswith('launch_outcome_unknown'):
                    with conn:
                        release_reservation(conn, reservation_id=reservation_id, now=_clock()[0])
                raise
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
                record_start(conn, choice.route_id, candidate_id, started, windows, link=link,
                             reservation_id=reservation_id)
            except (OSError, ValueError, sqlite3.Error):
                print(f'dispatch_record_failed {dispatch_id} {choice.route_id} {candidate_id}', file=sys.stderr)
                return 2
        label = f'deviation:{deviation.reason}' if deviation else candidate_id
        print(f'dispatched {dispatch_id} route {choice.route_id} {label}')
        return 0
    except (LaunchError, LockBusy, ReservationError) as error:
        print(error, file=sys.stderr)
        return 2
    except (AccountError, StoreError, OSError, ValueError, sqlite3.Error, KeyError, TypeError, OverflowError) as error:
        return print_route_error(error)
