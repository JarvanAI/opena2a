"""Manage local rootorc backups, handoffs and takeovers."""

import argparse
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3

from .daemon.events import BACKUP_REVIEW_CODE, DAEMON_CODE_STALE
from .daemon.service import DaemonError, _service_secret, health, private_lock
from .ops.agy_switch import SwitchError, agyw_home
from .ops.agy_switch_host import default_home
from .ops.coordination import CoordinationError
from .ops.operation_plan import OperationPlans, PlanError, route_selector
from .ops.playbooks import PlaybookError
from .ops.rootorc_bind import bind_membership
from .ops.rootorc_handoff import (
    RootorcHost, catalog_routes, open_backup_events, prepare_takeover, read_takeover, reconcile_takeover,
    record_handoff, take_over, take_over_agent, transfer_status,
)
from .ops.session_relocate import RelocateError
from .paths import data_dir, db_path, use_path_home
from .quota.accounts import AccountError, is_agyw_profile, load_accounts
from .quota.model import QuotaSourceError
from .router.launch import LaunchError
from .runner import CommandError
from .sessions.relocation import RelocationError
from .store import StoreError, open_db_readonly
from .timeutil import format_utc, parse_iso, utc_now


def _agyw_base_home() -> Path | None:
    home = default_home()
    try:
        actual = Path.home().resolve()
    except (OSError, RuntimeError):
        raise SwitchError('default_home_required') from None
    if actual == home:
        return None
    if is_agyw_profile(actual.name) and actual == agyw_home(home, actual.name):
        return home
    raise SwitchError('default_home_required')


def _backup_status(record):
    approval = record['approval']
    selectors = (approval or {}).get('routes')
    view = dict(code=record['phase'], plan_id=record['id'], revoked=record['revoked'],
                approved=approval is not None,
                approved_routes=None if selectors is None else [route_selector(route) for route in selectors],
                last_review=None, open_events=[])
    review = record.get('last_review')
    if isinstance(review, dict):
        code = review.get('code')
        if isinstance(code, str) and BACKUP_REVIEW_CODE.fullmatch(code):
            try:
                view['last_review'] = {'code': code, 'at': parse_iso(review.get('at'))}
            except (ValueError, OverflowError):
                pass
    root = data_dir()
    if db_path().is_file():
        try:
            secret = _service_secret(root, create=False)
            with closing(open_db_readonly()) as conn:
                view['open_events'] = open_backup_events(conn, secret, record['spec'])
        except (OSError, sqlite3.Error, ValueError):
            pass
    _, heartbeat = health(root)
    view['daemon_code_stale'] = DAEMON_CODE_STALE in heartbeat.get('degraded', ())
    recovery = transfer_status(record)
    if recovery:
        view['recovery'] = recovery
    return view


def main(argv=None):
    parser = argparse.ArgumentParser(prog='opena2a rootorc')
    commands = parser.add_subparsers(dest='command', required=True)
    backup = commands.add_parser('backup')
    action = backup.add_mutually_exclusive_group(required=True)
    action.add_argument('--terminal')
    action.add_argument('--confirm')
    action.add_argument('--revoke')
    action.add_argument('--status')
    action.add_argument('--list', action='store_true')
    backup.add_argument('--approved-by', choices=('human',))
    backup.add_argument('--asked-at')
    backup.add_argument('--route', action='append', metavar='AGENT/MODEL/EFFORT',
                        help='Limit confirmation to a planned route (repeatable)')
    bind = commands.add_parser('bind')
    bind.add_argument('--terminal', required=True)
    bind.add_argument('--project', required=True)
    bind.add_argument('--project-name')
    bind.add_argument('--run-title')
    bind.add_argument('--dry-run', action='store_true')
    handoff = commands.add_parser('handoff')
    handoff.add_argument('--plan-id', required=True)
    handoff.add_argument('--file')
    handoff.add_argument('--after')
    takeover = commands.add_parser('takeover')
    target = takeover.add_mutually_exclusive_group(required=True)
    target.add_argument('--plan-id')
    target.add_argument('--agent')
    take_action = takeover.add_mutually_exclusive_group(required=True)
    take_action.add_argument('--prepare', action='store_true')
    take_action.add_argument('--read', action='store_true')
    take_action.add_argument('--commit', action='store_true')
    take_action.add_argument('--reconcile', action='store_true')
    take_action.add_argument('--rollback', action='store_true')
    takeover.add_argument('--digest')
    takeover.add_argument('--offset', type=int)
    takeover.add_argument('--limit', type=int)
    takeover.add_argument('--handoff-file')
    takeover.add_argument('--approved-by', choices=('human',))
    takeover.add_argument('--asked-at')
    takeover.add_argument('--direct', action='store_true')
    takeover.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    reason = None
    try:
        home = _agyw_base_home()
        with use_path_home(home):
            return _run(args, home)
    except (PlanError, RelocateError, RelocationError, PlaybookError, DaemonError, SwitchError, CoordinationError) as error:
        code = str(error)
        reason = getattr(error, 'reason', None)
    except (CommandError, AccountError, StoreError, LaunchError, QuotaSourceError) as error:
        code = error.code
    except Exception:
        code = 'backup_unavailable'
    view = {'code': code}
    if reason:
        view['reason'] = reason
    print(json.dumps(view))
    return 2


