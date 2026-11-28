"""Preview or coordinate an approved local agy switch."""

import argparse
from contextlib import ExitStack, contextmanager
from datetime import date
import json
import os
import re
import socket
import sqlite3
import struct
import sys

from .daemon.service import LockBusy
from .ops.agy_switch import RESTORE_EVIDENCE, STEPS, Plan, SwitchError
from .ops.agy_switch_host import LocalHost, launch_fence, switch_fence
from .ops.repairs import report_failure
from .paths import data_dir
from .platform_compat import chmod_private, private_dir_ok, private_file_ok
from .quota.accounts import AccountError, is_account_id
from .runner import CommandError
from .store import StoreError

_PLAN = re.compile(r'[0-9a-f]{32}')
_TAB = re.compile(r'tab-[1-9][0-9]{0,3}')
_REQUEST_LIMIT = 4096
_REPLY_LIMIT = 192 * 1024
_OK = frozenset({'plan', 'status', 'idle', 'confirmed', 'already_confirmed', 'revoked',
                 'exit_sent', 'exited', 'prepared', 'imported', 'switched', 'switched_token_stale',
                 'verified', 'rolled_back',
                 'restore_sent', 'restored', 'mail_accepted', 'terminal_sent', 'resumed', 'finished', 'archived',
                 'routes_applied', 'routes_verified', 'observing', 'observed', 'hold_released'})
_EVIDENCE = ('idle', 'timer', 'stalled', 'quota-matches', *RESTORE_EVIDENCE,
             'composer-empty', 'progress-observed')


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise SwitchError('invalid_arguments')


@contextmanager
def control_socket(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    meta = path.parent.lstat()
    if not private_dir_ok(meta):
        raise SwitchError('control_permissions')
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(os.fspath(path))
        try:
            chmod_private(path, 0o600)
            listener.listen(4)
            listener.settimeout(1)
            yield listener
        finally:
            path.unlink(missing_ok=True)


def _credentials(connection):
    size = struct.calcsize('3i')
    return struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))


def _request_valid(request):
    fields = {'step', 'tab', 'evidence', 'approved_by', 'asked_at', 'operator_proxy'}
    if not isinstance(request, dict) or request.keys() - fields:
        return False
    step, tab, evidence, approved_by, asked_at = (request.get(key) for key in (
        'step', 'tab', 'evidence', 'approved_by', 'asked_at'))
    if step == 'confirm':
        if 'operator_proxy' in request and (request['operator_proxy'] is not True or approved_by != 'human'):
            return False
        return (tab is None and evidence is None and approved_by in (None, 'human')
                and (asked_at is None or approved_by == 'human' and isinstance(asked_at, str) and len(asked_at) == 20))
    if approved_by is not None or asked_at is not None or 'operator_proxy' in request:
        return False
    if step == 'revoke':
        return tab is None and evidence is None
    return (step in STEPS
            and (tab is None or isinstance(tab, str) and _TAB.fullmatch(tab))
            and (evidence is None or evidence in _EVIDENCE))


def receive_request(listener, plan):
    connection, _ = listener.accept()
    with connection:
        connection.settimeout(3)
        try:
            peer, uid, _ = _credentials(connection)
            if uid != os.getuid() or peer <= 1:
                return
            raw, _, flags, _ = connection.recvmsg(_REQUEST_LIMIT)
            request = json.loads(raw)
            if flags & socket.MSG_TRUNC or not _request_valid(request):
                view = plan.view('invalid_arguments')
            else:
                view = plan.request(pid=peer, **request)
        except (ValueError, OSError, KeyError, TypeError, AttributeError, CommandError, AccountError,
                StoreError, sqlite3.Error, RecursionError):
            view = plan.view('control_failed')
        try:
            connection.sendall(json.dumps(view).encode())
        except OSError:
            # The committed step receipt remains available if the client disconnected.
            pass


