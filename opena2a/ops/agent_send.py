"""Send, check, and reply to mail through Orca orchestration."""

import json
import os
from uuid import UUID, uuid4

from ..daemon.orca import RegistryConfig, RuntimeReader, _identifier, _object, _paged_workers, _rows
from ..registry import AgentRegistry, RegistryError
from ..registry.collect import terminal_projection
from ..registry.schema import agent_name, required_text
from ..runner import ORCA_MAIL_REJECTIONS, ORCA_MAIL_TARGET_REJECTIONS, CommandError, run_command


MESSAGE_TYPES = ('status', 'question', 'handoff', 'merge_ready', 'dispatch', 'escalation', 'decision_gate')
PRIORITIES = ('normal', 'high', 'urgent')
_SETTLED = {'succeeded', 'failed', 'stopped', 'abandoned'}


class SendError(RegistryError):
    def __init__(self, code, retry_request, reason):
        super().__init__(code)
        self.retry_request = retry_request
        self.reason = reason


def _request_id(value):
    if value is None:
        return str(uuid4())
    try:
        request = UUID(value)
    except ValueError:
        raise RegistryError('invalid_retry_request') from None
    if request.version != 4 or str(request) != value.lower():
        raise RegistryError('invalid_retry_request')
    return value


def _recipient(store, scope, target):
    record = store.get_agent(scope, target)
    if record is None:
        resolution = store.resolve_alias(scope, target)
        if resolution.ambiguous:
            raise RegistryError('alias_ambiguous')
        if not resolution.candidates:
            raise RegistryError('agent_not_registered')
        record = store.get_agent(scope, resolution.candidates[0].agent_name)
        if record is None:
            raise RegistryError('agent_not_registered')
    if record.role == 'retired':
        raise RegistryError('target_agent_retired')
    if record.binding_diagnostics['bindingState'] != 'live':
        raise RegistryError('registry_binding_stale')
    return record


def _reader(environment, runtime_id=None):
    reader = RuntimeReader(RegistryConfig(None, environment, runtime_id, b''), run_command, b'', budget=120)
    reader.fence()
    return reader


def _paired_server(reader, runtime_id):
    # The environment inventory is local CLI configuration, with no daemon runtime envelope.
    output = reader.run([reader.executable, 'environment', 'list', '--json'])
    try:
        response = _object(json.loads(output))
    except (ValueError, RecursionError):
        raise CommandError('orca_schema') from None
    if response.get('ok') is not True:
        raise CommandError('orca_unavailable')
    environments = _rows(_object(response.get('result')).get('environments'))
    matches = [row['id'] for row in environments if row.get('runtimeId') == runtime_id
               and _identifier(row.get('id'))]
    if len(matches) != 1:
        raise RegistryError('paired_server_ambiguous' if matches else 'terminal_binding_drift')
    return matches[0]


def _terminal(reader, record):
    diagnostics = record.binding_diagnostics
    handle = diagnostics['terminalHandle']
    try:
        actual = _object(reader.query('terminal', 'show', '--terminal', handle).get('terminal'))
    except CommandError as error:
        if error.code in ORCA_MAIL_TARGET_REJECTIONS:
            raise RegistryError('terminal_binding_drift') from None
        raise
    expected = {key: diagnostics[key] for key in ('incarnationId', 'tabId', 'leafId')}
    expected.update(handle=handle, worktreeId=record.worktree_id)
    if (actual.get('connected') is not True or actual.get('writable') is not True
            or actual.get('orphaned') is not False
            or any(actual.get(key) != value for key, value in expected.items())):
        raise RegistryError('terminal_binding_drift')
    return actual


def _run(reader, handle):
    result = reader.query('orchestration', 'run-current', '--from', handle, '--full')
    if 'run' not in result:
        raise CommandError('orca_schema')
    if result['run'] is None:
        return None
    run = _object(result['run'])
    if run.get('coordinator_handle') == handle:
        if not _identifier(run.get('id')):
            raise CommandError('orca_schema')
        return run['id']
    return None


def resolve_current_terminal(terminal):
    terminal = terminal if terminal is not None else os.environ.get('ORCA_TERMINAL_HANDLE')
    if not terminal:
        raise RegistryError('current_terminal_missing')
    return required_text(terminal, 'current_terminal')


