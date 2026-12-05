"""Command-line entry point for Agent Session."""

import argparse
import json
import os
from pathlib import Path
import sys

_HANDOFF_COMMANDS = {
    'handoff': 'Create a handoff envelope',
    'continue': 'Read public dialogue from a previous session',
    'distill': 'Extract decisions from a known session',
    'search': 'Find sessions that match a query',
}


def _read_session(args):
    from .sessions.claude_branch_reader import ClaudeBranchReadError, inspect_transcript, read_transcript_page

    try:
        path = args.transcript.expanduser()
    except RuntimeError as error:
        raise ClaudeBranchReadError('transcript_unavailable') from error
    if args.command == 'inspect':
        return inspect_transcript(path, view=args.view, leaf=args.leaf, history=args.history)
    return read_transcript_page(path, view=args.view, leaf=args.leaf, history=args.history, sha256=args.sha256,
                                selection_id=args.selection_id, cursor=args.cursor, chars=args.chars)


def _config_env_mode(spec):
    return 'explicit' if 'CLAUDE_CONFIG_DIR' in spec['source_env'] else 'inherited'


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] in _HANDOFF_COMMANDS:
        from .handoff.cli import session_main

        return session_main(argv, prog='opena2a session')

    reading = argv and argv[0] in ('inspect', 'read')
    parser_class = argparse.ArgumentParser
    if reading:
        from .sessions.claude_branch_reader import ClaudeBranchReadError

        class _ReaderParser(argparse.ArgumentParser):
            def error(self, message):
                raise ClaudeBranchReadError('invalid_arguments')

        parser_class = _ReaderParser
    parser = parser_class(prog='opena2a session', description='Agent Session (AS)')
    commands = parser.add_subparsers(dest='command', metavar='COMMAND', required=True)
    for name, help_text in _HANDOFF_COMMANDS.items():
        commands.add_parser(name, help=help_text)
    relocate = commands.add_parser('relocate', help='Move a Claude Code session to another worktree')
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
    helper = commands.add_parser('resume')
    helper.add_argument('--plan-id', required=True)
    inspect = commands.add_parser(
        'inspect',
        help='Compatibility alias: inspect a Claude Code transcript (prefer `session continue --inspect`)',
    )
    read = commands.add_parser(
        'read',
        help='Compatibility alias: read a Claude Code page (prefer `session continue --cursor --json`)',
    )
    for command in (inspect, read):
        command.add_argument('--transcript', type=Path, required=True, help='Path to a Claude Code JSONL transcript')
        command.add_argument('--view', choices=('full', 'layered'), default='full',
                             help='Layered view previews agent reports longer than 1200 characters')
        command.add_argument('--leaf', help='Explicit leaf UUID for branch selection')
        command.add_argument('--history', choices=('latest', 'full'), default='latest',
                             help='latest: the latest compaction summary replaces the assistant replies '
                                  'before it; full: keep them')
    read.add_argument('--sha256', required=True, help='Transcript digest from inspect')
    read.add_argument('--selection-id', required=True, help='Selection ID from inspect')
    read.add_argument('--cursor', type=int, default=0, help='Character offset or next_cursor from a previous page')
    read.add_argument('--chars', type=int, default=12000, help='Page size in characters (1–12000)')
    if reading:
        try:
            args = parser.parse_args(argv)
            print(json.dumps(_read_session(args), ensure_ascii=False))
            return 0
        except ClaudeBranchReadError as error:
            print(json.dumps({'result': 'ERROR', 'code': error.reason, **error.details}, ensure_ascii=False))
            return 2
    args = parser.parse_args(argv)

    from .daemon.service import DaemonError
    from .ops.agy_switch import SwitchError
    from .ops.coordination import CoordinationError
    from .ops.operation_plan import OperationPlans, PlanError
    from .ops.playbooks import PlaybookError
    from .ops.session_relocate import RelocationHost, RelocateError, create_plan, execute, resume, rollback
    from .paths import data_dir
    from .runner import CommandError
    from .sessions.relocation import RelocationError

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
