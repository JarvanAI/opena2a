from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main


TERMINAL = 'term_fixture'
RUNTIME = 'runtime_fixture'
MESSAGE = {'id': 'msg_question', 'from_handle': 'term_other', 'type': 'question',
           'body': '问题\n下一行', 'payload': {'fixture': True}, 'read': 1}


class AgentMailTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.folder / 'ao-directory.json').write_text(json.dumps({
            'schema_version': 2,
            'sources': [{'authority_id': 'fixture', 'profile_id': 'mail'}],
        }), encoding='utf-8')
        self.enterContext(patch.dict(os.environ, ORCA_TERMINAL_HANDLE=TERMINAL,
                                     OPENA2A_CONFIG_DIR=str(self.folder)))
        self.enterContext(patch('opena2a.daemon.orca.resolve_orca', return_value='fixture-orca'))
        self.enterContext(patch('opena2a.daemon.orca.RuntimeReader.run', side_effect=self.orca))
        self.calls = []
        self.current_run = None

    def orca(self, argv, *, timeout):
        self.calls.append(argv[1:])
        if argv[1] == 'status':
            result = {'runtime': {'state': 'ready', 'reachable': True, 'runtimeId': RUNTIME}}
        elif argv[1:3] == ['orchestration', 'run-current']:
            result = {'run': self.current_run}
        elif argv[1:3] == ['orchestration', 'check']:
            result = {'messages': [MESSAGE], 'deliveryId': 'delivery_fixture'}
        elif argv[1:3] == ['orchestration', 'reply']:
            if '--full' not in argv:
                return json.dumps({'ok': True, 'result': {'messageId': 'msg_answer'}})
            result = {'message': {'id': 'msg_answer'}}
        else:
            raise AssertionError(argv)
        return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': RUNTIME}})

    def invoke(self, command, *args, code=None):
        out = StringIO()
        with redirect_stdout(out):
            status = main(['agent', command, '--json', *args])
        result = json.loads(out.getvalue())
        self.assertEqual(status, 2 if code else 0, result)
        self.assertEqual(result.get('code'), code)
        return result

    def test_check_standalone_and_worker_use_terminal_mailbox(self):
        for run in (None, {'id': 'run_shared', 'coordinator_handle': 'term_other'}):
            with self.subTest(run=run):
                self.current_run = run
                self.assertEqual(self.invoke('check'), {'result': 'SUCCESS', 'terminal': TERMINAL,
                                                         'run_id': None, 'messages': [MESSAGE]})
                self.assertEqual(self.calls[-2], ['orchestration', 'run-current', '--from', TERMINAL,
                                                 '--full', '--environment', 'local', '--json'])
                self.assertEqual(self.calls[-1], ['orchestration', 'check', '--terminal', TERMINAL,
                                                 '--full', '--environment', 'local', '--json'])

    def test_check_detects_coordinator_run_and_explicit_run_bypasses_lookup(self):
        self.current_run = {'id': 'run_fixture', 'coordinator_handle': TERMINAL}
        self.assertEqual(self.invoke('check')['run_id'], 'run_fixture')
        self.assertEqual(self.calls[-1][:6], ['orchestration', 'check', '--run', 'run_fixture',
                                             '--terminal', TERMINAL])
        self.calls.clear()
        result = self.invoke('check', '--terminal', 'term_override', '--run', 'run_override',
                             '--environment', 'fixture-peer', '--authority', 'fixture', '--profile', 'mail',
                             '--db', str(self.folder / 'unused.sqlite3'))
        self.assertEqual((result['terminal'], result['run_id']), ('term_override', 'run_override'))
        self.assertEqual(self.calls, [['status', '--environment', 'fixture-peer', '--json'],
                                      ['orchestration', 'check', '--run', 'run_override', '--terminal',
                                       'term_override', '--full', '--environment', 'fixture-peer', '--json']])

    def test_reply_standalone_and_coordinator_with_literal_body(self):
        self.assertEqual(self.invoke('reply', '--id', 'msg_question', '--body', '收到'),
                         {'result': 'SUCCESS', 'message_id': 'msg_answer', 'in_reply_to': 'msg_question',
                          'terminal': TERMINAL, 'run_id': None})
        self.assertEqual(self.calls[-1], ['orchestration', 'reply', '--from', TERMINAL, '--id', 'msg_question',
                                         '--body', '收到', '--full', '--environment', 'local', '--json'])
        self.current_run = {'id': 'run_fixture', 'coordinator_handle': TERMINAL}
        self.assertEqual(self.invoke('reply', '--id', 'msg_question', '--body=--quoted')['run_id'], 'run_fixture')
        self.assertEqual(self.calls[-1][6:9], ['--body=--quoted', '--run', 'run_fixture'])
        self.calls.clear()
        self.assertEqual(self.invoke('reply', '--id', 'msg_question', '--body', '收到', '--run', 'run_override',
                                     '--terminal', 'term_override')['run_id'], 'run_override')
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1][2:10], ['--from', 'term_override', '--id', 'msg_question', '--body',
                                               '收到', '--run', 'run_override'])

    def test_validation_precedes_orca_and_allow_long_keeps_nul_guard(self):
        for msg_id, body, options, code in (
            (' ', 'OK', (), 'invalid_msg_id'),
            ('msg_question', 'a\0b', ('--allow-long',), 'invalid_body'),
            ('msg_question', '字' * 1201, (), 'body_too_long_use_letter'),
            ('msg_question', '\n'.join(['line'] * 21), (), 'body_too_long_use_letter'),
        ):
            self.invoke('reply', '--id', msg_id, '--body', body, *options, code=code)
        with patch.dict(os.environ, ORCA_TERMINAL_HANDLE=''):
            self.invoke('check', code='current_terminal_missing')
            self.invoke('reply', '--id', 'msg_question', '--body', 'OK', code='current_terminal_missing')
        self.assertEqual(self.calls, [])
        self.invoke('reply', '--id', 'msg_question', '--body', '字' * 1201, '--allow-long')

    def test_configured_runtime_fence_precedes_check(self):
        (self.folder / 'daemon.toml').write_text('runtime_id = "runtime_expected"\n', encoding='utf-8')
        self.invoke('check', code='orca_runtime_changed')
        self.assertEqual(self.calls, [['status', '--environment', 'local', '--json']])
