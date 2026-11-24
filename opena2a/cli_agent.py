"""CLI for native Orca agent registration and mail."""

import json

from .cli_registry import _Parser, _scoped_arguments, _settings
from .ops.agent_init import init_agent
from .ops.agent_send import MESSAGE_TYPES, PRIORITIES, SendError, send_agent
from .registry import ConflictError, RegistryError
from .runner import CommandError


def _parser():
    scoped = _scoped_arguments()
    scoped.add_argument('--environment', help='Orca runtime selector')
    scoped.add_argument('--json', action='store_true', help='emit JSON (default)')
    parser = _Parser(prog='opena2a agent', description='Register and message scoped Orca agents')
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', parents=[scoped], help='register a live Orca terminal')
    init.add_argument('name', metavar='agent_name')
    for option in ('role', 'description', 'brand', 'model', 'effort', 'terminal'):
        init.add_argument(f'--{option}')
    init.add_argument('--alias', dest='aliases', action='append', default=[])
    init.add_argument('--no-rename', action='store_true', help='keep the current Orca tab title')
    init.add_argument('--rebind', action='store_true', help='move or replace a non-rootorc binding')

    send = commands.add_parser('send', parents=[scoped], help='deliver mail through native Orca orchestration')
    send.add_argument('--to', required=True, help='canonical agent name or unique alias')
    send.add_argument('--subject', required=True)
    send.add_argument('--body', required=True)
    send.add_argument('--type', dest='message_type', choices=MESSAGE_TYPES, default='status')
    send.add_argument('--priority', choices=PRIORITIES)
    send.add_argument('--thread-id')
    send.add_argument('--retry-request', help='UUID4 to replay a native send request')
    send.add_argument('--from', dest='sender')
    send.add_argument('--from-agent', help='canonical sender agent name')
    send.add_argument('--on', help='paired Orca server')
    send.add_argument('--follow-up', action='store_true', help='allow a settled worker to receive a follow-up task')
    send.add_argument('--allow-long', action='store_true', help='allow more than 1200 characters or 20 lines')
    return parser


def main(argv=None):
    try:
        args = _parser().parse_args(argv)
        scope, database, environment, runtime_id = _settings(args)
        values = {key: value for key, value in vars(args).items()
                  if key not in ('command', 'authority', 'profile', 'db', 'environment', 'json')}
        operation = init_agent if args.command == 'init' else send_agent
        result = operation(database, scope, environment=environment, runtime_id=runtime_id, **values)
    except (RegistryError, CommandError) as error:
        result = {'result': 'ERROR', 'code': str(error)}
        if isinstance(error, ConflictError) and error.agent_name:
            result['hint'] = f'use opena2a rootorc takeover --agent {error.agent_name}'
        if isinstance(error, SendError):
            result.update(retry_request=error.retry_request, reason=error.reason)
    except OSError:
        result = {'result': 'ERROR', 'code': 'registry_operation_failed'}
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result['result'] == 'ERROR' else 0