def send_request(endpoint, request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as connection:
        connection.settimeout(180)
        connection.connect(os.fspath(endpoint))
        _, uid, _ = _credentials(connection)
        if uid != os.getuid():
            raise SwitchError('control_permissions')
        connection.sendall(json.dumps(request).encode())
        reply, _, flags, _ = connection.recvmsg(_REPLY_LIMIT)
        if flags & socket.MSG_TRUNC:
            raise SwitchError('control_failed')
        return json.loads(reply)


def _emit(view, machine):
    print(json.dumps(view, ensure_ascii=True, indent=None if machine else 2), flush=True)


def _serve(host, plan, *, machine, release_launches):
    endpoint = host.root / (plan.id + '.sock')
    with control_socket(endpoint) as listener:
        host.record(plan)
        _emit(plan.view(), machine)
        launches_released = False
        try:
            while True:
                try:
                    try:
                        plan.poll_recovery()
                        state = plan.poll_observation()
                    except (AccountError, CommandError, OSError, StoreError, sqlite3.Error, ValueError):
                        if not plan.has_drafts:
                            raise
                        plan.proxy_review = plan.proxy_review or 'recovery_incomplete'
                        state = None
                    if not plan.finished and not plan.has_drafts and plan.clock() >= plan.deadline:
                        break
                    if plan.finished:
                        if not launches_released:
                            release_launches()
                            launches_released = True
                        if state != 'observing':
                            break
                    receive_request(listener, plan)
                except TimeoutError:
                    pass
                except KeyboardInterrupt:
                    if not plan.has_drafts:
                        raise
                    _emit(plan.view('drafts_held'), machine)
        finally:
            plan.interrupt_observation()
    state = plan.watch.state if plan.watch else 'not_started'
    code = 'plan_expired'
    if plan.finished:
        code = 'finished' if state in ('not_started', 'observed') else state
    _emit(plan.view(code), machine)
    if not plan.finished:
        report_failure('agy_switch', code)
    return 0 if code == 'finished' else 1


def _archived_status(root, plan_id):
    path = root / (plan_id + '.json')
    metadata = path.lstat()
    if not private_file_ok(metadata) or metadata.st_size > 4 * 1024 * 1024:
        raise SwitchError('control_permissions')
    record = json.loads(path.read_text(encoding='utf-8'))
    view = record['view']
    if view.get('plan_id') != plan_id:
        raise SwitchError('control_failed')
    if view.get('observation', {}).get('state') == 'observing':
        view['observation']['state'] = 'observation_missing'
    if recovery := view.get('draft_recovery'):
        recovery['message'] = ('The executor stopped with drafts in memory. '
                               'Use the listed handles to check retained terminal output.')
    return dict(view, code='archived')


def main(argv=None):
    parser = _Parser(prog='opena2a agy', description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest='command', required=True)
    switch = sub.add_parser('switch', allow_abbrev=False)
    mode = switch.add_mutually_exclusive_group(required=True)
    mode.add_argument('--to')
    mode.add_argument('--confirm', metavar='PLAN_ID')
    mode.add_argument('--revoke', metavar='PLAN_ID', help='stop progress on this plan and allow recovery')
    mode.add_argument('--plan-id')
    switch.add_argument('--plan', action='store_true', help='read-only preview')
    switch.add_argument('--scope', choices=('default-home', 'all-agy'))
    switch.add_argument('--pause-until', metavar='YYYY-MM-DD')
    switch.add_argument('--step', choices=(*STEPS, 'release-hold'))
    switch.add_argument('--tab')
    switch.add_argument('--approved-by', choices=('human',), help='record explicit Human approval for --confirm')
    switch.add_argument('--operator-proxy', action='store_true',
                        help='request or confirm Human-approved input to idle default-HOME tabs')
    switch.add_argument('--asked-at', metavar='UTC_TIMESTAMP', help='when the terminal asked Human for approval')
    switch.add_argument('--evidence', choices=_EVIDENCE)
    switch.add_argument('--event-id')
    switch.add_argument('--json', action='store_true')
    machine = False
    try:
        args = parser.parse_args(argv)
        machine = args.json
        if not sys.platform.startswith('linux'):
            raise SwitchError('unsupported_platform')
        if args.to is not None:
            if (not is_account_id(args.to) or args.step or args.tab or args.evidence
                    or args.approved_by is not None or args.asked_at is not None):
                raise SwitchError('invalid_arguments')
            host = LocalHost()
            host.require_target(args.to)
            event = host.require_event(args.event_id) if args.event_id else None
            scope = args.scope or 'default-home'
            until = date.fromisoformat(args.pause_until) if args.pause_until else None
            if (scope == 'all-agy') != (until is not None) or until and until.isoformat() != args.pause_until:
                raise SwitchError('pause_date_required')
            if args.plan:
                plan = Plan(host, args.to, scope, pause_until=until, event=event,
                            operator_proxy=args.operator_proxy)
                _emit(plan.view(preview=True), machine)
                return 0
            with switch_fence(host.home), ExitStack() as stack:
                stack.enter_context(launch_fence(host.home, maintenance=True))
                if scope == 'all-agy':
                    stack.enter_context(launch_fence(host.home, isolated=True, maintenance=True))
                plan = Plan(host, args.to, scope, pause_until=until, event=event, pid=os.getpid(),
                            operator_proxy=args.operator_proxy)
                return _serve(host, plan, machine=machine, release_launches=stack.close)
        plan_id = args.confirm or args.revoke or args.plan_id
        if (not plan_id or not _PLAN.fullmatch(plan_id) or args.plan or args.scope or args.pause_until or args.event_id
                or (args.plan_id is None) != (args.step is None)):
            raise SwitchError('invalid_arguments')
        root = data_dir() / 'agy-switch'
        if args.step == 'release-hold':
            if (args.tab or args.evidence or args.approved_by is not None or args.asked_at is not None
                    or args.operator_proxy):
                raise SwitchError('invalid_arguments')
            code = LocalHost().release_launches(_archived_status(root, plan_id), os.getpid())
            _emit({'plan_id': plan_id, 'code': code}, machine)
            return 0
        step = 'confirm' if args.confirm else 'revoke' if args.revoke else args.step
        request = {'step': step, 'tab': args.tab, 'evidence': args.evidence,
                   'approved_by': args.approved_by, 'asked_at': args.asked_at}
        if args.operator_proxy:
            request['operator_proxy'] = True
        if not _request_valid(request):
            raise SwitchError('invalid_arguments')
        try:
            view = send_request(root / (plan_id + '.sock'), request)
        except (FileNotFoundError, ConnectionRefusedError):
            if request['step'] not in ('status', 'observe'):
                raise SwitchError('plan_not_running') from None
            view = _archived_status(root, plan_id)
            if request['step'] == 'observe':
                view['code'] = view.get('observation', {}).get('state', 'not_started')
        if not isinstance(view, dict) or view.get('plan_id') != plan_id:
            raise SwitchError('control_failed')
        _emit(view, machine)
        return 0 if view.get('code') in _OK else 1
    except (SwitchError, LockBusy) as error:
        code = str(error)
    except (CommandError, AccountError) as error:
        code = error.code
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StoreError, sqlite3.Error, RecursionError):
        code = 'switch_unavailable'
    _emit({'code': code}, machine)
    if code in ('switch_unavailable', 'control_failed'):
        report_failure('agy_switch', code)
    return 2