def _run(args, home):
    if args.command == 'bind':
        view = bind_membership(RootorcHost(home=home), args.terminal, project_id=args.project,
                               project_name=args.project_name, run_title=args.run_title, dry_run=args.dry_run)
        print(json.dumps(view))
        return 0
    store = OperationPlans(data_dir() / 'rootorc-backup')
    if args.command == 'handoff':
        code = record_handoff(store, args.plan_id, RootorcHost(home=home), pid=os.getpid(),
                              envelope=args.file, anchor=args.after)
        print(json.dumps(dict(code=code, plan_id=args.plan_id)))
        return 0
    if args.command == 'takeover':
        if ((args.approved_by or args.asked_at) and not (args.prepare or args.commit)
                or args.asked_at is not None and not args.approved_by
                or args.direct and not args.commit
                or args.handoff_file is not None and not (args.prepare or args.commit and args.direct)
                or args.dry_run and args.agent is None):
            raise PlanError('invalid_arguments')
        if args.agent is not None and (not args.commit or args.direct or any(
            value is not None for value in (args.digest, args.offset, args.limit, args.handoff_file)
        )):
            raise PlanError('invalid_arguments')
        host, pid = RootorcHost(home=home), os.getpid()
        approval = dict(human=args.approved_by == 'human', asked_at=args.asked_at)
        if args.agent is not None:
            view = take_over_agent(store, args.agent, host, pid=pid, dry_run=args.dry_run, **approval)
            print(json.dumps(view, ensure_ascii=False))
            return 0 if view['code'] in ('preview', 'taken_over') else 2
        if args.read:
            view = read_takeover(store, args.plan_id, host, pid=pid, digest=args.digest,
                                 offset=0 if args.offset is None else args.offset,
                                 limit=6000 if args.limit is None else args.limit)
        elif args.prepare:
            view = prepare_takeover(store, args.plan_id, host, pid=pid, handoff_file=args.handoff_file, **approval)
        elif args.reconcile or args.rollback:
            view = reconcile_takeover(store, args.plan_id, host, pid=pid, rollback=args.rollback)
        else:
            view = dict(code=take_over(store, args.plan_id, host, pid=pid, direct=args.direct,
                                       handoff_file=args.handoff_file, **approval))
        print(json.dumps(view, ensure_ascii=False))
        return 0
    if ((args.approved_by or args.route) and not args.confirm
            or args.asked_at and not args.approved_by):
        raise PlanError('invalid_arguments')
    if args.list:
        view = {'plans': [dict(plan_id=item['id'], code=item['phase'], revoked=item['revoked'])
                          for item in store.records()]}
    elif args.status:
        view = _backup_status(store.read(args.status))
    elif args.terminal:
        host = RootorcHost(home=home)
        accounts = load_accounts()
        claude = [account for account in accounts if account.agent == 'claude' and account.tracked]
        if len(claude) != 1:
            raise PlanError('claude_account_unverified')
        now = format_utc()
        with closing(open_db_readonly()) as conn:
            routes = catalog_routes(conn, accounts, now)
        if not routes:
            raise PlanError('backup_routes_unavailable')
        spec = host.prepare_backup(args.terminal, claude[0], routes)
        store._private_root()
        with private_lock(store.root / 'allocation.lock', blocking=False):
            if any(record['spec']['registry'] == spec['registry'] and (
                record['phase'] not in ('planned', 'closed', 'taken_over') or (
                    record['phase'] == 'planned' and not record['revoked']
                    and utc_now(now) < utc_now(record['expires_at'])
                )
            ) for record in store.records()):
                raise PlanError('backup_plan_exists')
            plan_id = store.create(spec, ttl=timedelta(days=7))
        view = dict(code='awaiting_approval', plan_id=plan_id, routes=[
            dict(agent=item['agent'], model=item['model'], effort=item['effort'], account=item['account'])
            for item in routes
        ], handoff_command=f'opena2a rootorc handoff --plan-id {plan_id} --file <private-file>')
    else:
        record = store.authorize(args.confirm or args.revoke, RootorcHost(home=home), pid=os.getpid(),
                                 human=args.approved_by == 'human', asked_at=args.asked_at,
                                 revoke=args.revoke is not None, routes=args.route)
        view = dict(code='revoked' if args.revoke else 'approved', plan_id=record['id'])
    print(json.dumps(view))
    return 0
