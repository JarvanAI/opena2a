from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from opena2a.__main__ import main
from opena2a.registry import AgentObservation, AgentRegistry, AliasObservation, AuthorityScope
from opena2a.runner import CommandError

from test_registry_collect import RUNTIME, live_terminal


TARGET = 'term_target'
SENDER = 'term_sender'


class MailTopology:
    def __init__(self):
        self.terminal = live_terminal(TARGET, 'inc-target')
        self.terminal_error = None
        self.chat_error = None
        self.agents = [dict(kind='terminal', worktreeId='tree-a', paneKey='tab-a:leaf-term_target')]
        self.runs = {}
        self.pages = [[]]
        self.bound_run = None
        self.environments = []
        self.calls = []
        self.send_error = None
        self.send_result = {'message': {'id': 'msg_test', 'threadId': 'thread_test'},
                            'warnings': ['fixture warning'], 'delivery': {'queued': True}}

    def __call__(self, argv, *, timeout=5):
        args = argv[1:]
        self.calls.append(args)
        op = tuple(args[:2])

        def flag(name):
            return args[args.index(name) + 1] if name in args else None

        environment = flag('--environment')
        runtime = RUNTIME if environment in (None, 'local') else 'runtime-remote'
        if args[0] == 'status':
            result = {'runtime': {'state': 'ready', 'reachable': True, 'runtimeId': runtime}}
        elif op == ('terminal', 'show'):
            assert flag('--terminal') == TARGET, argv
            if self.terminal_error:
                raise self.terminal_error
            result = {'terminal': self.terminal}
        elif op == ('environment', 'list'):
            return json.dumps({'ok': True, 'result': {'environments': self.environments}})
        elif op == ('agent', 'list'):
            result = {'agents': self.agents, 'truncated': False}
        elif op == ('agent', 'show'):
            if self.chat_error:
                raise self.chat_error
            result = {'orcaSessionId': args[2], 'kind': 'chat',
                      'places': [{'orcaSessionId': args[2], 'kind': 'chat'}]}
        elif op == ('orchestration', 'run-current'):
            result = {'run': self.runs.get(flag('--from'))}
        elif op == ('orchestration', 'run-list'):
            result = {'runs': list(self.runs.values()), 'nextCursor': None}
        elif op == ('orchestration', 'worker-list'):
            run = flag('--run')
            index = int(flag('--cursor') or '0')
            rows = self.pages[index]
            if run or self.bound_run:
                rows = [row for row in rows if row['runId'] == (run or self.bound_run)]
            cursor = str(index + 1) if index + 1 < len(self.pages) else None
            result = {'workers': rows, 'page': {'hasMore': cursor is not None, 'nextCursor': cursor},
                      'scope': {'source': 'flag' if run else 'bound' if self.bound_run else 'all',
                                'run': run or self.bound_run}}
        elif op == ('orchestration', 'send'):
            if self.send_error:
                raise self.send_error
            result = self.send_result
        else:
            raise AssertionError(argv)
        return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': runtime}})

    @property
    def sends(self):
        return [call for call in self.calls if call[:2] == ['orchestration', 'send']]


class AgentSendTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(folder) / 'registry.sqlite3'
        self.scope = AuthorityScope('test', 'development')
        self.registry = AgentRegistry(self.db)
        self.topology = MailTopology()
        self.enterContext(patch.dict('os.environ', ORCA_TERMINAL_HANDLE=SENDER,
                                     OPENA2A_CONFIG_DIR=folder))
        self.enterContext(patch('opena2a.daemon.orca.resolve_orca', return_value='fixture-orca'))
        self.enterContext(patch('opena2a.daemon.orca.RuntimeReader.run', side_effect=self.topology))

    def observe(self, name='target-agent', *, alias=None, state='live', role=None,
                handle=TARGET, runtime=RUNTIME, chat=None):
        row = live_terminal(handle, 'inc-target')
        diagnostics = dict(surface='chat' if chat else 'terminal', bindingState=state, runtimeId=runtime)
        if not chat:
            diagnostics.update({key: row[key] for key in ('incarnationId', 'tabId', 'leafId', 'worktreeId',
                                                           'worktreePath', 'executionHostId')},
                               terminalHandle=handle)
        return self.registry.observe(AgentObservation(
            *self.scope.key(), name, 'codex', datetime.now(timezone.utc),
            role=role, aliases=(AliasObservation(alias, 'manual'),) if alias else (),
            binding_diagnostics=diagnostics, orca_session_id=chat))

    def invoke(self, *args, target='target-agent', body='你好', code=None):
        out = StringIO()
        with redirect_stdout(out):
            status = main(['agent', 'send', '--to', target, '--subject', 'Topic', '--body', body,
                           '--authority', 'test', '--profile', 'development', '--db', str(self.db), '--json', *args])
        result = json.loads(out.getvalue())
        self.assertEqual(status, 2 if code else 0, result)
        self.assertEqual(result.get('code'), code)
        return result

    def worker(self, state='ready', *, status='dispatched', outcome=None, run='run_worker',
               dispatch='ctx_fixture'):
        return dict(dispatchId=dispatch, runId=run, workerState=state, dispatchStatus=status,
                    agentTerminalHandle=TARGET, terminalState='retained',
                    resource={'ownerDispatchId': dispatch,
                              'endpointIncarnation': 'tree-a@@pty-test:inc-target'},
                    projection={'outcome': outcome})

    def test_independent_agent_canonical_and_alias_native_receipt(self):
        self.observe(alias='short')
        self.observe('sender-agent', handle=SENDER, alias='target-agent')
        for target in ('target-agent', 'short'):
            receipt = self.invoke('--priority', 'urgent', '--thread-id', 'thread_test', target=target)
            self.assertEqual(receipt['result'], 'SUCCESS')
            self.assertEqual((receipt['message_id'], receipt['thread_id']), ('msg_test', 'thread_test'))
            self.assertEqual(receipt['mailbox_kind'], 'terminal')
            self.assertEqual(receipt['wake_mode'], 'orca_auto_wake')
            self.assertEqual(receipt['delivery'], {'queued': True})
            self.assertEqual(receipt['warnings'], ['fixture warning'])
            self.assertEqual(UUID(receipt['retry_request']).version, 4)
            send = self.topology.sends[-1]
            options = dict(zip(send[2::2], send[3::2]))
            self.assertEqual(options['--to'], TARGET)
            self.assertEqual(options['--from'], SENDER)
            self.assertEqual(options['--body'], '你好')
            self.assertEqual(options['--thread-id'], 'thread_test')
            self.assertEqual(options['--priority'], 'urgent')
            self.assertEqual(options['--retry-request'], receipt['retry_request'])
            self.assertEqual(json.loads(options['--payload']),
                             {'from_agent': 'sender-agent', 'to_agent': 'target-agent',
                              'scope': 'test/development'})
            for value in (options['--body'], options['--payload']):
                self.assertNotIn('[AO-A2A:v1]', value)
                self.assertNotIn('nonce', value)
            self.assertIn('--full', send)
            self.assertIn('--json', send)

    def test_missing_ambiguous_retired_and_stale_fail_closed(self):
        self.invoke(code='agent_not_registered')
        self.observe('first-agent', alias='duplicate', role='retired')
        self.observe('second-agent', alias='duplicate', state='stale', handle='term_other')
        for target, code in (('duplicate', 'alias_ambiguous'), ('first-agent', 'target_agent_retired'),
                             ('second-agent', 'registry_binding_stale')):
            self.invoke(target=target, code=code)
        self.assertFalse(self.topology.sends)

    def test_sender_lookup_ignores_stale_record_without_runtime_id(self):
        self.observe()
        stale = self.observe('stale-sender', handle=SENDER, state='stale')
        legacy_diagnostics = dict(stale.binding_diagnostics)
        del legacy_diagnostics['runtimeId']
        # Migrated stale records can retain a terminal handle without a runtime ID.
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute('UPDATE agent_registry_records SET binding_diagnostics_json = ? WHERE agent_name = ?',
                               (json.dumps(legacy_diagnostics), stale.agent_name))
        self.observe('current-sender', handle=SENDER)
        self.invoke()
        send = self.topology.sends[-1]
        self.assertEqual(json.loads(send[send.index('--payload') + 1])['from_agent'], 'current-sender')

    def test_missing_sender_self_send_and_terminal_drift_fail_closed(self):
        self.observe()
        with patch.dict('os.environ', ORCA_TERMINAL_HANDLE=''):
            self.invoke(code='sender_terminal_missing')
        self.invoke('--from', TARGET, code='self_send_forbidden')
        original = self.topology.terminal
        for key, value in (('incarnationId', 'new'), ('worktreeId', 'other'), ('tabId', 'other'),
                           ('leafId', 'other'), ('connected', False), ('writable', False),
                           ('orphaned', True)):
            with self.subTest(field=key):
                self.topology.terminal = dict(original, **{key: value})
                self.invoke(code='terminal_binding_drift')
        self.topology.terminal_error = CommandError('terminal_handle_stale')
        self.invoke(code='terminal_binding_drift')
        self.assertFalse(self.topology.sends)

    def test_cross_run_coordinator_has_priority_over_worker_custody(self):
        self.observe()
        self.topology.runs = {SENDER: {'id': 'run_sender', 'coordinator_handle': SENDER},
                              TARGET: {'id': 'run_other', 'coordinator_handle': TARGET}}
        self.topology.pages = [[self.worker('succeeded', status='completed')]]
        receipt = self.invoke()
        self.assertEqual(receipt['mailbox_kind'], 'run')
        self.assertEqual(receipt['target_run_id'], 'run_other')
        send = self.topology.sends[-1]
        self.assertEqual(send[send.index('--to') + 1], 'run:run_other')

    def test_active_cross_run_worker_is_routed_to_terminal_across_bound_worker_list(self):
        self.observe()
        self.topology.runs = {SENDER: {'id': 'run_sender', 'coordinator_handle': SENDER},
                              'term_other': {'id': 'run_worker', 'coordinator_handle': 'term_other'}}
        self.topology.bound_run = 'run_sender'
        self.topology.pages = [[], [self.worker()]]
        receipt = self.invoke()
        self.assertEqual((receipt['mailbox_kind'], receipt['target_run_id']), ('terminal', 'run_worker'))
        send = self.topology.sends[-1]
        self.assertEqual(send[send.index('--to') + 1], TARGET)

    def test_owning_coordinator_routes_to_active_dispatch(self):
        self.observe()
        self.topology.runs[SENDER] = {'id': 'run_worker', 'coordinator_handle': SENDER}
        self.topology.pages = [[self.worker()]]
        receipt = self.invoke()
        self.assertEqual(receipt['mailbox_kind'], 'dispatch')
        send = self.topology.sends[-1]
        self.assertEqual(send[send.index('--to') + 1], 'dispatch:ctx_fixture')

    def test_reused_terminal_prefers_active_custody_over_earlier_settled_row(self):
        self.observe()
        self.topology.runs[SENDER] = {'id': 'run_a', 'coordinator_handle': SENDER}
        self.topology.pages = [[self.worker('succeeded', status='completed', run='run_a', dispatch='ctx_a')],
                               [self.worker(run='run_b', dispatch='ctx_b')]]
        for flags in ((), ('--follow-up',)):
            with self.subTest(flags=flags):
                receipt = self.invoke(*flags)
                self.assertEqual((receipt['mailbox'], receipt['target_run_id']), (TARGET, 'run_b'))

    def test_multiple_dispatches_prefer_callers_run_within_the_selected_state(self):
        self.observe()
        self.topology.runs[SENDER] = {'id': 'run_b', 'coordinator_handle': SENDER}
        for state, flags in (('ready', ()), ('succeeded', ('--follow-up',))):
            with self.subTest(state=state):
                self.topology.pages = [[self.worker(state, run='run_a', dispatch='ctx_a'),
                                        self.worker(state, run='run_b', dispatch='ctx_b')]]
                receipt = self.invoke(*flags)
                self.assertEqual((receipt['mailbox'], receipt['target_run_id']), ('dispatch:ctx_b', 'run_b'))

    def test_settled_worker_requires_explicit_follow_up(self):
        self.observe()
        for state, status, outcome in (('succeeded', 'completed', None), ('failed', 'failed', None),
                                        ('stopped', 'failed', None), ('abandoned', 'dispatched', None),
                                        ('ready', 'dispatched', 'succeeded'),
                                        ('ready', 'dispatched', 'failed')):
            with self.subTest(state=state, outcome=outcome):
                self.topology.pages = [[self.worker(state, status=status, outcome=outcome)]]
                self.invoke(code='target_worker_settled')
        self.assertFalse(self.topology.sends)
        self.topology.send_result = {'delivery': 'reopened', 'state': 'ready', 'followUpOf': 'ctx_fixture'}
        receipt = self.invoke('--follow-up')
        self.assertEqual(receipt['mailbox_kind'], 'dispatch')
        self.assertEqual(receipt['delivery'], 'reopened')
        self.assertIsNone(receipt['message_id'])
        send = self.topology.sends[-1]
        self.assertEqual(send[send.index('--to') + 1], 'dispatch:ctx_fixture')

    def test_unprojected_terminal_still_receives_native_mail(self):
        self.observe()
        self.topology.agents = []
        receipt = self.invoke()
        self.assertEqual(receipt['wake_mode'], 'manual_check_required')
        self.assertEqual(receipt['check_command'], f'orca orchestration check --terminal {TARGET}')
        self.assertEqual(len(self.topology.sends), 1)
        self.assertFalse(any(call[:2] == ['terminal', 'send'] for call in self.topology.calls))

    def test_chat_verification_and_mailbox(self):
        self.observe(chat='chat_fixture')
        receipt = self.invoke('--from-agent', 'explicit-sender')
        send = self.topology.sends[-1]
        self.assertIn('orca_session_id:chat_fixture', send)
        self.assertIn(['agent', 'show', 'chat_fixture', '--environment', 'local', '--json'], self.topology.calls)
        self.assertEqual(receipt['mailbox_kind'], 'chat')
        self.assertEqual(receipt['wake_mode'], 'orca_auto_wake')

    def test_missing_chat_is_binding_drift(self):
        self.observe(chat='chat_fixture')
        self.topology.chat_error = CommandError('agent_unknown')
        self.invoke(code='chat_binding_drift')
        self.assertFalse(self.topology.sends)

    def test_paired_mail_uses_on_and_omits_payload(self):
        self.observe(runtime='runtime-remote')
        self.invoke('--on', 'fixture-peer', '--type', 'question', code='remote_type_unsupported')
        self.assertFalse(self.topology.sends)
        self.invoke('--on', 'fixture-peer', '--type', 'handoff')
        self.topology.environments = [{'id': 'fixture-peer', 'runtimeId': 'runtime-remote'}]
        self.invoke()
        for send in self.topology.sends:
            self.assertEqual(send[send.index('--on') + 1], 'fixture-peer')
            self.assertNotIn('--payload', send)
            self.assertNotIn('fixture-peer', [send[send.index('--environment') + 1]]
                             if '--environment' in send else [])

    def test_retry_passthrough_and_timeout_recovery(self):
        self.observe()
        request = str(uuid4())
        receipt = self.invoke('--retry-request', request)
        self.assertEqual(receipt['retry_request'], request)
        self.invoke('--retry-request', 'bogus', code='invalid_retry_request')
        self.invoke('--retry-request', '12345678-1234-1234-9234-123456789abc', code='invalid_retry_request')
        self.topology.send_error = CommandError('timeout')
        receipt = self.invoke('--retry-request', request, code='send_outcome_unknown')
        self.assertEqual(receipt['retry_request'], request)

    def test_message_length_guard_and_override(self):
        self.observe()
        for body in ('长' * 1201, '\n'.join(['line'] * 21)):
            self.invoke(body=body, code='body_too_long_use_letter')
        self.assertFalse(self.topology.sends)
        self.invoke(body='长' * 1200)
        self.invoke('--allow-long', body='长' * 1201)
        self.assertEqual(len(self.topology.sends), 2)
