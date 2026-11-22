"""Preview and authorize a Claude Code session relocation."""

import argparse
import json
import os

from .daemon.service import DaemonError
from .ops.agy_switch import SwitchError
from .ops.coordination import CoordinationError
from .ops.operation_plan import OperationPlans, PlanError
from .ops.playbooks import PlaybookError
from .ops.session_relocate import RelocationHost, RelocateError, create_plan, execute, resume, rollback
from .paths import data_dir
from .runner import CommandError
from .sessions.relocation import RelocationError


def _config_env_mode(spec):
    return 'explicit' if 'CLAUDE_CONFIG_DIR' in spec['source_env'] else 'inherited'


def main(argv=None):
    parser = argparse.ArgumentParser(prog='opena2a session')
    commands = parser.add_subparsers(dest='command', required=True)
    relocate = commands.add_parser('relocate')
    action = relocate.add_mutually_exclusive_group(required=True)
    action.add_argument('--terminal')
    action.add_argument('--confirm')
    action.add_argument('--revoke')
    action.add_argument('--apply')
    action.add_argument('--rollback')
    action.add_argument('--status')
    relocate.add_argument('--to')
    relocate.add_argument('--dry-run', action='store_true')
    relocate.add_argument('--approved-by', choices=('human',))
    relocate.add_argument('--asked-at')
    helper = commands.add_parser('resume', help=argparse.SUPPRESS)
    helper.add_argument('--plan-id', required=True)
    args = parser.parse_args(argv)
    reason = None
    try:
        store = OperationPlans(data_dir() / 'session-relocate')
        if args.command == 'resume':
            resume(store, args.plan_id, RelocationHost(), pid=os.getpid())
            return 0
        if args.apply or args.rollback or args.status:
            if args.to or args.dry_run or args.approved_by or args.asked_at:
                raise PlanError('invalid_arguments')
            plan_id = args.apply or args.rollback or args.status
            if args.status:
                record = store.read(plan_id)
                view = dict(code=record['phase'], plan_id=plan_id, revoked=record['revoked'],
                            conflicts=len(record.get('memory_conflicts', ())))
                spec = record['spec']
                shared = spec.get('launcher_shared_write')
                if isinstance(shared, bool):
                    view['launcher_shared_write'] = shared
                if 'source_env' in spec:
                    view['config_env'] = _config_env_mode(spec)
            else:
                operation = execute if args.apply else rollback
                view = dict(code=operation(store, plan_id, RelocationHost(), pid=os.getpid()), plan_id=plan_id)
        elif args.terminal:
            if not args.to or args.approved_by or args.asked_at:
                raise PlanError('invalid_arguments')
            spec = RelocationHost().inspect(args.terminal, args.to)
            memory = spec.get('memory', {})
            view = dict(code='preview', files=['session_jsonl', 'project_memory'],
                        launcher=spec['launcher'], launcher_shared_write=spec['launcher_shared_write'],
                        config_env=_config_env_mode(spec),
                        retained=['file_history', 'session_env', 'history_index'],
                        memory={key: len(memory.get(key, ())) for key in ('files', 'conflicts')},
                        steps=['backup', 'exit', 'move', 'resume', 'verify', 'rebind', 'close'],
                        rollback=['restore_files', 'restore_binding', 'preserve_original_tab'])
            if not args.dry_run:
                view.update(code='awaiting_approval', plan_id=create_plan(store, spec))
        else:
            if args.to or args.dry_run or args.asked_at and not args.approved_by or args.revoke and args.approved_by:
                raise PlanError('invalid_arguments')
            record = store.authorize(args.confirm or args.revoke, RelocationHost(), pid=os.getpid(),
                                     human=args.approved_by == 'human', asked_at=args.asked_at,
                                     revoke=args.revoke is not None)
            view = dict(code='revoked' if args.revoke else 'approved', plan_id=record['id'])
        if view['code'] == 'replacement_onboarding':
            view['recommended_action'] = 'rollback'
        print(json.dumps(view))
        return 0
    except (PlanError, RelocateError, RelocationError, PlaybookError, DaemonError, SwitchError, CoordinationError) as error:
        code = str(error)
        reason = getattr(error, 'reason', None)
    except CommandError as error:
        code = error.code
    except Exception:
        code = 'relocation_unavailable'
    view = {'code': code}
    if reason:
        view['reason'] = reason
    print(json.dumps(view))
    return 2
