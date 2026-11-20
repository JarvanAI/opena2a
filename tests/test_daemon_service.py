from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import json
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

    def test_cycle_checks_needs_refresh_and_collects_full_batch_once_when_due(self):
        self.assertTrue(self.cycle().collection_due)
        self.assertEqual(len(self.seen), 1)
        self.assertIsNone(self.seen[0].get('sources'))
        self.seed(10)
        self.assertFalse(self.cycle().collection_due)
        self.assertEqual(self.seen, [])
        self.assertTrue(self.cycle(at='2031-06-01T12:01:00Z').collection_due)

    def test_cycle_uses_sixty_minutes_only_when_no_live_agents_are_proven(self):
        self.seed(25)
        inactive = RuntimeSnapshot('inactive', True, SCOPE)
        self.assertFalse(self.cycle(inactive).collection_due)
        self.assertTrue(self.cycle(RuntimeSnapshot()).collection_due)
        self.assertTrue(self.cycle().collection_due)
        self.assertTrue(self.cycle(inactive, at='2031-06-01T12:36:00Z').collection_due)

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
                self.assertEqual(json.loads((root / 'daemon-health.json').read_text())['mode'], 'continuous')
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
        snapshot = replace(self.snapshot, recipients=(Recipient('3' * 64, ('fixture',), 'run:fixture'),))
        options = dict(root=self.root, registry=self.registry, accounts=[], rules=DaemonRules(),
                       quota_rules=self.quota, now=NOW, transport=Hook(),
                       schedule_ops=lambda *_: observed.append('ops'))
        with patch('opena2a.daemon.service.observe_runtime', return_value=snapshot):
            run_cycle(self.conn, **options, dry_run=True)
            self.assertEqual(observed, [])
            run_cycle(self.conn, **options)
        self.assertEqual(observed, ['mail', 'ops'])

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
        self.assertNotIn('fixture@example.com', (self.root / 'daemon-health.json').read_text())