def _mail_runtime(terminal, run_id, environment, runtime_id):
    if run_id is not None:
        required_text(run_id, 'run_id')
    reader = _reader(environment, runtime_id)
    return reader, run_id if run_id is not None else _run(reader, terminal)


def check_agent(*, terminal, run_id=None, environment='local', runtime_id=None):
    reader, run_id = _mail_runtime(terminal, run_id, environment, runtime_id)
    args = ['--run', run_id] if run_id is not None else []
    result = reader.query('orchestration', 'check', *args, '--terminal', terminal, '--full')
    return dict(result='SUCCESS', terminal=terminal, run_id=run_id, messages=_rows(result.get('messages')))


def _check_body_length(body, allow_long):
    if not allow_long and (len(body) > 1200 or len(body.splitlines()) > 20):
        raise RegistryError('body_too_long_use_letter')


def reply_agent(*, terminal, msg_id, body, run_id=None, allow_long=False, environment='local', runtime_id=None):
    required_text(msg_id, 'msg_id')
    if '\0' in body:
        raise RegistryError('invalid_body')
    _check_body_length(body, allow_long)
    reader, run_id = _mail_runtime(terminal, run_id, environment, runtime_id)
    args = [f'--body={body}'] if body.startswith('--') else ['--body', body]
    if run_id is not None:
        args.extend(('--run', run_id))
    result = reader.query('orchestration', 'reply', '--from', terminal, '--id', msg_id, *args, '--full')
    message = _object(result.get('message') or {})
    message_id = message.get('id') or result.get('messageId')
    if not _identifier(message_id):
        raise CommandError('orca_schema')
    return dict(result='SUCCESS', message_id=message_id, in_reply_to=msg_id, terminal=terminal, run_id=run_id)


def _terminal_mailbox(reader, handle, sender, follow_up):
    run_id = _run(reader, handle)
    if run_id:
        return f'run:{run_id}', 'run', run_id

    codes = set()
    workers = _paged_workers(reader, None, codes)
    if 'orca_worker_incomplete' in codes:
        raise CommandError('orca_worker_incomplete')
    active, settled_rows = [], []
    for worker in workers:
        if worker.get('agentTerminalHandle') != handle:
            continue
        dispatch_id, run_id = worker.get('dispatchId'), worker.get('runId')
        if not _identifier(dispatch_id) or not _identifier(run_id):
            raise CommandError('orca_worker_incomplete')
        resource = worker.get('resource') or {}
        # The worker resource has a process incarnation, distinct from terminal.show's pane incarnation.
        if resource.get('ownerDispatchId', dispatch_id) != dispatch_id:
            continue
        settled = (worker.get('workerState') in _SETTLED
                   or worker.get('dispatchStatus') in ('completed', 'failed', 'stopped')
                   or (worker.get('projection') or {}).get('outcome') in _SETTLED)
        (settled_rows if settled else active).append((dispatch_id, run_id))

    candidates = active or settled_rows
    if not candidates:
        return handle, 'terminal', None
    if not active and not follow_up:
        raise RegistryError('target_worker_settled')
    sender_run = _run(reader, sender) if active or len(candidates) > 1 else None
    dispatch_id, run_id = next((row for row in candidates if row[1] == sender_run), candidates[0])
    if not active or sender_run == run_id:
        return f'dispatch:{dispatch_id}', 'dispatch', run_id
    return handle, 'terminal', run_id


def _mailbox(reader, record, sender, *, server, follow_up):
    if record.binding_diagnostics['surface'] == 'chat':
        session = record.orca_session_id.removeprefix('orca_session_id:')
        try:
            shown = reader.query('agent', 'show', session)
        except CommandError as error:
            if error.code == 'agent_unknown':
                raise RegistryError('chat_binding_drift') from None
            raise
        if (shown.get('orcaSessionId') != session or shown.get('kind') != 'chat'
                or not _rows(shown.get('places'))):
            raise RegistryError('chat_binding_drift')
        return f'orca_session_id:{session}', 'chat', None, True
    terminal = _terminal(reader, record)
    agents = _rows(reader.query('agent', 'list').get('agents'))
    projected = bool(terminal_projection(agents, terminal['worktreeId'], terminal['tabId'], terminal['leafId']))
    handle = terminal['handle']
    mailbox = (handle, 'terminal', None) if server else _terminal_mailbox(reader, handle, sender, follow_up)
    return (*mailbox, projected)


