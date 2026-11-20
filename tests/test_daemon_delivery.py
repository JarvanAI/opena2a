from contextlib import closing
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from uuid import UUID
from unittest.mock import patch

from opena2a.daemon.events import DetectionRules, detect_events
from opena2a.daemon.orca import Recipient, RuntimeSnapshot, Session
from opena2a.store import open_db

START = '2031-05-01T12:00:00Z'
AT_15 = '2031-05-01T12:15:00Z'
AFTER_15 = '2031-05-01T12:15:01Z'
AFTER_30 = '2031-05-01T12:30:02Z'
KEY = '1' * 64
SCOPE = '2' * 64
RECIPIENT = Recipient('3' * 64, ('first-rootorc',), 'run:fixture-1')
SECOND = Recipient('4' * 64, ('second-rootorc',), 'run:fixture-2')


class Transport:
    targets_known = True

    def __init__(self):
        self.calls = []
        self.mail = 'accepted'
        self.nudge = 'accepted'
        self.human = 'recorded'

    def status(self, recipient, event, receipt):
        self.calls.append(('status', recipient.key, receipt))
        return 'unknown'

    def send_mail(self, recipient, event, receipt):
        self.calls.append(('mail', recipient.key, receipt))
        return self.mail

    def send_nudge(self, recipient, event, receipt):
        self.calls.append(('nudge', recipient.key, receipt))
        return self.nudge

    def notify_human(self, event, now, *, conn):
        self.calls.append(('human', event.id, now))
        return self.human


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / 'db.sqlite'
        self.conn = self.enterContext(closing(open_db(self.path)))
        snapshot = RuntimeSnapshot('active', True, SCOPE, (
            Session(KEY, 'codex', scope=SCOPE, waiting=True, owner=RECIPIENT.key),
        ))
        self.event = detect_events(self.conn, snapshot, (), now=START, rules=DetectionRules())[0]
        self.transport = Transport()

    def advance(self, at, recipients=(RECIPIENT,), *, dry_run=False, conn=None):
        from opena2a.daemon.delivery import advance_delivery
        return advance_delivery(conn or self.conn, self.event, recipients, now=at,
                                transport=self.transport, dry_run=dry_run)

    def row(self, recipient=RECIPIENT):
        return self.conn.execute('SELECT * FROM daemon_deliveries WHERE recipient_key = ?', (recipient.key,)).fetchone()

    def ack(self, receipt, at):
        from opena2a.daemon.delivery import ack_delivery
        return ack_delivery(self.conn, receipt, now=at)

    def test_mail_acceptance_is_not_delivery_and_nudge_waits_past_fifteen_minutes(self):
        self.advance(START)
        self.assertEqual(self.row()['mail_status'], 'accepted')
        self.advance(AT_15)
        self.assertFalse(any(call[0] == 'nudge' for call in self.transport.calls))
        self.advance(AFTER_15)
        self.assertEqual(self.row()['nudge_status'], 'accepted')
        self.assertEqual(len([call for call in self.transport.calls if call[0] == 'nudge']), 1)
        receipt = self.row()['receipt_id']
        self.assertEqual(self.ack(receipt, AFTER_15).status, 'acknowledged')
        self.advance(AFTER_30)
        self.assertFalse(any(call[0] == 'human' for call in self.transport.calls))

    def test_unacknowledged_or_unreachable_escalates_to_human(self):
        self.advance(START)
        self.advance(AFTER_15)
        self.advance(AFTER_30)
        self.assertEqual(self.row()['human_at'], AFTER_30)
        self.assertEqual(len([call for call in self.transport.calls if call[0] == 'human']), 1)

    def test_verified_unreachable_fast_tracks_human_but_unknown_does_not(self):
        self.transport.mail = 'unknown'
        self.advance(START)
        self.assertIsNone(self.row()['human_at'])
        self.transport.nudge = 'unsafe'
        self.advance(AFTER_15)
        self.assertEqual(self.row()['human_at'], AFTER_15)

    def test_human_channel_auto_writes_private_file_and_adds_graphical_notice(self):
        from opena2a.daemon.delivery import HumanChannel
        calls = []
        channel = HumanChannel(self.root / 'private', env={'DISPLAY': ':77'},
                               runner=lambda argv, **kwargs: calls.append(argv))
        self.assertEqual(channel.notify(self.event, START), 'recorded')
        self.assertEqual(calls, [['notify-send', 'OpenA2A runtime alert', self.event.id]])
        self.assertEqual(stat.S_IMODE(channel.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(channel.path.parent.stat().st_mode), 0o700)

    def test_feishu_channel_signs_and_never_logs_url(self):
        from opena2a.daemon.delivery import HumanChannel, OrcaTransport, advance_delivery
        from opena2a.daemon.service import load_daemon_config

        config = self.root / 'daemon.toml'
        config.write_text('human_channel = "feishu"\n')
        config.chmod(0o600)
        url = 'https://bot.invalid/fixture-webhook'
        secret = 'fixture-signing-value'
        (self.root / 'secrets.env').write_text(f'FEISHU_WEBHOOK_URL={url}\nFEISHU_SECRET={secret}\n')
        event = replace(self.event, severity='human', account='<fixture-codex>')
        snapshot = RuntimeSnapshot('active', True, SCOPE, ())
        with (patch.dict(os.environ, OPENA2A_CONFIG_DIR=str(self.root)),
              patch('http.client.HTTPSConnection') as https,
              patch('time.time', return_value=1935403200)):
            partner = https.return_value
            responses = [io.BytesIO(b'{"code":0}') for _ in range(2)]
            for response in responses:
                response.status = 200
            partner.getresponse.side_effect = responses
            channel = HumanChannel(self.root, mode=load_daemon_config(config).human_channel)
            transport = OrcaTransport(snapshot, channel)
            result = advance_delivery(self.conn, event, (), now=START, transport=transport, notify_only=True)
            self.assertEqual(result.codes, ('recorded',))
            method, path, body = partner.request.call_args.args
            payload = json.loads(body)
            text = payload['content']['text']
            receipt = text.splitlines()[1].rsplit(' ', 1)[1]
            self.assertTrue(https.call_args.args[0] == 'bot.invalid')
            self.assertTrue(method == 'POST' and path == '/fixture-webhook')
            self.assertEqual(payload['msg_type'], 'text')
            self.assertEqual(payload['timestamp'], '1935403200')
            self.assertTrue(payload['sign'] == 'yADAJuZzfceyLERGmTSzxSO2HNfd3DVnJiflctvbhTs=',
                            'unexpected webhook signature')
            self.assertTrue(text == f'<fixture-codex> confirmation_wait {receipt}\nopena2a daemon --ack {receipt}')
            self.assertEqual(self.ack(receipt, START).status, 'acknowledged')
            # Recover when the receipt was acknowledged before delivery state was committed.
            with self.conn:
                self.conn.execute('UPDATE daemon_events SET human_at = NULL WHERE id = ?', (event.id,))
                self.conn.execute('UPDATE daemon_deliveries SET human_at = NULL WHERE receipt_id = ?', (receipt,))
            advance_delivery(self.conn, event, (), now=AFTER_15, transport=transport, notify_only=True)
            self.assertEqual(partner.request.call_count, 1)
            self.assertFalse(channel.path.exists())

            summary = dict(type='daily_summary', day='2031-05-01', at=START, automatic_completed=1,
                           ongoing_failures=2, human_required=3)
            self.assertEqual(channel.summary(summary), 'recorded')
            self.assertEqual(channel.latest_summary(), summary)
            self.assertEqual(partner.request.call_count, 2)
            self.assertIn('daily_summary', json.loads(partner.request.call_args.args[2])['content']['text'])
        for private in (url, secret):
            self.assertTrue(private not in '\n'.join(self.conn.iterdump()))
            self.assertTrue(private not in channel.path.read_text())

    def test_feishu_failure_falls_back_to_file(self):
        from opena2a.daemon.delivery import HumanChannel, OrcaTransport, advance_delivery
        from opena2a.daemon.service import _daily_summary

        url = 'https://bot.invalid/fixture-fallback'
        secret = 'fixture-fallback-value'
        (self.root / 'secrets.env').write_text(f'FEISHU_WEBHOOK_URL={url}\nFEISHU_SECRET={secret}\n')
        event = replace(self.event, severity='human')
        snapshot = RuntimeSnapshot('active', True, SCOPE, ())
        with (patch.dict(os.environ, OPENA2A_CONFIG_DIR=str(self.root)),
              patch('http.client.HTTPSConnection', side_effect=OSError(f'{url} {secret}')) as https,
              self.assertLogs(level='WARNING') as captured):
            channel = HumanChannel(self.root, mode='feishu')
            transport = OrcaTransport(snapshot, channel)
            result = advance_delivery(self.conn, event, (), now=START, transport=transport, notify_only=True)
            self.assertEqual(result.codes, ('human_channel_feishu_failed',))
            advance_delivery(self.conn, event, (), now=AFTER_15, transport=transport, notify_only=True)
            self.assertEqual(https.call_count, 1)
        self.assertTrue(len(captured.records) == 1 and captured.records[0].getMessage() == 'human_channel_feishu_failed')
        record = json.loads(channel.path.read_text())
        self.assertEqual(record['event_id'], event.id)
        self.assertEqual(self.ack(record['receipt_id'], AFTER_15).status, 'acknowledged')
        self.assertEqual(stat.S_IMODE(channel.path.stat().st_mode), 0o600)
        for private in (url, secret):
            self.assertTrue(private not in '\n'.join((*captured.output, *self.conn.iterdump())))
            self.assertTrue(private not in channel.path.read_text())

        (self.root / 'secrets.env').write_text(f'FEISHU_WEBHOOK_URL={url}\n')
        with (patch.dict(os.environ, OPENA2A_CONFIG_DIR=str(self.root)),
              patch('http.client.HTTPSConnection') as https,
              self.assertLogs(level='WARNING')):
            partner = https.return_value
            response = io.BytesIO(b'{"code":19021,"msg":"rejected"}')
            response.status = 200
            partner.getresponse.return_value = response
            self.assertEqual(_daily_summary(self.conn, channel, START), 'human_channel_feishu_failed')
            self.assertEqual(_daily_summary(self.conn, channel, AFTER_15), 'recorded')
            self.assertEqual(partner.request.call_count, 1)
            self.assertEqual(set(json.loads(partner.request.call_args.args[2])), {'msg_type', 'content'})
        self.assertEqual(channel.latest_summary()['type'], 'daily_summary')

    def test_human_file_channel_is_configurable_private_and_idempotent(self):
        from opena2a.daemon.delivery import HumanChannel
        for now in (START, AFTER_15):
            channel = HumanChannel(self.root / 'private', mode='file', env={'WAYLAND_DISPLAY': 'fixture'},
                                   runner=lambda *args, **kwargs: self.fail('desktop call'))
            self.assertEqual(channel.notify(self.event, now), 'recorded')
        rows = channel.path.read_text().splitlines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]), {'event_id': self.event.id, 'code': 'confirmation_wait',
                                               'at': START, 'scope': 'session'})
        with patch('os.open', side_effect=OSError('invented private path')):
            self.assertEqual(channel.notify(replace(self.event, id='evt_' + 'b' * 32), AFTER_15), 'write_failed')

    def test_human_alert_file_appends_to_same_private_file(self):
        from opena2a.daemon.delivery import HumanChannel
        channel = HumanChannel(self.root, mode='file')
        self.assertEqual(channel.notify(self.event, START), 'recorded')
        combined = channel.path.read_text() + 'null\n{"partial"'
        channel.path.write_text(combined)
        next_event = replace(self.event, id='evt_' + 'b' * 32)
        original = channel.path.stat()
        self.assertEqual(stat.S_IMODE(original.st_mode), 0o600)
        self.assertEqual(channel.notify(next_event, AFTER_15), 'recorded')
        self.assertEqual(channel.notify(next_event, AFTER_30), 'recorded')
        updated = channel.path.stat()
        self.assertEqual(updated.st_ino, original.st_ino)
        self.assertEqual(stat.S_IMODE(updated.st_mode), 0o600)
        prefix = combined + '\n'
        content = channel.path.read_text()
        self.assertTrue(content.startswith(prefix))
        self.assertEqual(json.loads(content[len(prefix):]),
                         {'event_id': next_event.id, 'code': 'confirmation_wait',
                          'at': AFTER_15, 'scope': 'session'})

    def test_account_recipients_advance_independently_and_human_notice_is_coalesced(self):
        self.advance(START, (RECIPIENT, SECOND))
        self.ack(self.row()['receipt_id'], AT_15)
        self.advance(AFTER_15, (RECIPIENT, SECOND))
        self.assertIsNone(self.row()['nudge_at'])
        self.assertEqual(self.row(SECOND)['nudge_at'], AFTER_15)
        self.advance(AFTER_30, (RECIPIENT, SECOND))
        self.assertIsNone(self.row()['human_at'])
        self.assertEqual(self.row(SECOND)['human_at'], AFTER_30)
        self.assertEqual(len([call for call in self.transport.calls if call[0] == 'human']), 1)

    def test_restart_late_ack_and_ambiguous_send_prevent_duplicate_input(self):
        self.advance(START)
        self.transport.nudge = 'unknown'
        self.advance(AFTER_15)
        receipt = self.row()['receipt_id']
        with closing(open_db(self.path)) as new:
            self.advance(AFTER_30, conn=new)
        self.assertEqual(len([call for call in self.transport.calls if call[0] == 'nudge']), 1)
        self.assertEqual(self.ack(receipt, AFTER_30).status, 'acknowledged')
        self.assertEqual(self.ack(receipt, AFTER_30).status, 'acknowledged')
        self.assertEqual(self.ack('receipt_' + 'f' * 32, AFTER_30).status, 'unknown_receipt')

    def test_dry_run_publishes_no_messages_and_uncertain_target_gets_no_input(self):
        result = self.advance(START, dry_run=True)
        self.assertEqual(result.codes, ('simulated_mail',))
        self.assertIsNone(self.row())
        self.assertEqual(self.transport.calls, [])
        self.transport.targets_known = False
        result = self.advance(START, ())
        self.assertEqual(result.codes, ('target_unknown',))
        self.assertEqual(self.transport.calls, [])

    def test_protected_coordinator_uses_human_fallback_without_terminal_input(self):
        from opena2a.daemon.delivery import advance_delivery

        for at in (START, AFTER_15, AFTER_30):
            advance_delivery(self.conn, self.event, (RECIPIENT,), now=at, transport=self.transport,
                             notify_only=True)
        self.assertEqual([call[0] for call in self.transport.calls], ['mail', 'human'])

    def test_human_decision_is_not_delayed_by_rootorc_mail(self):
        from opena2a.daemon.delivery import advance_delivery

        event = replace(self.event, severity='human')
        result = advance_delivery(self.conn, event, (RECIPIENT,), now=START,
                                  transport=self.transport, notify_only=True)
        self.assertIn('recorded', result.codes)
        self.assertEqual(sum(call[0] == 'human' for call in self.transport.calls), 1)

    def test_401_continuation_sends_mail_only_to_exact_dispatch(self):
        from opena2a.daemon import orca
        from opena2a.daemon.delivery import OrcaTransport
        from test_daemon_orca import SyntheticRuntime, terminal

        runtime = SyntheticRuntime()
        sender = dict(terminal('daemon', None), title='opena2a-daemon')
        runtime.terminals.insert(-1, sender)
        worker = runtime.terminals[-1]
        endpoint = orca._endpoint(worker)
        calls = []
        coordinator = 'term_owner-1'

        def run(argv, *, timeout):
            args = argv[1:-3]
            if args[:2] == ['orchestration', 'run-show']:
                result = {'run': {'id': 'run-1', 'coordinator_handle': coordinator}}
            elif args[:2] == ['orchestration', 'send']:
                calls.append(args)
                result = {'message': {'id': 'message-test'}}
            elif args[:2] == ['terminal', 'read']:
                result = {'terminal': {'handle': args[3], 'source': 'screen', 'status': 'running',
                                       'truncated': False, 'tail': ['401 Unauthorized'], 'draft': ''}}
            elif args[:2] == ['orchestration', 'worker-show']:
                result = json.loads(runtime(argv, timeout=timeout))['result']
                result['worker'] = {'stage': 'idle'}
            else:
                return runtime(argv, timeout=timeout)
            return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': 'runtime-test'}})

        binding = orca.WorkerBinding('dispatch-test', 'task-test', 'run-1', 'process-worker', endpoint)
        session = Session(KEY, 'antigravity', owner=RECIPIENT.key, live=True, waiting=False, state='idle',
                          dispatched=True, binding=binding)
        cfg = orca.RegistryConfig(None, 'local', 'runtime-test', b'x' * 32)
        snapshot = RuntimeSnapshot('active', True, SCOPE, registry_config=cfg, runtime_id='runtime-test')
        event = replace(self.event, code='agy_unauthorized')
        with patch.object(orca, 'resolve_orca', return_value='/fixture/orca'):
            transport = OrcaTransport(snapshot, None, runner=run)
            status = transport.send_401_continue(session, event, '00000000-0000-4000-8000-000000000000')
            self.assertEqual(status, 'accepted')
            coordinator = worker['handle']
            self.assertEqual(transport.send_401_continue(session, event,
                                                        '00000000-0000-4000-8000-000000000000'), 'unsafe')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][calls[0].index('--to') + 1], 'dispatch:dispatch-test')
        self.assertEqual(calls[0][calls[0].index('--body') + 1], '继续')

    def test_unowned_session_event_is_recorded_not_escalated(self):
        unowned = RuntimeSnapshot('active', True, SCOPE, (
            Session('9' * 64, 'codex', scope=SCOPE, waiting=True),
        ))
        self.event = next(event for event in detect_events(self.conn, unowned, (), now=START,
                          rules=DetectionRules()) if event.scope_key == unowned.sessions[0].key)
        self.assertEqual(self.event.evidence, 'owner_unknown')
        self.assertEqual(self.advance(START, (), dry_run=True).codes, ('owner_unknown',))
        self.assertEqual(self.advance(START, ()).codes, ('owner_unknown',))
        self.assertEqual(self.transport.calls, [])
        row = self.conn.execute('SELECT evidence, human_at FROM daemon_events WHERE id = ?',
                                (self.event.id,)).fetchone()
        self.assertEqual(tuple(row), ('owner_unknown', None))

    def test_orca_adapter_checks_composer_and_binds_native_prompt_to_current_instance(self):
        from opena2a.daemon import orca
        from opena2a.daemon.delivery import OrcaTransport
        from test_daemon_orca import SyntheticRuntime

        receipt = 'receipt_' + 'b' * 32
        runtime = SyntheticRuntime()

        def command(argv, *, timeout):
            args = argv[1:-3]
            if args[:2] == ['terminal', 'read']:
                result = {'terminal': {'handle': args[3], 'source': 'screen', 'status': 'running',
                                       'truncated': False, 'draft': draft, 'tail': ['›']}}
            elif args[:2] == ['terminal', 'send']:
                sent.append(args)
                result = {'send': {'accepted': True, 'prompt': {
                    'provider': 'native', 'processIncarnation': 'process-owner-1',
                }}}
            elif args[:2] == ['orchestration', 'run-show']:
                result = {'run': {'id': 'run-1', 'coordinator_handle': 'term_owner-1'}}
            elif args == ['status']:
                result = {'runtime': {'runtimeId': 'runtime-test', 'state': 'ready', 'reachable': True,
                                      'capabilities': ['terminal.prompt-delivery.v1']}}
            else:
                return runtime(argv, timeout=timeout)
            return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': 'runtime-test'}})

        with (
            patch.object(orca, 'resolve_orca', return_value='/fixture/orca-ide'),
            patch.object(orca, 'read_directory', side_effect=lambda *args, **kwargs: runtime.directory()),
            patch('opena2a.daemon.delivery.read_directory', side_effect=lambda *args, **kwargs: runtime.directory()),
        ):
            snapshot = orca.observe_runtime(orca.RegistryConfig({}, 'local', 'runtime-test', b'x' * 32),
                                            runner=runtime, now=START)
            target = next(r for r in snapshot.recipients if r.mailbox == 'run:run-1')
            transport = OrcaTransport(snapshot, None, runner=command)
            draft, sent = 'invented live draft', []
            self.assertEqual(transport.send_nudge(target, self.event, receipt), 'unsafe')
            self.assertEqual(sent, [])
            draft = ''
            self.assertEqual(transport.send_nudge(target, self.event, receipt), 'accepted')
            self.assertIn('--wait-submit', sent[0])
            request = sent[0][sent[0].index('--retry-request') + 1]
            self.assertEqual(str(UUID(request)), request)
            self.assertNotIn('invented live draft', repr(sent))
            self.assertNotIn('opena2a daemon --ack', sent[0][sent[0].index('--text') + 1])
            runtime.changed_terminal = True
            self.assertEqual(transport.send_nudge(target, self.event, receipt), 'unsafe')
            self.assertEqual(len(sent), 1)

    def test_mail_requires_a_current_exact_dedicated_shell_sender(self):
        from opena2a.daemon import orca
        from opena2a.daemon.delivery import OrcaTransport
        from test_daemon_orca import SyntheticRuntime, terminal

        receipt = 'receipt_' + 'c' * 32
        runtime = SyntheticRuntime()
        sent = []
        sender = dict(terminal('sender', agent=None, home=None), title='opena2a-daemon')

        def command(argv, *, timeout):
            args = argv[1:-3]
            if args[:2] == ['orchestration', 'run-show']:
                result = {'run': {'id': 'run-1', 'coordinator_handle': 'term_owner-1'}}
            elif args[:2] == ['terminal', 'show'] and args[3] == sender['handle']:
                result = {'terminal': dict(sender)}
                if stale:
                    result['terminal']['incarnationId'] = 'replacement-process'
            elif args[:2] == ['orchestration', 'send']:
                sent.append(args)
                result = {'message': {'id': 'synthetic-mail'}}
            else:
                return runtime(argv, timeout=timeout)
            return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': 'runtime-test'}})

        with patch.object(orca, 'resolve_orca', return_value='/fixture/orca-ide'):
            config = orca.RegistryConfig(None, 'local', 'runtime-test', b'x' * 32, (('fixture-rootorc', 'run:run-1'),))
            snapshot = orca.observe_runtime(config, runner=runtime, now=START)
            target, = snapshot.recipients
            stale = False
            transport = OrcaTransport(snapshot, None, runner=command)
            self.assertEqual(transport.send_mail(target, self.event, receipt), 'orca_sender_missing')
            runtime.terminals.append(sender)
            stale = True
            self.assertEqual(transport.send_mail(target, self.event, receipt), 'orca_sender_stale')
            self.assertEqual(sent, [])
            stale = False
            self.assertEqual(transport.send_mail(target, self.event, receipt), 'accepted')
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][sent[0].index('--type') + 1], 'status')
        self.assertEqual(sent[0][sent[0].index('--from') + 1], sender['handle'])
        self.assertIn(f'opena2a daemon --ack {receipt}', sent[0][sent[0].index('--body') + 1])

    def test_explicit_sender_rejection_escalates_directly_to_human(self):
        self.transport.mail = 'orca_sender_rejected'
        result = self.advance(START)
        self.assertIn('orca_sender_rejected', result.codes)
        self.assertEqual(self.row()['human_at'], START)
        self.assertEqual([call[0] for call in self.transport.calls], ['mail', 'human'])

    def test_sender_missing_escalates_without_waiting(self):
        self.transport.mail = 'orca_sender_missing'
        self.assertEqual(self.advance(START).codes, ('orca_sender_missing', 'nudge_accepted'))
        self.assertEqual(self.row()['nudge_at'], START)
        self.advance(AT_15)
        self.assertEqual([call[0] for call in self.transport.calls], ['mail', 'nudge'])
        self.advance(AFTER_15)
        self.assertEqual(self.row()['human_at'], AFTER_15)
