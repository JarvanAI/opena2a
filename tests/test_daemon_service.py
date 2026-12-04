from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from opena2a.daemon.orca import Recipient, RegistryConfig, RuntimeSnapshot, Session
from opena2a.quota.accounts import Account
from opena2a.quota.collect import SOURCES, latest_quota
from opena2a.quota.forecast import load_quota_rules
from opena2a.runner import CommandError
from opena2a.store import open_db
from opena2a.timeutil import format_utc, utc_now

NOW = '2031-06-01T12:00:00Z'
SCOPE = '1' * 64
KEY = '2' * 64


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / 'db.sqlite'
        self.conn = self.enterContext(closing(open_db(self.path)))
        self.quota = load_quota_rules()
        self.registry = RegistryConfig(None, 'local', None, b'f' * 32)
        self.snapshot = RuntimeSnapshot('active', True, SCOPE)
        self.seen = []

    def seed(self, before):
        at = format_utc(utc_now(NOW) - timedelta(minutes=before))
        with self.conn:
            self.conn.executemany('INSERT INTO quota_runs(source, started_at, ok, error) VALUES (?, ?, 0, ?)',
                                  ((source, at, 'timeout') for source in SOURCES))

    def cycle(self, snapshot=None, *, at=NOW):
        from opena2a.daemon.service import DaemonRules, run_cycle
        self.seen.clear()

        def collect(conn, **kwargs):
            self.seen.append(kwargs)
            return SimpleNamespace(costs={})

        with (
            patch('opena2a.daemon.service.observe_runtime', return_value=snapshot or self.snapshot),
            patch('opena2a.daemon.service.collect_quota', side_effect=collect),
        ):
            return run_cycle(self.conn, root=self.root, registry=self.registry,
                             accounts=[Account('<test>', 'codex', None, None, None, True)],
                             rules=DaemonRules(), quota_rules=self.quota, now=at,
                             dry_run=True)

    def test_cycle_schedules_only_the_sources_due_in_each_tier(self):
        self.assertTrue(self.cycle().collection_due)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(set(self.seen[0]['sources']), set(SOURCES))
        self.seed(29)
        self.assertFalse(self.cycle().collection_due)
        self.assertEqual(self.seen, [])
        self.assertTrue(self.cycle(at='2031-06-01T12:01:00Z').collection_due)
        self.assertEqual(set(self.seen[0]['sources']), {'orca', 'codex-log', 'grok-switch'})

    def test_inactivity_slows_network_collection_only(self):
        self.seed(181)
        inactive = RuntimeSnapshot('inactive', True, SCOPE)
        self.assertTrue(self.cycle(inactive).collection_due)
        self.assertEqual(set(self.seen[0]['sources']), {'orca', 'codex-log', 'grok-switch'})
        self.assertTrue(self.cycle(RuntimeSnapshot()).collection_due)
        self.assertEqual(set(self.seen[0]['sources']), set(SOURCES))

    def test_balance_polling_uses_network_cadence_only_when_dsh_is_configured(self):
        from opena2a.quota.collect import due_sources

        self.seed(0)
        dsh = Account('<dsh>', 'dsh', None, None, None, True)
        at = format_utc(utc_now(NOW) - timedelta(minutes=180))
        with self.conn:
            self.conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, ?)', ('deepseek', at, 1))
        self.assertEqual(due_sources(self.conn, [dsh], NOW, self.quota), {'deepseek'})
        self.assertEqual(due_sources(self.conn, [dsh], NOW, self.quota, inactive=True), set())
        self.assertEqual(due_sources(self.conn, [], NOW, self.quota), set())

    def test_on_demand_refresh_is_throttled_per_kind_and_account(self):
        from opena2a.quota.refresh import pending_sources, request_refresh
        from opena2a.daemon.service import collect_scheduled

        self.seed(0)
        self.assertTrue(request_refresh(self.conn, 'auth', '<test>', 'codex', NOW))
        self.assertEqual(pending_sources(self.conn, NOW), {'codex-auth', 'codex-log', 'orca'})
        self.assertFalse(request_refresh(self.conn, 'auth', '<test>', 'codex', NOW))
        seen = []
        collect_scheduled(self.conn, root=self.root, now=NOW, quota_rules=self.quota,
                          collector=lambda _, **kwargs: seen.append(kwargs), accounts=[])
        self.assertEqual(set(seen[0]['sources']), {'codex-auth', 'codex-log', 'orca'})
        self.assertEqual(pending_sources(self.conn, NOW), set())
        self.assertFalse(request_refresh(self.conn, 'auth', '<test>', 'codex', '2031-06-01T12:14:59Z'))
        self.assertTrue(request_refresh(self.conn, 'limit', '<test>', 'codex', '2031-06-01T12:14:59Z'))
        self.assertTrue(request_refresh(self.conn, 'auth', '<other>', 'codex', '2031-06-01T12:14:59Z'))
        self.assertTrue(request_refresh(self.conn, 'auth', '<test>', 'codex', '2031-06-01T12:15:00Z'))

    def test_new_quota_limit_401_and_near_backup_threshold_queue_related_sources(self):
        from opena2a.daemon.events import Event as DaemonEvent
        from opena2a.daemon.service import DaemonRules, run_cycle
        from opena2a.quota.collect import _save_run
        from opena2a.quota.model import Observation, ParseResult

        agy = Account('<agy>', 'antigravity', None, None, None, True)
        claude = Account('<claude>', 'claude', None, None, None, True)
        self.seed(0)
        _save_run(self.conn, 'agy-auth', NOW, ParseResult(active={'antigravity': agy.id}), None)
        _save_run(self.conn, 'orca', NOW, ParseResult([
            Observation(claude.id, 'claude', 'default', '5h', 88, '2031-06-01T16:00:00Z', NOW),
        ]), None)
        snapshot = replace(self.snapshot, sessions=(Session(KEY, 'antigravity', home='default'),))
        events = [
            DaemonEvent('limit', 'quota_limit', 'rootorc', 'account', SCOPE, 'fresh_quota', NOW, NOW,
                        account=agy.id, agent='antigravity'),
            DaemonEvent('auth', 'agy_unauthorized', 'rootorc', 'session', KEY, 'terminal_marker', NOW, NOW,
                        agent='antigravity'),
        ]
        scheduled = []
        transport = SimpleNamespace()
        with (patch('opena2a.daemon.service.observe_runtime', return_value=snapshot),
              patch('opena2a.daemon.service.detect_events', return_value=events),
              patch('opena2a.daemon.service.advance_delivery', return_value=SimpleNamespace(codes=())),
              patch('opena2a.ops.rootorc_handoff.poll_backups')):
            run_cycle(self.conn, root=self.root, registry=self.registry, accounts=[agy, claude],
                      rules=DaemonRules(), quota_rules=self.quota, now=NOW, transport=transport,
                      schedule=lambda *args: scheduled.append(args))
        pending = self.conn.execute('SELECT kind, account, sources FROM quota_refresh_requests ORDER BY kind').fetchall()
        self.assertEqual([(kind, account, json.loads(sources)) for kind, account, sources in pending], [
            ('auth', agy.id, ['agy-auth', 'orca']), ('claude_backup', claude.id, ['orca']),
            ('limit', agy.id, ['agy-auth', 'orca']),
        ])
        self.assertEqual(len(scheduled), 1)

    def test_daemon_and_cli_skip_duplicate_scheduled_collection(self):
        from opena2a.daemon.service import collect_scheduled, private_lock
        at = NOW
        with private_lock(self.root / 'quota-collection.lock', blocking=True):
            self.assertIsNone(collect_scheduled(self.conn, root=self.root, collector=lambda *a, **k: self.fail(),
                                                now=at, schedule_minutes=10, accounts=[] , blocking=False))
            self.seed(0)
        self.assertIsNone(collect_scheduled(self.conn, root=self.root, collector=lambda *a, **k: self.fail(),
                                            now=at, schedule_minutes=10, accounts=[]))

    def test_service_lock_and_cleanup_are_idempotent(self):
        from opena2a.daemon.service import DaemonRules, LockBusy, maintain, private_lock
        rules = DaemonRules()
        seen = []

        def prune(*args, **kwargs):
            seen.append('quota')

        with private_lock(self.root / 'daemon.lock', blocking=False):
            with self.assertRaises(LockBusy), private_lock(self.root / 'daemon.lock', blocking=False):
                pass
            with (patch('opena2a.daemon.service.prune_quota_history', side_effect=prune),
                  patch('opena2a.daemon.service.prune_closed_events', return_value=0)):
                for now in (NOW, '2031-06-01T13:00:00Z', '2031-06-02T12:00:00Z'):
                    maintain(self.conn, self.root, self.registry.secret, [], now, rules, self.quota)
        self.assertEqual(seen, ['quota', 'quota'])

    def test_maintenance_keeps_the_status_line_in_agyw_profiles(self):
        from opena2a.daemon.service import DaemonRules, maintain

        accounts = [object()]
        with (patch('opena2a.ops.repairs.sync_agy_profiles', side_effect=([], ['fixture-profile'])) as sync,
              patch('opena2a.ops.agy_switch_host.default_home', return_value=self.root),
              patch('opena2a.daemon.service.prune_quota_history'),
              patch('opena2a.daemon.service.prune_closed_events', return_value=0),
              patch('opena2a.daemon.service.catalog_check', return_value={})):
            self.assertNotIn('agy_statusline_unsynced',
                             maintain(self.conn, self.root, self.registry.secret, accounts, NOW, DaemonRules(), self.quota))
            self.assertIn('agy_statusline_unsynced',
                          maintain(self.conn, self.root, self.registry.secret, accounts, NOW, DaemonRules(), self.quota))
        self.assertEqual([call.args for call in sync.call_args_list], [(self.root, accounts)] * 2)

    def test_daily_catalog_check_uses_cached_inputs_only(self):
        from opena2a.catalog.build import Catalog
        from opena2a.daemon.service import catalog_check
        with patch('opena2a.daemon.service.build_catalog') as build:
            build.return_value = Catalog([{'agent': 'codex', 'model': 'known', 'effort': None,
                                            'tier': 'high', 'aa_slug': 'known-slug', 'facts_as_of': NOW}],
                                         [], {'fetched_at': NOW}, {})
            first = catalog_check(self.conn, self.registry.secret, NOW, None)
            row = {'agent': 'codex', 'model': 'unmapped', 'effort': None, 'tier': 'unmapped'}
            build.return_value.rows.append(row)
            build.return_value.warnings.append('aa_slug_missing:known-slug')
            second = catalog_check(self.conn, self.registry.secret, NOW, first)
            catalog_check(self.conn, self.registry.secret, NOW, second)
        self.assertTrue(all(call.kwargs['include_unmapped'] and not call.kwargs['record_label_history']
                            for call in build.call_args_list))
        self.assertEqual(set(self.conn.execute("SELECT code FROM daemon_events WHERE scope='local'").fetchall()[i][0]
                             for i in range(2)), {'catalog_unmapped', 'catalog_slug_missing'})

    def test_catalog_check_collapses_many_deltas_into_single_summary_event_and_closes_on_recovery(self):
        from opena2a.catalog.build import Catalog
        from opena2a.daemon.service import catalog_check

        with patch('opena2a.daemon.service.build_catalog') as build:
            build.return_value = Catalog([{'agent': 'codex', 'model': 'known', 'effort': None,
                                            'tier': 'high', 'aa_slug': 'known-slug', 'facts_as_of': NOW}],
                                         [], {'fetched_at': NOW}, {})
            first = catalog_check(self.conn, self.registry.secret, NOW, None)
            for idx in range(5):
                build.return_value.rows.append(
                    {'agent': 'cursor', 'model': f'new-{idx}', 'effort': None, 'tier': 'unmapped'}
                )
            second = catalog_check(self.conn, self.registry.secret, NOW, first)
            rows = self.conn.execute(
                "SELECT code, closed_at FROM daemon_events WHERE scope='local' AND code='catalog_unmapped'"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]['closed_at'])
            # Removing all unmapped rows closes the summary event.
            build.return_value.rows[:] = [build.return_value.rows[0]]
            catalog_check(self.conn, self.registry.secret, NOW, second)
            closed = self.conn.execute(
                "SELECT closed_at, close_reason FROM daemon_events WHERE scope='local' AND code='catalog_unmapped'"
            ).fetchone()
            self.assertEqual(closed['closed_at'], NOW)
            self.assertEqual(closed['close_reason'], 'catalog_recovered')

            # Repeat delta after resolution supersedes resolved row and opens a new event.
            build.return_value.rows.append(
                {'agent': 'cursor', 'model': 'day2-new', 'effort': None, 'tier': 'unmapped'}
            )
            third = catalog_check(self.conn, self.registry.secret, NOW, first)
            with self.conn:
                self.conn.execute("""
                    UPDATE daemon_events SET resolved_at = ?, resolution_code = 'recovered'
                    WHERE scope='local' AND code='catalog_unmapped' AND closed_at IS NULL
                """, (NOW,))
            build.return_value.rows.append(
                {'agent': 'cursor', 'model': 'day3-new', 'effort': None, 'tier': 'unmapped'}
            )
            catalog_check(self.conn, self.registry.secret, NOW, third)
            open_rows = self.conn.execute("""
                SELECT resolved_at FROM daemon_events
                WHERE scope='local' AND code='catalog_unmapped' AND closed_at IS NULL
            """).fetchall()
            self.assertEqual(len(open_rows), 1)
            self.assertIsNone(open_rows[0]['resolved_at'])

            # Missing AA snapshot must NOT prematurely close catalog_slug_missing.
            build.return_value = Catalog([{'agent': 'codex', 'model': 'known', 'effort': None,
                                            'tier': 'unknown', 'aa_slug': 'known-slug', 'facts_as_of': None}],
                                         ['aa_slug_missing:known-slug'], {'fetched_at': NOW}, {})
            missing_state = catalog_check(self.conn, self.registry.secret, NOW, first)
            build.return_value = Catalog([{'agent': 'codex', 'model': 'known', 'effort': None,
                                            'tier': 'unknown', 'aa_slug': 'known-slug', 'facts_as_of': None}],
                                         ['aa_snapshot_missing'], None, {})
            catalog_check(self.conn, self.registry.secret, NOW, missing_state)
            still_open = self.conn.execute("""
                SELECT closed_at FROM daemon_events
                WHERE scope='local' AND code='catalog_slug_missing'
            """).fetchone()
            self.assertIsNone(still_open['closed_at'])

    def test_heartbeat_and_delivery_continue_during_slow_quota_source(self):
        from opena2a.daemon.service import DaemonConfig, DaemonRules, serve
        stop, entered, delivered = Event(), Event(), Event()
        root = self.root / 'continuous'
        account = Account('<test>', 'codex', None, None, None, True)
        recipient = Recipient('3' * 64, ('fixture-rootorc',), 'run:fixture')
        snapshot = RuntimeSnapshot('active', True, SCOPE, (
            Session(KEY, 'codex', scope=SCOPE, waiting=True, owner=recipient.key),
        ), recipients=(recipient,))

        def runner(argv, *, timeout):
            entered.set()
            stop.wait(3)
            raise CommandError('timeout')

        class Hook:
            targets_known = True

            def send_mail(self, recipient, event, receipt):
                delivered.set()
                return 'accepted'

        args = {'root': root, 'config': DaemonConfig(), 'rules': DaemonRules(poll_seconds=0.03),
                'quota_rules': self.quota, 'accounts': [account], 'stop': stop, 'runner': runner,
                'transport': Hook(), 'clock': lambda: NOW}
        with patch('opena2a.daemon.service.observe_runtime', return_value=snapshot):
            thread = Thread(target=serve, kwargs=args)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(delivered.wait(2))
                self.assertEqual(json.loads((root / 'daemon-health.json').read_text(encoding='utf-8'))['mode'], 'continuous')
            finally:
                stop.set()
                thread.join(4)
        self.assertFalse(thread.is_alive())

    def test_dsh_scheduling_follows_p4_delivery_and_dry_run_skips_it(self):
        from opena2a.daemon.events import _open
        from opena2a.daemon.service import DaemonRules, run_cycle
        from test_daemon_delivery import Transport

        observed = []

        class Hook(Transport):
            def send_mail(self, recipient, event, receipt):
                observed.append('mail')
                return super().send_mail(recipient, event, receipt)

        with self.conn:
            _open(self.conn, 'catalog_unmapped', 'local', KEY, 'cached_catalog_delta', NOW)
        snapshot = replace(self.snapshot, recipients=(Recipient('3' * 64, ('a2a-rootorc',), 'run:fixture'),))
        options = dict(root=self.root, registry=self.registry, accounts=[], rules=DaemonRules(),
                       quota_rules=self.quota, now=NOW, transport=Hook(),
                       schedule_ops=lambda *_: observed.append('ops'))
        with patch('opena2a.daemon.service.observe_runtime', return_value=snapshot):
            run_cycle(self.conn, **options, dry_run=True)
            self.assertEqual(observed, [])
            run_cycle(self.conn, **options)
        self.assertEqual(observed, ['mail', 'ops'])

    def test_daily_summary_is_once_after_restart_and_dry_run_is_read_only(self):
        from opena2a.daemon.delivery import HumanChannel
        from opena2a.daemon.events import _open
        from opena2a.daemon.service import DaemonRules, run_cycle

        def refuse_desktop(argv, *, timeout):
            self.fail('unconfigured Human channel invoked desktop delivery')

        channel = HumanChannel(self.root, mode='file', env={'DISPLAY': ':77'}, runner=refuse_desktop)
        with self.conn:
            _open(self.conn, 'reset_card_available', 'local', KEY, 'verified_reset_credit', NOW, severity='human')
        options = dict(root=self.root, registry=self.registry, accounts=[], rules=DaemonRules(),
                       quota_rules=self.quota, now=NOW, summary_channel=channel)
        with patch('opena2a.daemon.service.observe_runtime', return_value=self.snapshot):
            run_cycle(self.conn, **options, dry_run=True)
            self.assertFalse(channel.path.exists())
            run_cycle(self.conn, **options)
            with closing(open_db(self.path)) as restarted:
                run_cycle(restarted, **options)
        rows = [json.loads(line) for line in channel.path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(sum(row.get('type') == 'daily_summary' for row in rows), 1)
        summary = next(row for row in rows if row.get('type') == 'daily_summary')
        self.assertEqual(summary['human_required'], 1)
        self.assertEqual(summary['automatic_completed'], 0)

    def test_daemon_uses_configured_feishu_transport(self):
        from opena2a.daemon.events import _open
        from opena2a.daemon.service import DaemonRules, load_daemon_config, serve

        config = self.root / 'daemon.toml'
        config.write_text('human_channel = "feishu"\ntransport = "lark-cli"\n', encoding='utf-8')
        config.chmod(0o600)
        secrets = self.root / 'secrets.env'
        secrets.write_text('FEISHU_USER_OPEN_ID=fixture-recipient\n', encoding='utf-8')
        secrets.chmod(0o600)
        with closing(open_db(self.root / 'opena2a.sqlite')) as conn, conn:
            _open(conn, 'reset_card_available', 'local', KEY, 'verified_reset_credit', NOW, severity='human')

        observed = []

        def command(argv, *, timeout):
            self.assertTrue(argv[:3] == ['lark-cli', 'im', '+messages-send'], 'unexpected daemon command')
            self.assertEqual(timeout, 60)
            observed.append('summary' if argv[8].startswith('【OpenA2A 每日运行日报】') else 'alert')
            return '{"ok":true,"data":{"message_id":"fixture-message"}}'

        with (patch.dict(os.environ, OPENA2A_CONFIG_DIR=str(self.root)),
              patch('opena2a.daemon.service.observe_runtime', return_value=self.snapshot),
              patch('opena2a.daemon.strategy.watch_strategy', return_value=()) as strategy,
              patch('http.client.HTTPSConnection', side_effect=AssertionError('unexpected webhook')),
              patch('opena2a.runner.subprocess.Popen', side_effect=AssertionError('unexpected real subprocess'))):
            settings = load_daemon_config(config)
            options = dict(root=self.root, config=settings, rules=DaemonRules(), quota_rules=self.quota, accounts=[],
                           runner=command, clock=lambda: NOW, once=True)
            serve(**options, dry_run=True)
            self.assertEqual(observed, [])
            strategy.assert_not_called()
            result = serve(**options)
            strategy.assert_called_once()
            self.assertIsNone(strategy.call_args.kwargs.get("schedule_review"))
        self.assertEqual(observed, ['alert', 'summary'])
        self.assertEqual(result['delivery'], ['recorded'])
        self.assertNotIn('human_channel_feishu_failed', result['degraded'])

    def test_daemon_rejects_unknown_feishu_transport(self):
        from opena2a.daemon.service import DaemonError, load_daemon_config

        config = self.root / 'daemon.toml'
        config.touch(mode=0o600)
        for value in ('"invalid"', 'true', '[]'):
            config.write_text(f'human_channel = "feishu"\ntransport = {value}\n', encoding='utf-8')
            with self.assertRaisesRegex(DaemonError, '^config_invalid$'):
                load_daemon_config(config)

    def test_known_playbook_records_one_anonymous_manual_recommendation(self):
        from opena2a.daemon.events import _open, event_view
        from opena2a.daemon.service import record_playbook_advice

        account = '<grok-fixture>'
        with self.conn:
            _open(self.conn, 'quota_limit', 'account', KEY, 'fresh_quota', NOW,
                  account=account, agent='grok', pool='default')
        event_id = self.conn.execute('SELECT id FROM daemon_events').fetchone()[0]
        args = dict(now=NOW)
        self.assertEqual(record_playbook_advice(self.conn, event_id, **args), 'advice_only')
        self.assertEqual(record_playbook_advice(self.conn, event_id, **args), 'already_claimed')
        view = event_view(self.conn, event_id)
        self.assertEqual(view['advice']['code'], 'advice_only')
        self.assertEqual(view['advice']['evidence'], 'fresh_quota')
        self.assertNotIn('request_id', view['advice'])

    def test_tool_version_does_not_gate_advice(self):
        from opena2a.daemon.events import _open, event_view
        from opena2a.daemon.service import record_playbook_advice

        with self.conn:
            _open(self.conn, 'quota_limit', 'account', KEY, 'fresh_quota', NOW,
                  agent='codex', pool='default')
        event_id = self.conn.execute('SELECT id FROM daemon_events').fetchone()[0]
        self.assertEqual(record_playbook_advice(self.conn, event_id, now=NOW), 'model_unverified')
        self.assertEqual(event_view(self.conn, event_id)['advice']['code'], 'model_unverified')

    def test_continue_claim_is_persisted_before_mail_and_unknown_is_not_replayed(self):
        from opena2a.daemon.events import DetectionRules, detect_events, event_view
        from opena2a.daemon.service import advance_401_mail

        session = Session(KEY, 'antigravity', scope=SCOPE, state='idle', live=True, waiting=False,
                          dispatched=True, screen_known=True, markers=('agy_unauthorized',), tab_key='4' * 64)
        events = detect_events(self.conn, replace(self.snapshot, sessions=(session,)), (),
                               now=NOW, rules=DetectionRules())
        event, = events
        calls = []

        def send(session, event, nonce):
            row = self.conn.execute('SELECT request_id, mail_status FROM agy_401_attempts').fetchone()
            self.assertEqual(tuple(row), (nonce, None))
            calls.append(nonce)
            return 'unknown'

        transport = SimpleNamespace(send_401_continue=send)
        self.assertEqual(advance_401_mail(self.conn, event, session, transport, now=NOW), 'agy_continue_unverified')
        with closing(open_db(self.path)) as restarted:
            self.assertEqual(advance_401_mail(restarted, event, session, transport, now=NOW), 'already_claimed')
            self.assertEqual(event_view(restarted, event.id)['continuation'], 'unknown')
        self.assertEqual(len(calls), 1)

    def test_account_approval_is_case_specific_audited_and_revocable(self):
        from opena2a.daemon.events import _open, event_view
        from opena2a.daemon.service import account_write_status, record_account_authorization

        with self.conn:
            _open(self.conn, 'quota_limit', 'account', KEY, 'fresh_quota', NOW, agent='grok')
        event_id = self.conn.execute('SELECT id FROM daemon_events').fetchone()[0]
        self.assertEqual(account_write_status(self.conn, event_id, 'grok_isolated_run'), 'approval_required')
        self.assertEqual(record_account_authorization(self.conn, event_id, 'grok_isolated_run', 'approved', NOW),
                         'approved')
        self.assertEqual(record_account_authorization(self.conn, event_id, 'grok_isolated_run', 'approved', NOW),
                         'approved')
        self.assertEqual(account_write_status(self.conn, event_id, 'grok_isolated_run'), 'approved')
        self.assertEqual(account_write_status(self.conn, event_id, 'grok_switch'), 'approval_required')
        self.assertEqual(account_write_status(self.conn, event_id, 'codex_switch'), 'advice_only')
        self.assertEqual(account_write_status(self.conn, event_id, 'login'), 'human_required')
        self.assertEqual(record_account_authorization(self.conn, event_id, 'grok_isolated_run', 'revoked', NOW),
                         'revoked')
        self.assertEqual(account_write_status(self.conn, event_id, 'grok_isolated_run'), 'revoked')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM daemon_authorizations').fetchone()[0], 2)
        self.assertEqual(event_view(self.conn, event_id)['authorizations'], {'grok_isolated_run': 'revoked'})

    def test_cycle_exception_is_recorded_and_loop_continues(self):
        from opena2a.daemon.service import DaemonConfig, DaemonRules, health, serve
        states = []
        attempts = 0

        class ObserveHeartbeat(Event):
            def wait(stop, timeout=None):
                status, state = health(self.root, now=NOW)
                self.assertEqual(status, 0)
                states.append(state['degraded'])
                recovered = (len(states) >= 2 and 'quota_collection_failed' in states[-2]
                             and 'quota_collection_failed' not in states[-1])
                if recovered or len(states) >= 100:
                    stop.set()
                return super().wait(timeout)

        def observe(*args, **kwargs):
            if not states:
                raise KeyError('fixture@example.com')
            return self.snapshot

        def collect(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise KeyError('fixture@example.com')
            return SimpleNamespace(costs={})

        with (
            patch('opena2a.daemon.service.observe_runtime', side_effect=observe),
            patch('opena2a.daemon.service.collect_quota', side_effect=collect),
        ):
            serve(root=self.root, config=DaemonConfig(), rules=DaemonRules(poll_seconds=0.01),
                  quota_rules=self.quota, accounts=[Account('<test>', 'codex', None, None, None, True)],
                  stop=ObserveHeartbeat(), clock=lambda: NOW)
        self.assertIn('cycle_failed:invalid_data', states[0])
        self.assertTrue(any('quota_collection_failed' in state for state in states[1:-1]))
        self.assertNotIn('quota_collection_failed', states[-1])
        self.assertNotIn('fixture@example.com', (self.root / 'daemon-health.json').read_text(encoding='utf-8'))

    def test_package_fingerprint_tracks_source_and_data_metadata(self):
        from opena2a.daemon import service

        package = self.root / 'opena2a'
        (package / 'daemon').mkdir(parents=True)
        (package / 'data').mkdir()
        source = package / 'daemon' / 'module.py'
        source.write_text('enabled = True', encoding='utf-8')
        data = package / 'data' / 'resource.toml'
        data.write_text('enabled = true', encoding='utf-8')
        with patch.object(service, '_PACKAGE', package, create=True):
            loaded = service._package_fingerprint()
            (package / 'daemon' / 'ignored.pyc').touch()
            self.assertEqual(service._package_fingerprint(), loaded)
            mtime = source.stat().st_mtime_ns + 1_000_000_000
            os.utime(source, ns=(mtime, mtime))
            edited = service._package_fingerprint()
            self.assertNotEqual(edited, loaded)
            data.rename(data.with_name('renamed.toml'))
            self.assertNotEqual(service._package_fingerprint(), edited)

    def test_daemon_detects_code_change_and_delivers_one_human_alert(self):
        from opena2a.daemon.events import event_view
        from opena2a.daemon.service import DaemonConfig, DaemonRules, health, serve
        from test_daemon_delivery import Transport

        package = self.root / 'opena2a'
        data = package / 'data' / 'nested'
        data.mkdir(parents=True)
        resource = data / 'resource.toml'
        resource.write_text('enabled = true', encoding='utf-8')
        snapshots = []
        transport = Transport()
        snapshot = replace(self.snapshot, recipients=(Recipient(KEY, ('fixture',), 'run:fixture'),))

        def clock():
            return format_utc(utc_now(NOW) + timedelta(minutes=len(snapshots)))

        class ObserveHeartbeat(Event):
            def wait(stop, timeout=None):
                state = json.loads((self.root / 'daemon-health.json').read_text(encoding='utf-8'))
                snapshots.append(state)
                if len(snapshots) == 1:
                    mtime = resource.stat().st_mtime_ns + 1_000_000_000
                    os.utime(resource, ns=(mtime, mtime))
                if len(snapshots) == 3:
                    stop.set()
                return stop.is_set()

        with (patch('opena2a.daemon.service._PACKAGE', package, create=True),
              patch('opena2a.daemon.service.observe_runtime', return_value=snapshot)):
            serve(root=self.root, config=DaemonConfig(), rules=DaemonRules(), quota_rules=self.quota,
                  accounts=[], stop=ObserveHeartbeat(), clock=clock, transport=transport)
            _, stale = health(self.root, now=clock())
            with closing(open_db(self.root / 'opena2a.sqlite')) as conn:
                event, = conn.execute("SELECT * FROM daemon_events WHERE code = 'daemon_code_stale'").fetchall()
                self.assertEqual(event_view(conn, event['id'], minimal=True)['code'], 'daemon_code_stale')
                self.assertEqual(event['severity'], 'human')
                self.assertIsNone(event['closed_at'])
                self.assertEqual(transport.calls, [('human', event['id'], snapshots[1]['last_iteration_at'])])

            fresh = serve(root=self.root, config=DaemonConfig(), rules=DaemonRules(), quota_rules=self.quota,
                          accounts=[], clock=clock, once=True, transport=transport)
            self.assertNotIn('daemon_code_stale', fresh['degraded'])
            with closing(open_db(self.root / 'opena2a.sqlite')) as conn:
                self.assertEqual(conn.execute('SELECT closed_at FROM daemon_events WHERE id = ?',
                                              (event['id'],)).fetchone()[0], clock())
        self.assertNotIn('daemon_code_stale', snapshots[0]['degraded'])
        self.assertNotIn('code_changed_at', snapshots[0])
        self.assertIn('daemon_code_stale', stale['degraded'])
        self.assertEqual(stale['code_loaded_at'], NOW)
        self.assertEqual(stale['code_changed_at'], snapshots[1]['last_iteration_at'])

    def test_strategy_review_executor_leaves_heartbeat_running(self):
        from threading import current_thread

        from opena2a.daemon.service import DaemonConfig, DaemonRules, serve

        stop, entered, release = Event(), Event(), Event()
        seen = []

        def review():
            seen.append(current_thread().name)
            entered.set()
            release.wait(5)

        def watch(*args, schedule_review=None, **kwargs):
            if schedule_review is None:
                stop.set()
                return ()
            if not seen:
                future = schedule_review(review)
                self.assertTrue(entered.wait(3))
                self.assertFalse(future.done())
            else:
                heartbeat = json.loads((self.root / 'daemon-health.json').read_text(encoding='utf-8'))
                self.assertEqual(heartbeat['mode'], 'continuous')
                stop.set()
                release.set()
            return ()

        config = DaemonConfig(None, 'local', None, (), 'file')
        with (patch('opena2a.daemon.service.observe_runtime', return_value=self.snapshot),
              patch('opena2a.daemon.service.maintain', return_value=()),
              patch('opena2a.daemon.strategy.watch_strategy', side_effect=watch) as strategy):
            serve(root=self.root, config=config, rules=DaemonRules(poll_seconds=0), quota_rules=self.quota,
                  accounts=[], stop=stop, clock=lambda: NOW)
        self.assertEqual(strategy.call_count, 2)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith('opena2a-strategy-review'))

    def test_delivery_degraded_persists_until_mail_succeeds(self):
        from opena2a.daemon.service import CycleResult, DaemonConfig, DaemonRules, serve

        cycles = iter([
            CycleResult(self.snapshot, False, delivery=('orca_sender_rejected', 'recorded'),
                        event_count=1, codes=('orca_sender_rejected',)),
            CycleResult(self.snapshot, False, delivery=(), event_count=1, codes=()),
            CycleResult(self.snapshot, False, delivery=('mail_accepted',), event_count=1, codes=()),
        ])
        snapshots = []
        stop = Event()

        def fake_cycle(*args, **kwargs):
            return next(cycles)

        def watch(*args, **kwargs):
            return ()

        orig_write = None

        class CapturingStop(Event):
            def wait(self, timeout=None):
                snapshots.append(json.loads((self.root / 'daemon-health.json').read_text(encoding='utf-8')))
                if len(snapshots) >= 3:
                    self.set()
                return self.is_set()

        stop = CapturingStop()
        stop.root = self.root
        with (patch('opena2a.daemon.service.run_cycle', side_effect=fake_cycle),
              patch('opena2a.daemon.service.maintain', return_value=()),
              patch('opena2a.daemon.strategy.watch_strategy', side_effect=watch)):
            serve(root=self.root, config=DaemonConfig(), rules=DaemonRules(poll_seconds=0),
                  quota_rules=self.quota, accounts=[], stop=stop, clock=lambda: NOW)
        self.assertIn('orca_sender_rejected', snapshots[0]['degraded'])
        self.assertIn('orca_sender_rejected', snapshots[1]['degraded'])
        self.assertNotIn('orca_sender_rejected', snapshots[2]['degraded'])

    def test_runtime_changed_auto_rebinds_when_unpinned_and_stays_locked_when_pinned(self):
        from opena2a.daemon.orca import RuntimeSnapshot
        from opena2a.daemon.service import CycleResult, DaemonConfig, DaemonRules, serve

        seen_runtime_ids = []
        cycles = iter([
            CycleResult(RuntimeSnapshot('active', True, KEY, runtime_id='rt_old'), False, event_count=0, codes=()),
            CycleResult(RuntimeSnapshot('unknown', False, None), False, event_count=0, codes=('orca_runtime_changed',)),
            CycleResult(RuntimeSnapshot('active', True, KEY, runtime_id='rt_new'), False, event_count=0, codes=()),
        ])

        def fake_cycle(*args, **kwargs):
            seen_runtime_ids.append(kwargs['registry'].runtime_id)
            return next(cycles)

        class StopAfter(Event):
            def __init__(self, limit):
                super().__init__()
                self.limit = limit
                self.count = 0

            def wait(self, timeout=None):
                self.count += 1
                if self.count >= self.limit:
                    self.set()
                return self.is_set()

        with (patch('opena2a.daemon.service.run_cycle', side_effect=fake_cycle),
              patch('opena2a.daemon.service.maintain', return_value=()),
              patch('opena2a.daemon.strategy.watch_strategy', return_value=())):
            serve(root=self.root, config=DaemonConfig(), rules=DaemonRules(poll_seconds=0),
                  quota_rules=self.quota, accounts=[], stop=StopAfter(3), clock=lambda: NOW)
        self.assertEqual(seen_runtime_ids, [None, 'rt_old', None])

        # Explicitly pinned runtime_id in config must NOT auto-rebind.
        pinned_seen = []
        pinned_cycles = iter([
            CycleResult(RuntimeSnapshot('unknown', False, None), False, event_count=0, codes=('orca_runtime_changed',)),
            CycleResult(RuntimeSnapshot('unknown', False, None), False, event_count=0, codes=('orca_runtime_changed',)),
        ])

        def fake_pinned(*args, **kwargs):
            pinned_seen.append(kwargs['registry'].runtime_id)
            return next(pinned_cycles)

        with (patch('opena2a.daemon.service.run_cycle', side_effect=fake_pinned),
              patch('opena2a.daemon.service.maintain', return_value=()),
              patch('opena2a.daemon.strategy.watch_strategy', return_value=())):
            serve(root=self.root, config=DaemonConfig(runtime_id='rt_pinned'), rules=DaemonRules(poll_seconds=0),
                  quota_rules=self.quota, accounts=[], stop=StopAfter(2), clock=lambda: NOW)
        self.assertEqual(pinned_seen, ['rt_pinned', 'rt_pinned'])

    def test_transient_delivery_degraded_clears_when_no_open_events_remain(self):
        from opena2a.daemon.service import CycleResult, DaemonConfig, DaemonRules, serve

        cycles = iter([
            CycleResult(self.snapshot, False, delivery=('target_unknown',), event_count=1, codes=()),
            CycleResult(self.snapshot, False, delivery=(), event_count=0, codes=()),
        ])
        snapshots = []

        class CapturingStop(Event):
            def wait(self, timeout=None):
                snapshots.append(json.loads((self.root / 'daemon-health.json').read_text(encoding='utf-8')))
                if len(snapshots) >= 2:
                    self.set()
                return self.is_set()

        stop = CapturingStop()
        stop.root = self.root
        with (patch('opena2a.daemon.service.run_cycle', side_effect=lambda *a, **k: next(cycles)),
              patch('opena2a.daemon.service.maintain', return_value=()),
              patch('opena2a.daemon.strategy.watch_strategy', return_value=())):
            serve(root=self.root, config=DaemonConfig(), rules=DaemonRules(poll_seconds=0),
                  quota_rules=self.quota, accounts=[], stop=stop, clock=lambda: NOW)
        self.assertIn('delivery_degraded', snapshots[0]['degraded'])
        self.assertNotIn('delivery_degraded', snapshots[1]['degraded'])
