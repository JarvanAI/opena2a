from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from uuid import UUID, uuid4
from unittest.mock import Mock, patch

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


class ReadyScreenTests(unittest.TestCase):
    def test_ready_screen_redacts_email_after_validating_the_composer(self):
        from opena2a.daemon.delivery import ready_screen
        from test_agy_switch import composer_screen

        endpoint = SimpleNamespace(handle='term_fixture', incarnation='fixture-inc', agent='antigravity')
        reader = Mock()
        email = 'synthetic.user+tag' + '@' + 'fixture.invalid'
        screen = composer_screen(endpoint, '>', prefix=(f'Welcome {email}',), truncated=False, limited=False)
        reader.query.return_value = {'terminal': screen}
        self.assertIn('Welcome <email>', ready_screen(reader, endpoint, require_empty=True))
        self.assertIn(f'Welcome {email}', screen['tail'])

    def test_agy_infers_empty_draft_from_the_current_composer(self):
        from opena2a.daemon.delivery import ready_screen
        from test_agy_switch import AGY_STATUS_FOOTER, composer_screen

        endpoint = SimpleNamespace(handle='term_fixture', incarnation='fixture-inc', agent='antigravity')
        reader = Mock()
        banner = ('│ Introducing the new model │', 'Press esc to dismiss')
        for body, updates, ready in (
            (('>',), {}, True),
            (('›',), {}, True),
            (('> fixture draft',), {}, False),
            (('>',), {'suffix': (AGY_STATUS_FOOTER,)}, True),
            (('> fixture draft',), {'suffix': (AGY_STATUS_FOOTER,)}, False),
            (('>', '  fixture draft'), {}, False),
            (('>',), {'tailRows': None}, False),
            (('>',), {'draft': None}, False),
        ):
            with self.subTest(body=body, updates=updates):
                # A historical bare prompt above the banner gives no evidence about the current draft.
                screen = composer_screen(endpoint, *body, prefix=('>', *banner),
                                         truncated=False, limited=False, **updates)
                reader.query.return_value = {'terminal': screen}
                for require_empty in (True, False):
                    self.assertEqual(ready_screen(reader, endpoint, require_empty=require_empty),
                                     tuple(screen['tail']) if ready else ())

    def test_agy_requires_a_complete_empty_composer_on_a_limited_screen(self):
        from opena2a.daemon.delivery import ready_screen
        from test_agy_switch import composer_screen

        endpoint = SimpleNamespace(handle='term_fixture', incarnation='fixture-inc', agent='antigravity')
        reader = Mock()
        for prompt, updates, clip_top, ready in (
            ('>', {}, False, True),
            ('>', {'truncated': False}, False, True),
            ('>', {'limited': False}, False, True),
            ('> fixture draft', {}, False, False),
            ('> fixture draft', {'draft': ''}, False, False),
            ('>', {'draft': ''}, True, False),
            ('>', {'incarnationId': 'other-inc'}, False, False),
        ):
            with self.subTest(prompt=prompt, updates=updates, clip_top=clip_top):
                prefix = () if clip_top else ('fixture output',) * 76
                screen = composer_screen(endpoint, prompt, prefix=prefix,
                                         **({'incarnationId': endpoint.incarnation} | updates))
                if clip_top:
                    screen['tail'].pop(0)
                    screen['tailRows'].pop(0)
                reader.query.return_value = {'terminal': screen}
                for require_empty in (True, False):
                    self.assertEqual(ready_screen(reader, endpoint, require_empty=require_empty),
                                     tuple(screen['tail']) if ready else ())

    def test_codex_and_claude_keep_their_draft_requirements(self):
        from opena2a.daemon.delivery import ready_screen

        reader = Mock()
        for agent, prompt in (('codex', '› Ask Codex'), ('claude', '❯')):
            endpoint = SimpleNamespace(handle='term_fixture', agent=agent)
            for draft, strict, relaxed in (({}, False, False), ({'draft': ''}, True, True),
                                          ({'draft': None}, False, True),
                                          ({'draft': 'fixture draft'}, False, False)):
                with self.subTest(agent=agent, draft=draft):
                    screen = dict(handle=endpoint.handle, source='screen', status='running',
                                  truncated=False, tail=[prompt], **draft)
                    reader.query.return_value = {'terminal': screen}
                    self.assertEqual(ready_screen(reader, endpoint, require_empty=True), (prompt,) if strict else ())
                    self.assertEqual(ready_screen(reader, endpoint), (prompt,) if relaxed else ())

    def test_codex_and_claude_reject_truncated_or_limited_screens(self):
        from opena2a.daemon.delivery import ready_screen

        reader = Mock()
        for agent, prompt in (('codex', '› Ask Codex'), ('claude', '❯')):
            endpoint = SimpleNamespace(handle='term_fixture', agent=agent)
            for truncated, limited in ((True, True), (True, False), (False, True)):
                with self.subTest(agent=agent, truncated=truncated, limited=limited):
                    reader.query.return_value = {'terminal': dict(
                        handle=endpoint.handle, source='screen', status='running',
                        truncated=truncated, limited=limited, tail=[prompt], draft='',
                    )}
                    self.assertEqual(ready_screen(reader, endpoint, require_empty=True), ())
                    self.assertEqual(ready_screen(reader, endpoint), ())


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
        with (patch('opena2a.daemon.delivery.is_macos', return_value=False),
              patch('opena2a.daemon.delivery.is_linux', return_value=True)):
            self.assertEqual(channel.notify(self.event, START), 'recorded')
        self.assertEqual(calls, [['notify-send', 'OpenA2A runtime alert', self.event.id]])
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(channel.path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(channel.path.parent.stat().st_mode), 0o700)

    def test_feishu_channel_signs_and_never_logs_url(self):
        from opena2a.daemon.delivery import HumanChannel, OrcaTransport, advance_delivery
        from opena2a.daemon.service import load_daemon_config

        config = self.root / 'daemon.toml'
        config.write_text('human_channel = "feishu"\ntransport = "webhook"\n', encoding='utf-8')
        config.chmod(0o600)
        url = 'https://bot.invalid/fixture-webhook'
        secret = 'fixture-signing-value'
        (self.root / 'secrets.env').write_text(f'FEISHU_WEBHOOK_URL={url}\nFEISHU_SECRET={secret}\n', encoding='utf-8')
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
            settings = load_daemon_config(config)
            channel = HumanChannel(self.root, mode=settings.human_channel, transport=settings.transport)
            transport = OrcaTransport(snapshot, channel)
            result = advance_delivery(self.conn, event, (), now=START, transport=transport, notify_only=True)
            self.assertEqual(result.codes, ('recorded',))
            method, path, body = partner.request.call_args.args
            payload = json.loads(body)
            text = payload['content']['text']
            receipt = text.splitlines()[-1].split('：', 1)[1]
            self.assertTrue(https.call_args.args[0] == 'bot.invalid')
            self.assertTrue(method == 'POST' and path == '/fixture-webhook')
            self.assertEqual(payload['msg_type'], 'text')
            self.assertEqual(payload['timestamp'], '1935403200')
            self.assertTrue(payload['sign'] == 'yADAJuZzfceyLERGmTSzxSO2HNfd3DVnJiflctvbhTs=',
                            'unexpected webhook signature')
            self.assertIn('【OpenA2A 提醒｜等待人工确认】', text)
            self.assertIn('账号 <fixture-codex>', text)
            self.assertIn(f'回执：{receipt}', text)
            self.assertNotIn('opena2a daemon --ack', text)
            self.assertEqual(self.ack(receipt, START).status, 'acknowledged')
            # Recover when the receipt was acknowledged before delivery state was committed.
            with self.conn:
                self.conn.execute('UPDATE daemon_events SET human_at = NULL WHERE id = ?', (event.id,))
                self.conn.execute('UPDATE daemon_deliveries SET human_at = NULL WHERE receipt_id = ?', (receipt,))
            advance_delivery(self.conn, event, (), now=AFTER_15, transport=transport, notify_only=True)
            self.assertEqual(partner.request.call_count, 1)
            self.assertFalse(channel.path.exists())

            summary = dict(type='daily_summary', day='2031-05-01', at=START, automatic_completed=1,
                           ongoing_failures=2, human_required=3, dispatch_compliance={'recorded': 3, 'total': 4})
            self.assertEqual(channel.summary(summary), 'recorded')
            self.assertEqual(channel.latest_summary(), summary)
            self.assertEqual(partner.request.call_count, 2)
            summary_text = json.loads(partner.request.call_args.args[2])['content']['text']
            self.assertIn('【OpenA2A 每日运行日报】2031-05-01', summary_text)
            self.assertIn('自动完成：1 项｜进行中异常：2 项｜待你决策：3 项', summary_text)
            self.assertIn('\n派活记录合规率：75.0% (3/4)', summary_text)
        for private in (url, secret):
            self.assertTrue(private not in '\n'.join(self.conn.iterdump()))
            self.assertTrue(private not in channel.path.read_text(encoding='utf-8'))

    def test_feishu_failure_falls_back_to_file(self):
        from opena2a.daemon.delivery import HumanChannel, OrcaTransport, advance_delivery
        from opena2a.daemon.service import _daily_summary

        url = 'https://bot.invalid/fixture-fallback'
        secret = 'fixture-fallback-value'
        (self.root / 'secrets.env').write_text(f'FEISHU_WEBHOOK_URL={url}\nFEISHU_SECRET={secret}\n', encoding='utf-8')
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
        record = json.loads(channel.path.read_text(encoding='utf-8'))
        self.assertEqual(record['event_id'], event.id)
        self.assertEqual(self.ack(record['receipt_id'], AFTER_15).status, 'acknowledged')
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(channel.path.stat().st_mode), 0o600)
        for private in (url, secret):
            self.assertTrue(private not in '\n'.join((*captured.output, *self.conn.iterdump())))
            self.assertTrue(private not in channel.path.read_text(encoding='utf-8'))

        (self.root / 'secrets.env').write_text(f'FEISHU_WEBHOOK_URL={url}\n', encoding='utf-8')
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

    def test_daily_summary_logs_and_records_dispatch_audit_failure(self):
        from opena2a.daemon.delivery import HumanChannel
        from opena2a.daemon.orca import RegistryConfig
        from opena2a.daemon.service import _daily_summary
        from opena2a.runner import CommandError

        channel = HumanChannel(self.root, mode='file')
        registry = RegistryConfig(None, 'local', 'runtime_fixture', b'secret')
        degraded = set()
        with (patch('opena2a.router.dispatch_audit.reconcile', side_effect=CommandError('orca_budget')),
              self.assertLogs('opena2a.daemon.service', level='WARNING') as captured):
            result = _daily_summary(self.conn, channel, START, registry=registry, degraded=degraded)
        self.assertEqual(result, 'recorded')
        self.assertIn('dispatch_audit_failed', degraded)
        self.assertTrue(any('dispatch_audit_failed: orca_budget' in line for line in captured.output))

    def test_lark_cli_uses_private_recipient_and_receipts(self):
        from opena2a.daemon.delivery import HumanChannel, OrcaTransport, advance_delivery
        from opena2a.daemon.service import _daily_summary

        recipient, message_id, token = (prefix + uuid4().hex for prefix in ('ou_', 'om_', 'fixture-token-'))
        secrets = self.root / 'secrets.env'
        secrets.write_text(f'FEISHU_USER_OPEN_ID={recipient}\n', encoding='utf-8')
        secrets.chmod(0o600)
        event = replace(self.event, severity='human')
        snapshot = RuntimeSnapshot('active', True, SCOPE, ())
        output, errors = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, OPENA2A_CONFIG_DIR=str(self.root), FEISHU_USER_OPEN_ID='ignored'),
              patch('opena2a.runner.subprocess.Popen') as popen,
              patch('http.client.HTTPSConnection', side_effect=AssertionError('unexpected webhook')),
              redirect_stdout(output), redirect_stderr(errors)):
            process = popen.return_value.__enter__.return_value
            process.returncode = 0
            process.communicate.return_value = (json.dumps(dict(
                ok=True, identity='bot', data={'message_id': message_id, 'sender': {'id': recipient}}, token=token,
            )), None)
            channel = HumanChannel(self.root, mode='feishu', transport='lark-cli')
            transport = OrcaTransport(snapshot, channel)
            self.assertEqual(advance_delivery(self.conn, event, (), now=START, transport=transport,
                                              notify_only=True).codes, ('recorded',))
            receipt = self.conn.execute('SELECT receipt_id FROM daemon_deliveries WHERE event_id = ?',
                                        (event.id,)).fetchone()[0]
            argv, options = popen.call_args.args[0], popen.call_args.kwargs
            expected_text = (
                '【OpenA2A 提醒｜等待人工确认】\n'
                '当前会话 正停留在交互确认提示，需要你确认后才能继续。\n'
                f'回执：{receipt}'
            )
            self.assertTrue(argv == [
                'lark-cli', 'im', '+messages-send', '--as', 'bot', '--user-id', recipient,
                '--text', expected_text,
                '--idempotency-key', receipt,
            ], 'unexpected direct-message invocation')
            self.assertEqual(options['stdin'], subprocess.DEVNULL)
            self.assertEqual(options['stderr'], subprocess.DEVNULL)
            self.assertEqual(options['stdout'], subprocess.PIPE)
            self.assertAlmostEqual(process.communicate.call_args.kwargs['timeout'], 60, delta=1)
            self.assertFalse(channel.path.exists())
            self.assertEqual(self.ack(receipt, START).status, 'acknowledged')

            self.assertEqual(_daily_summary(self.conn, channel, START), 'recorded')
            summary_argv = popen.call_args.args[0]
            expected_summary = (
                '【OpenA2A 每日运行日报】2031-05-01\n'
                '自动完成：0 项｜进行中异常：0 项｜待你决策：0 项\n'
                '派活记录合规率：暂不可用'
            )
            self.assertTrue(summary_argv[-4:-1] == [
                '--text', expected_summary,
                '--idempotency-key',
            ], 'unexpected summary invocation')
            self.assertRegex(summary_argv[-1], r'^receipt_[a-f0-9]{32}$')
            self.assertNotEqual(summary_argv[-1], receipt)
            self.assertEqual(_daily_summary(self.conn, channel, AFTER_15), 'recorded')
            self.assertEqual(popen.call_count, 2)
        self.assertEqual(channel.latest_summary()['type'], 'daily_summary')
        public = '\n'.join((output.getvalue(), errors.getvalue(), channel.path.read_text(encoding='utf-8'), *self.conn.iterdump()))
        for private in (recipient, token, message_id, ' '.join(argv), ' '.join(summary_argv)):
            self.assertTrue(private not in public, 'send details leaked')

    def test_feishu_mutes_low_value_codes_and_formats_reset_card_in_chinese(self):
        from opena2a.daemon.delivery import DEFAULT_FEISHU_MUTED_CODES, HumanChannel, OrcaTransport, advance_delivery
        from opena2a.daemon.service import DaemonError, load_daemon_config

        idle_event = replace(self.event, id='evt_' + '1' * 32, code='idle', severity='human')
        reset_event = replace(
            self.event, id='evt_' + '2' * 32, code='reset_card_available', severity='human',
            scope='account', account='<codex-prolite>',
        )
        with self.conn:
            for item in (idle_event, reset_event):
                self.conn.execute("""
                    INSERT INTO daemon_events(id, fingerprint, code, severity, scope, scope_key,
                        runtime_key, evidence, first_at, last_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'fresh_quota', ?, ?)
                """, (item.id, 'fp_' + item.id, item.code, item.severity, item.scope,
                      item.scope_key, SCOPE, START, START))
        snapshot = RuntimeSnapshot('active', True, SCOPE, ())
        sent = []
        channel = HumanChannel(self.root, mode='feishu')
        transport = OrcaTransport(snapshot, channel)
        with patch('opena2a.daemon.delivery._post_feishu', side_effect=lambda msg: sent.append(msg) or True):
            self.assertEqual(advance_delivery(self.conn, idle_event, (), now=START, transport=transport,
                                              notify_only=True).codes, ('recorded',))
            self.assertEqual(sent, [])
            # Muted event should be recorded locally and not re-sent on later cycles.
            self.assertEqual(advance_delivery(self.conn, idle_event, (), now=AFTER_15, transport=transport,
                                              notify_only=True).codes, ())
            self.assertEqual(sent, [])
            records = [json.loads(line) for line in channel.path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(len(records), 1)
            self.assertTrue(records[0]['suppressed_feishu'])
            self.assertEqual(records[0]['code'], 'idle')

            self.assertEqual(advance_delivery(self.conn, reset_event, (), now=START, transport=transport,
                                              notify_only=True).codes, ('recorded',))
            self.assertEqual(len(sent), 1)
            self.assertIn('【OpenA2A 提醒｜可用重置卡】', sent[0])
            self.assertIn('账号 <codex-prolite>', sent[0])
            self.assertIn('重置卡', sent[0])
            self.assertNotIn('opena2a daemon --ack', sent[0])

            # Explicit human_required escalation still breaks through muting in readable Chinese.
            escalated_idle = replace(
                idle_event, delivery_stage='escalation', disposition_code='human_required',
                session_ref={'task_title': 'Demo Task', 'dispatch_id': 'ctx_demo'},
            )
            self.assertEqual(channel.notify(escalated_idle, AFTER_15, receipt='receipt_' + '9' * 32), 'recorded')
            self.assertEqual(len(sent), 2)
            self.assertIn('升级原因：需要人工介入（human_required）', sent[1])
            self.assertIn('任务：Demo Task', sent[1])
            self.assertIn('派发：ctx_demo', sent[1])

            # Unmuting via muted_codes=() delivers idle normally in Chinese.
            unmuted = HumanChannel(self.root / 'unmuted', mode='feishu', muted_codes=())
            self.assertEqual(unmuted.notify(idle_event, START, receipt='receipt_' + '8' * 32), 'recorded')
            self.assertEqual(len(sent), 3)
            self.assertIn('【OpenA2A 提醒｜任务空闲超时】', sent[2])

        config = self.root / 'daemon-muted.toml'
        config.write_text('human_channel = "feishu"\nfeishu_muted_codes = []\n', encoding='utf-8')
        config.chmod(0o600)
        self.assertEqual(load_daemon_config(config).feishu_muted_codes, frozenset())
        config.write_text('human_channel = "feishu"\n', encoding='utf-8')
        self.assertEqual(load_daemon_config(config).feishu_muted_codes, DEFAULT_FEISHU_MUTED_CODES)
        config.write_text('human_channel = "feishu"\nfeishu_muted_codes = ["INVALID!"]\n', encoding='utf-8')
        with self.assertRaises(DaemonError):
            load_daemon_config(config)

    def test_lark_cli_failures_warn_and_fall_back_without_private_details(self):
        from opena2a.daemon.delivery import HumanChannel
        from opena2a.runner import CommandError

        recipient, message_id, token = (prefix + uuid4().hex for prefix in ('ou_', 'om_', 'fixture-token-'))
        secrets = self.root / 'secrets.env'
        secrets.write_text(f'FEISHU_USER_OPEN_ID={recipient}\n', encoding='utf-8')
        secrets.chmod(0o600)
        error_text = f'{recipient} {token} {message_id}'
        responses = (
            CommandError(f'timeout {error_text}'),
            f'malformed output {error_text}',
            json.dumps({'ok': False, 'data': {'message_id': message_id}, 'error': error_text}),
            json.dumps({'ok': 1, 'data': {'message_id': message_id}}),
            json.dumps({'ok': True, 'data': {'message_id': ''}, 'extra': error_text}),
            json.dumps({'ok': True, 'data': [], 'extra': error_text}),
            json.dumps({'ok': True, 'data': {}, 'extra': error_text}),
        )
        output, errors = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, OPENA2A_CONFIG_DIR=str(self.root), FEISHU_USER_OPEN_ID=recipient),
              patch('opena2a.runner.subprocess.Popen', side_effect=AssertionError('unexpected real subprocess')),
              patch('http.client.HTTPSConnection', side_effect=AssertionError('unexpected webhook')),
              redirect_stdout(output), redirect_stderr(errors),
              self.assertLogs('opena2a.daemon.delivery', level='WARNING') as captured):
            for index, response in enumerate(responses):
                with self.subTest(case=index):
                    event = replace(self.event, id=f'evt_{index:032x}')
                    receipt = f'receipt_{index:032x}'
                    runner = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
                    channel = HumanChannel(self.root, mode='feishu', transport='lark-cli', runner=runner)
                    try:
                        status = channel.notify(event, START, receipt=receipt)
                    except (CommandError, ValueError) as error:
                        raise self.failureException(f'unsanitized {type(error).__name__} escaped delivery') from None
                    self.assertEqual(status, 'human_channel_feishu_failed')
                    self.assertEqual(runner.call_count, 1)
            secrets.unlink()
            runner = Mock(side_effect=AssertionError('unexpected CLI'))
            channel = HumanChannel(self.root, mode='feishu', transport='lark-cli', runner=runner)
            self.assertEqual(channel.notify(self.event, START, receipt='receipt_' + 'f' * 32),
                             'human_channel_feishu_failed')
            self.assertEqual(runner.call_count, 0)
        warnings = [record.getMessage() for record in captured.records]
        self.assertTrue(warnings == ['human_channel_feishu_failed'] * (len(responses) + 1), 'unexpected warning')
        fallback = channel.path.read_text(encoding='utf-8')
        self.assertEqual(len(fallback.splitlines()), len(responses) + 1)
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(channel.path.stat().st_mode), 0o600)
        public = '\n'.join((output.getvalue(), errors.getvalue(), fallback, *captured.output))
        for private in (recipient, token, message_id, '--user-id'):
            self.assertTrue(private not in public, 'send details leaked')

    def test_human_file_channel_is_configurable_private_and_idempotent(self):
        from opena2a.daemon.delivery import HumanChannel
        for now in (START, AFTER_15):
            channel = HumanChannel(self.root / 'private', mode='file', env={'WAYLAND_DISPLAY': 'fixture'},
                                   runner=lambda *args, **kwargs: self.fail('desktop call'))
            self.assertEqual(channel.notify(self.event, now), 'recorded')
        rows = channel.path.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]), {'event_id': self.event.id, 'code': 'confirmation_wait',
                                               'at': START, 'scope': 'session'})
        with patch('os.open', side_effect=OSError('invented private path')):
            self.assertEqual(channel.notify(replace(self.event, id='evt_' + 'b' * 32), AFTER_15), 'write_failed')

    def test_human_alert_file_appends_to_same_private_file(self):
        from opena2a.daemon.delivery import HumanChannel
        channel = HumanChannel(self.root, mode='file')
        self.assertEqual(channel.notify(self.event, START), 'recorded')
        combined = channel.path.read_text(encoding='utf-8') + 'null\n{"partial"'
        channel.path.write_text(combined, encoding='utf-8')
        next_event = replace(self.event, id='evt_' + 'b' * 32)
        original = channel.path.stat()
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(original.st_mode), 0o600)
        self.assertEqual(channel.notify(next_event, AFTER_15), 'recorded')
        self.assertEqual(channel.notify(next_event, AFTER_30), 'recorded')
        updated = channel.path.stat()
        self.assertEqual(updated.st_ino, original.st_ino)
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(updated.st_mode), 0o600)
        prefix = combined + '\n'
        content = channel.path.read_text(encoding='utf-8')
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
        self.assertEqual(calls[0][calls[0].index('--from') + 1], 'opena2a-daemon')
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

    def test_mail_uses_logical_daemon_sender_without_dedicated_shell_tab(self):
        from opena2a.daemon import orca
        from opena2a.daemon.delivery import OrcaTransport
        from opena2a.runner import CommandError
        from test_daemon_orca import SyntheticRuntime

        receipt = 'receipt_' + 'c' * 32
        runtime = SyntheticRuntime()
        sent = []
        reject = False

        def command(argv, *, timeout):
            args = argv[1:-3]
            if args[:2] == ['orchestration', 'run-show']:
                result = {'run': {'id': 'run-1', 'coordinator_handle': 'term_owner-1'}}
            elif args[:2] == ['orchestration', 'send']:
                if reject:
                    raise CommandError('no_active_sender_terminal')
                sent.append(args)
                result = {'message': {'id': 'synthetic-mail'}}
            else:
                return runtime(argv, timeout=timeout)
            return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': 'runtime-test'}})

        with patch.object(orca, 'resolve_orca', return_value='/fixture/orca-ide'):
            config = orca.RegistryConfig(None, 'local', 'runtime-test', b'x' * 32, (('fixture-rootorc', 'run:run-1'),))
            snapshot = orca.observe_runtime(config, runner=runtime, now=START)
            target, = snapshot.recipients
            transport = OrcaTransport(snapshot, None, runner=command)
            self.assertEqual(transport.send_mail(target, self.event, receipt), 'accepted')
            reject = True
            self.assertEqual(transport.send_mail(target, self.event, receipt), 'orca_sender_rejected')
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][sent[0].index('--type') + 1], 'status')
        self.assertEqual(sent[0][sent[0].index('--from') + 1], 'opena2a-daemon')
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

    def test_strategy_review_notice_rejects_unrecognized_labels_and_retries_failed_delivery(self):
        from opena2a.daemon.delivery import FEISHU_FAILED, HumanChannel

        channel = HumanChannel(self.root)
        with patch.object(channel, '_send_feishu', side_effect=[False, True]) as sender:
            self.assertEqual(channel.strategy_notice({}, '核对策略', START, mode='feishu',
                                                     review=('needs_human', 3)), 'write_failed')
            self.assertEqual(channel.strategy_notice({'human_review': 2}, '核对策略', START, mode='feishu',
                                                     review=('fixture-text', 3)), 'write_failed')
            options = {'mode': 'feishu', 'review': ('suspect_regression', 2)}
            self.assertEqual(channel.strategy_notice({}, '核对策略', START, **options), FEISHU_FAILED)
            self.assertEqual(channel.strategy_notice({}, '核对策略', START, **options), 'recorded')
            self.assertEqual(channel.strategy_notice({}, '核对策略', START, **options), 'recorded')
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(sender.call_args_list[0], sender.call_args_list[1])
