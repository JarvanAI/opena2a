"""Preview and authorize a Claude Code session relocation."""

import argparse
import json
import os

from .daemon.service import LockBusy
from .ops.agy_switch import SwitchError
from .ops.operation_plan import OperationPlans, PlanError
from .ops.session_relocate import RelocationHost, RelocateError
from .paths import data_dir
from .runner import CommandError
from .sessions.relocation import RelocationError


def main(argv=None):
    parser = argparse.ArgumentParser(prog='opena2a session')
    commands = parser.add_subparsers(dest='command', required=True)
    relocate = commands.add_parser('relocate')
    action = relocate.add_mutually_exclusive_group(required=True)
    action.add_argument('--terminal')
    action.add_argument('--confirm')
    action.add_argument('--revoke')
    relocate.add_argument('--to')
    relocate.add_argument('--dry-run', action='store_true')
    relocate.add_argument('--approved-by', choices=('human',))
    relocate.add_argument('--asked-at')
    args = parser.parse_args(argv)
    try:
        if args.terminal:
            if not args.to or args.approved_by or args.asked_at:
                raise PlanError('invalid_arguments')
            spec = RelocationHost().inspect(args.terminal, args.to)
            view = dict(code='preview', files=['session_jsonl', 'project_memory'],
                        retained=['file_history', 'session_env', 'history_index'],
                        steps=['backup', 'exit', 'move', 'resume', 'verify', 'rebind', 'close'],
                        rollback=['restore_files', 'restore_binding', 'preserve_original_tab'])
            if not args.dry_run:
                store = OperationPlans(data_dir() / 'session-relocate')
                view.update(code='awaiting_approval', plan_id=store.create(spec))
        else:
            if args.to or args.dry_run or args.asked_at and not args.approved_by or args.revoke and args.approved_by:
                raise PlanError('invalid_arguments')
            store = OperationPlans(data_dir() / 'session-relocate')
            record = store.authorize(args.confirm or args.revoke, RelocationHost(), pid=os.getpid(),
                                     human=args.approved_by == 'human', asked_at=args.asked_at,
                                     revoke=args.revoke is not None)
            view = dict(code='revoked' if args.revoke else 'approved', plan_id=record['id'])
        print(json.dumps(view))
        return 0
    except (PlanError, RelocateError, RelocationError, LockBusy, SwitchError) as error:
        code = str(error)
    except CommandError as error:
        code = error.code
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        code = 'relocation_unavailable'
    print(json.dumps({'code': code}))
    return 2