def _sender_name(store, scope, sender, runtime_id):
    names = [row.agent_name for row in store.find_by_terminal(scope, sender)
             if row.binding_diagnostics.get('bindingState') == 'live'
             and row.binding_diagnostics.get('runtimeId') == runtime_id]
    return names[0] if len(names) == 1 else None


def _send(reader, argv, retry_request, *, follow_up):
    try:
        result = reader.query('orchestration', 'send', *argv, '--retry-request', retry_request, '--full', timeout=60)
        message = _object(result.get('message') or {})
        relay = _object(result.get('relay') or {})
        message_id = message.get('id') or result.get('id') or relay.get('messageId')
        delivery = result.get('delivery')
        if not isinstance(message_id, str) or not message_id.startswith('msg_'):
            if (message_id is not None or not follow_up or result.get('state') != 'ready'
                    or delivery not in ('follow_up', 'reopened', 'started_fresh')):
                raise CommandError('orca_send_receipt_invalid')
        thread_id = result.get('threadId') or message.get('threadId') or message.get('thread_id')
        return dict(message_id=message_id, thread_id=thread_id, warnings=result.get('warnings', []),
                    delivery=delivery)
    except CommandError as error:
        code = error.code if error.code in ORCA_MAIL_REJECTIONS else 'send_outcome_unknown'
        raise SendError(code, retry_request, error.code) from None


def send_agent(database, scope, *, to, subject, body, message_type='status', priority=None, thread_id=None,
               retry_request=None, sender=None, from_agent=None, on=None, follow_up=False, allow_long=False,
               environment='local', runtime_id=None):
    _check_body_length(body, allow_long)
    required_text(subject, 'subject')
    if '\0' in body:
        raise RegistryError('invalid_body')
    if thread_id is not None:
        required_text(thread_id, 'thread_id')
    sender = sender if sender is not None else os.environ.get('ORCA_TERMINAL_HANDLE')
    if not sender:
        raise RegistryError('sender_terminal_missing')
    required_text(sender, 'sender_terminal')
    if from_agent is not None:
        agent_name(from_agent)
    request = _request_id(retry_request)

    store = AgentRegistry(database, read_only=True)
    record = _recipient(store, scope, to)
    diagnostics = record.binding_diagnostics
    target_handle = diagnostics.get('terminalHandle')
    if sender == target_handle:
        raise RegistryError('self_send_forbidden')

    server = on if on is not None else environment if environment != 'local' else None
    source = _reader('local', runtime_id if environment == 'local' else None)
    if server is None and diagnostics['runtimeId'] != source.runtime_id:
        server = _paired_server(source, diagnostics['runtimeId'])
    if server is not None:
        required_text(server, 'server')
        if message_type not in ('status', 'handoff'):
            raise RegistryError('remote_type_unsupported')
    target = _reader(server, diagnostics['runtimeId']) if server is not None else source
    mailbox, kind, target_run_id, projected = _mailbox(target, record, sender, server=server, follow_up=follow_up)

    args = ['--from', sender, '--to', mailbox, '--type', message_type]
    for flag, value in (('subject', subject), ('body', body), ('priority', priority), ('thread-id', thread_id)):
        if value is not None:
            if value.startswith('--'):
                args.append(f'--{flag}={value}')
            else:
                args.extend((f'--{flag}', value))
    if server:
        args.extend(('--on', server))
    else:
        sender_name = from_agent or _sender_name(store, scope, sender, source.runtime_id)
        payload = dict(to_agent=record.agent_name, scope='/'.join(scope.key()))
        if sender_name is not None:
            payload['from_agent'] = sender_name
        args.extend(('--payload', json.dumps(payload, ensure_ascii=False, separators=(',', ':'))))
    sent = _send(source, args, request, follow_up=follow_up and kind == 'dispatch')
    return dict(result='SUCCESS', **sent, retry_request=request, mailbox=mailbox, mailbox_kind=kind,
                target_run_id=target_run_id, wake_mode='orca_auto_wake' if projected else 'manual_check_required',
                check_command=None if projected else f'orca orchestration check --terminal {target_handle}')
