from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout, redirect_stderr
from dataclasses import replace
from functools import partial
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.daemon.delivery import HumanChannel, OrcaTransport, _body, ack_delivery, advance_delivery
from opena2a.daemon.events import DetectionRules, detect_events, prune_closed_events
from opena2a.daemon.orca import Recipient, RuntimeSnapshot, Session, _key
from opena2a.store import MIGRATIONS, open_db
from test_daemon_delivery import RECIPIENT, SECOND, SCOPE, KEY, START, AFTER_15, AFTER_30, Transport
from test_daemon_orca import SyntheticRuntime


class ResolverRuntime(SyntheticRuntime):
    bound_run = {'id': 'run-1', 'coordinator_handle': 'term_owner-1'}

    def __call__(self, argv, *, timeout):
        args = argv[1:-3]
        if args[:2] != ['orchestration', 'run-current']:
            return super().__call__(argv, timeout=timeout)
        assert args[2:] in (['--from', 'term_owner-1', '--full'], ['--from', 'term_worker', '--full'])
        return json.dumps({'ok': True, '_meta': {'runtimeId': 'runtime-test'}, 'result': {
            'run': self.bound_run,
        }})


class EventsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / 'opena2a.sqlite'
        self.enterContext(patch.dict('os.environ', {'OPENA2A_DATA_DIR': str(self.root),
                                                    'OPENA2A_CONFIG_DIR': str(self.root)}))
        self.snapshot = RuntimeSnapshot('active', True, SCOPE, (
            Session(KEY, 'codex', scope=SCOPE, waiting=True, owner=RECIPIENT.key),
        ))

    def create_event(self, conn):
        return detect_events(conn, self.snapshot, (), now=START, rules=DetectionRules())[0]

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                status = main(['events', *args])
            except SystemExit as error:
                status = error.code
        return status, out.getvalue(), err.getvalue()

    def test_show_missing_database_does_not_create_it(self):
        self.assertEqual(self.cli('show', 'evt_' + 'a' * 32), (1, 'unknown_event\n', ''))
        self.assertFalse(self.path.exists())

    def test_session_alert_and_events_show_include_only_safe_orca_references(self):
        from opena2a.daemon import orca

        runtime = SyntheticRuntime()
        runtime.terminals[-1]['connected'] = False
        runtime.workers[0].update(terminalState='released', dispatchStatus='failed',
                                  projection={'liveness': {'verdict': 'exited'}})
        marker = 'fixture-private-profile'
        (self.root / 'private-markers.txt').write_text(marker + '\n', encoding='utf-8')
        config = orca.RegistryConfig(None, 'local', 'runtime-test', b'x' * 32, (('root', 'run:run-1'),))
        references = {'dispatch_id': 'dispatch-test', 'task_id': 'task-test',
                      'task_title': runtime.task_title, 'terminal_handle': 'term_worker'}
        with (patch.object(orca, 'resolve_orca', return_value='/test/orca-ide'), closing(open_db()) as conn):
            snapshot = orca.observe_runtime(config, runner=runtime, now=START)
            event, = detect_events(conn, snapshot, (), now=START, rules=DetectionRules())
            self.assertEqual(event.code, 'ended_without_report')
            code, output, errors = self.cli('show', event.id, '--json')
            text_code, display, text_errors = self.cli('show', event.id)
            self.assertEqual((code, errors, text_code, text_errors), (0, '', 0, ''))
            view = json.loads(output)
            self.assertEqual({key: view.get(key) for key in references}, references)

            calls = []
            receipt = 'receipt_' + 'c' * 32
            local = HumanChannel(self.root, mode='auto', env={'DISPLAY': ':77'},
                                 runner=lambda args, **kwargs: calls.append(args[-1]))
            self.assertEqual(local.notify(event, START), 'recorded')
            record = local.path.read_text(encoding='utf-8')
            feishu = HumanChannel(self.root, mode='feishu')
            with patch('opena2a.daemon.delivery._post_feishu', side_effect=lambda body: calls.append(body) or True):
                self.assertEqual(feishu.notify(event, START, receipt=receipt), 'recorded')
            mail = _body(event, receipt, detail=True)
            for body in (display, record, mail, *calls):
                self.assertTrue(all(value in body for value in references.values()))

            for private_title in (f'Review {marker.upper()}', 'Send report to fixture@example.com',
                                  'Inspect /fiction/private-directory', 'Rotate sk-' + 'x' * 24):
                runtime.task_title = private_title
                snapshot = orca.observe_runtime(config, runner=runtime, now=AFTER_15)
                updated, = detect_events(conn, snapshot, (), now=AFTER_15, rules=DetectionRules())
                view = json.loads(self.cli('show', updated.id, '--json')[1])
                self.assertNotIn('task_title', view)
                self.assertEqual(view.get('task_id'), 'task-test')
                self.assertTrue(private_title not in _body(updated, receipt, detail=True))
                self.assertTrue(private_title not in '\n'.join(conn.iterdump()))
            for private in ('ignore this', 'invented-account-value', '/fiction/', 'process-worker',
                            'account_id', 'scope_key', 'runtime_key'):
                self.assertTrue(all(private not in body for body in (output, display, record, mail, *calls)))

    def test_show_reads_p4_database_without_migrating_or_exposing_keys(self):
        # Use the P4 schema even when the current detection query has additional columns.
        with patch('opena2a.store.MIGRATIONS', MIGRATIONS[:6]):
            with closing(open_db()) as conn, conn:
                event_id = 'evt_' + 'd' * 32
                conn.execute("""
                    INSERT INTO daemon_events(id, fingerprint, code, severity, scope, scope_key,
                        runtime_key, evidence, first_at, last_at)
                    VALUES (?, ?, 'confirmation_wait', 'rootorc', 'session', ?, ?, 'agent_wait', ?, ?)
                """, (event_id, 'f' * 64, KEY, SCOPE, START, START))
                conn.commit()
                status, out, err = self.cli('show', event_id, '--json')
                self.assertEqual((status, err), (0, ''))
                self.assertNotIn(KEY, out)
                self.assertNotIn(SCOPE, out)
                self.assertEqual(json.loads(out)['scope'], 'session')
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 6)

    def test_resolve_and_escalate_are_idempotent_and_keep_results(self):
        with closing(open_db()) as conn:
            event = self.create_event(conn)
            self.assertEqual(self.cli('escalate', event.id, '--code', 'manual_review')[0], 0)
            self.assertEqual(self.cli('escalate', event.id, '--code', 'manual_review')[0], 0)
            self.assertEqual(self.cli('resolve', event.id, '--code', 'verified')[0], 0)
            self.assertEqual(self.cli('resolve', event.id, '--code', 'verified')[0], 0)
            self.assertEqual(self.cli('resolve', event.id, '--code', 'recovered')[0], 1)
            status, out, err = self.cli('show', event.id, '--json')
            self.assertEqual((status, err), (0, ''))
            view = json.loads(out)
            self.assertEqual(view['resolution']['code'], 'verified')
            self.assertEqual(view['escalation']['code'], 'manual_review')
            self.assertEqual(self.cli('resolve', event.id, '--code', 'fixture@example.com'),
                             (2, '', 'invalid_arguments\n'))

    def bind_resolver(self, runner):
        secret = b'x' * 32
        key_file = self.root / 'daemon-key'
        key_file.write_text(secret.hex(), encoding='utf-8')
        key_file.chmod(0o600)
        config = self.root / 'daemon.toml'
        config.write_text('''runtime_id = "runtime-test"
[[recipients]]
name = "fixture-root"
mailbox = "run:run-1"
''', encoding='utf-8')
        config.chmod(0o600)
        self.enterContext(patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'term_owner-1'}))
        self.enterContext(patch('opena2a.daemon.orca.resolve_orca', return_value='/fiction/orca-ide'))
        self.enterContext(patch('opena2a.daemon.orca.RuntimeReader.run', side_effect=runner))
        return Recipient(_key(secret, 'recipient', 'fixture-root'), ('fixture-root',), 'run:run-1')

    def resolve(self, conn, recipients, *, transport=None):
        event = self.create_event(conn)
        advance_delivery(conn, event, recipients, now=START, transport=transport or Transport(),
                         notify_only=True)
        self.assertEqual(self.cli('resolve', event.id, '--code', 'verified'), (0, 'resolved\n', ''))
        return event

    def resolution_keys(self, conn, event):
        return {row['recipient_key'] for row in conn.execute("""
            SELECT recipient_key FROM daemon_deliveries WHERE event_id = ? AND stage = 'resolution'
        """, (event.id,))}

    def test_single_rootorc_resolution_skips_self_across_restart(self):
        resolver = self.bind_resolver(ResolverRuntime())
        with closing(open_db()) as conn:
            event = self.resolve(conn, (resolver,))
            self.assertEqual(self.resolution_keys(conn, event), set())
        with closing(open_db()) as conn:
            transport = Transport()
            advance_delivery(conn, event, (resolver,), now=AFTER_15, transport=transport)
            self.assertEqual(transport.calls, [])
            self.assertEqual(self.resolution_keys(conn, event), set())
            view = json.loads(self.cli('show', event.id, '--json')[1])
            self.assertEqual(view['resolution']['delivery'], 'complete')

    def test_resolution_only_skips_matching_rootorc(self):
        resolver = self.bind_resolver(ResolverRuntime())
        recipients = (resolver, SECOND)
        with closing(open_db()) as conn:
            event = self.create_event(conn)
            transport = Transport()
            advance_delivery(conn, event, recipients, now=START, transport=transport)
            self.assertEqual(self.cli('escalate', event.id, '--code', 'manual_review')[0], 0)
            self.assertEqual(self.cli('resolve', event.id, '--code', 'verified')[0], 0)
            transport.calls.clear()
            advance_delivery(conn, event, recipients, now=AFTER_15, transport=transport)
            self.assertEqual(self.resolution_keys(conn, event), {SECOND.key})
            self.assertEqual([key for action, key, _ in transport.calls if action == 'mail'],
                             [resolver.key, SECOND.key, SECOND.key])

    def test_unknown_resolver_keeps_all_recipients(self):
        from opena2a.runner import CommandError

        def unavailable(*args, **kwargs):
            raise CommandError('timeout')

        resolver = self.bind_resolver(unavailable)
        recipients = (resolver, SECOND)
        with closing(open_db()) as conn:
            event = self.resolve(conn, recipients)
            self.assertEqual(self.resolution_keys(conn, event), {resolver.key, SECOND.key})

    def test_resolution_matches_registry_recipient_key(self):
        from opena2a.daemon.service import DaemonConfig

        runtime = ResolverRuntime()
        self.bind_resolver(runtime)
        canonical = ('authority', 'profile', 'project-1-rootorc')
        resolver = Recipient(_key(b'x' * 32, 'recipient', *canonical), canonical, 'run:run-1')
        with (patch('opena2a.cli_events.load_daemon_config', return_value=DaemonConfig(directory={'fixture': 1})),
              patch('opena2a.daemon.orca.read_directory', return_value=runtime.directory()),
              closing(open_db()) as conn):
            event = self.resolve(conn, (resolver, SECOND))
            self.assertEqual(self.resolution_keys(conn, event), {SECOND.key})

    def test_resolution_skips_only_the_exact_dispatch_mailbox(self):
        runtime = ResolverRuntime()
        runtime.bound_run = None
        self.bind_resolver(runtime)
        with patch.dict('os.environ', {'ORCA_TERMINAL_HANDLE': 'term_worker'}), closing(open_db()) as conn:
            event = self.create_event(conn)
            advance_delivery(conn, event, (SECOND,), now=START, transport=Transport())
            with conn:
                conn.execute("""
                    INSERT INTO daemon_deliveries(event_id, recipient_key, receipt_id)
                    VALUES (?, 'dispatch:dispatch-test', ?)
                """, (event.id, 'receipt_' + 'e' * 32))
            self.assertEqual(self.cli('resolve', event.id, '--code', 'verified'), (0, 'resolved\n', ''))
            self.assertEqual(self.resolution_keys(conn, event), {SECOND.key})

    def test_resolution_reaches_existing_human_channels(self):
        resolver = self.bind_resolver(ResolverRuntime())
        recipients = (resolver, SECOND)
        for mode in ('file', 'feishu'):
            with self.subTest(mode=mode):
                self.path.unlink(missing_ok=True)
                channel = HumanChannel(self.root / mode, mode=mode)
                human = OrcaTransport(self.snapshot, channel)
                messages = []
                with (closing(open_db()) as conn,
                      patch.object(human, 'send_mail', side_effect=['unreachable', 'accepted']) as mail,
                      patch('opena2a.daemon.delivery._post_feishu',
                            side_effect=lambda message: messages.append(message) or True)):
                    event = self.resolve(conn, recipients, transport=human)
                    mail.reset_mock(side_effect=True)
                    mail.return_value = 'accepted'
                    advance_delivery(conn, event, recipients, now=AFTER_15, transport=human,
                                     notify_only=True)
                    self.assertEqual([call.args[0] for call in mail.call_args_list], [SECOND])
                    if mode == 'file':
                        records = [json.loads(line) for line in channel.path.read_text(encoding='utf-8').splitlines()]
                        self.assertEqual([row.get('stage', 'alert') for row in records], ['alert', 'resolution'])
                    else:
                        self.assertEqual(len(messages), 2)
                        self.assertIn('verified', messages[-1])

    def test_concurrent_conflicting_resolutions_have_one_winner(self):
        from opena2a.daemon.events import write_disposition

        with closing(open_db()) as conn:
            event = self.create_event(conn)
        ready = Barrier(2)

        def write(code):
            with closing(open_db()) as conn:
                ready.wait(timeout=5)
                return write_disposition(conn, event.id, 'resolve', code, now=AFTER_15)

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(write, ('verified', 'recovered')), ('resolved', 'event_conflict'))

    def test_only_current_running_claim_can_write_a_disposition(self):
        from opena2a.daemon.events import write_disposition

        with closing(open_db()) as conn:
            event = self.create_event(conn)
            with conn:
                conn.execute("""
                    INSERT INTO a2aops_runs(request_id, event_id, state, claimed_at) VALUES (?, ?, 'running', ?)
                """, ('request_fixture_current', event.id, START))
            write = partial(write_disposition, conn, event.id, 'escalate', 'manual_review', now=AFTER_15)
            self.assertEqual(write(), 'event_claimed')
            self.assertEqual(write(claim=('a2aops_runs', 'request_fixture_old')), 'stale_claim')
            self.assertEqual(write(claim=('a2aops_runs', 'request_fixture_current')), 'escalated')

    def test_concurrent_resolve_and_escalate_follow_transaction_order(self):
        from opena2a.daemon.events import write_disposition

        with closing(open_db()) as conn:
            event = self.create_event(conn)
        ready = Barrier(2)

        def write(choice):
            with closing(open_db()) as conn:
                ready.wait(timeout=5)
                return write_disposition(conn, event.id, *choice, now=AFTER_15)

        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(write, (('resolve', 'verified'), ('escalate', 'manual_review'))))
        self.assertEqual(result[0], 'resolved')
        self.assertIn(result[1], ('event_conflict', 'escalated'))
        view = json.loads(self.cli('show', event.id, '--json')[1])
        self.assertEqual(view['escalation'] is not None, result[1] == 'escalated')

    def test_new_delivery_tracks_separate_receipt_and_survives_restart(self):
        from opena2a.daemon.events import write_disposition

        transport = Transport()
        send = partial(advance_delivery, recipients=(RECIPIENT,), transport=transport)
        with closing(open_db()) as conn:
            event = self.create_event(conn)
            send(conn, event, now=START)
            original = transport.calls[-1][-1]
            write_disposition(conn, event.id, 'resolve', 'verified', now=AFTER_15)
        with closing(open_db()) as conn:
            ended = replace(self.snapshot, sessions=(replace(self.snapshot.sessions[0], waiting=False),))
            pending = detect_events(conn, ended, (), now=AFTER_30, rules=DetectionRules())
            current, = pending
            self.assertEqual(current.id, event.id)
            self.assertEqual(ack_delivery(conn, original, now=AFTER_30).status, 'acknowledged')
            self.assertEqual(send(conn, current, now=AFTER_30).codes, ('mail_accepted',))
            new = transport.calls[-1][-1]
            self.assertNotEqual(original, new)
            self.assertEqual(prune_closed_events(conn, now='2032-05-01T00:00:00Z'), 0)
            self.assertEqual(ack_delivery(conn, new, now=AFTER_30).status, 'acknowledged')
            self.assertEqual(send(conn, current, now=AFTER_30).codes, ())
            self.assertEqual(detect_events(conn, ended, (), now=AFTER_30, rules=DetectionRules()), [])
