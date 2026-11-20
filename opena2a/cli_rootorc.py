"""Create or authorize a local rootorc backup plan."""

import argparse
from contextlib import closing
from datetime import timedelta
import json
import os

from .daemon.service import LockBusy, private_lock
from .ops.agy_switch import SwitchError
from .ops.coordination import CoordinationError
from .ops.operation_plan import OperationPlans, PlanError
from .ops.rootorc_handoff import RootorcHost, catalog_routes, existing_plans
from .ops.session_relocate import RelocateError
from .paths import data_dir
from .quota.accounts import AccountError, load_accounts
from .runner import CommandError
from .store import StoreError, open_db_readonly
from .timeutil import format_utc, utc_now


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
    args = parser.parse_args(argv)
    store = OperationPlans(data_dir() / 'rootorc-backup')
    try:
        if args.approved_by and not args.confirm or args.asked_at and not args.approved_by:
            raise PlanError('invalid_arguments')
        if args.list:
            view = {'plans': [dict(plan_id=item['id'], code=item['phase'], revoked=item['revoked'])
                              for item in existing_plans(store)]}
        elif args.status:
            record = store.read(args.status)
            view = dict(code=record['phase'], plan_id=args.status, revoked=record['revoked'])
        elif args.terminal:
            host = RootorcHost()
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
                ) for record in existing_plans(store)):
                    raise PlanError('backup_plan_exists')
                plan_id = store.create(spec, ttl=timedelta(days=7))
            view = dict(code='awaiting_approval', plan_id=plan_id, routes=[
                dict(agent=item['agent'], model=item['model'], effort=item['effort'], account=item['account'])
                for item in routes
            ])
        else:
            record = store.authorize(args.confirm or args.revoke, RootorcHost(), pid=os.getpid(),
                                     human=args.approved_by == 'human', asked_at=args.asked_at,
                                     revoke=args.revoke is not None)
            view = dict(code='revoked' if args.revoke else 'approved', plan_id=record['id'])
        print(json.dumps(view))
        return 0
    except (PlanError, RelocateError, SwitchError, CoordinationError, LockBusy) as error:
        code = str(error)
    except (CommandError, AccountError) as error:
        code = error.code
    except (OSError, ValueError, TypeError, KeyError, StoreError, RecursionError):
        code = 'backup_unavailable'
    print(json.dumps({'code': code}))
    return 2
