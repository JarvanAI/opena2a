from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from opena2a.quota.accounts import Account
from opena2a.quota.collect import QuotaRow

NOW = '2031-05-01T12:00:00Z'
RESET = '2031-05-01T13:00:00Z'
CLAUDE = Account('<claude-fixture>', 'claude', 'pro', None, None, True)
AGY = Account('<agy-fixture>', 'antigravity', 'ultra', None, None, True, agyw_profile='fixture')
FIVE_HOURS = QuotaRow(CLAUDE.id, 'claude', 'default', '5h', 90, RESET, NOW, 'orca', 0, (), 'ok')
WEEKLY = replace(FIVE_HOURS, period='weekly', used_percent=95)


class RootorcBackupTests(unittest.TestCase):
    def test_claude_backup_thresholds_require_fresh_attribution(self):
        from opena2a.ops.rootorc_handoff import quota_threshold

        self.assertEqual(quota_threshold([FIVE_HOURS], CLAUDE.id, NOW), 'threshold')
        self.assertEqual(quota_threshold([WEEKLY], CLAUDE.id, NOW), 'threshold')
        self.assertEqual(quota_threshold([replace(FIVE_HOURS, flags=('stale',))], CLAUDE.id, NOW), 'stale')
        self.assertEqual(quota_threshold([replace(FIVE_HOURS, resets_at=NOW)], CLAUDE.id, NOW), 'stale')
        self.assertEqual(quota_threshold([FIVE_HOURS], '<claude-unattributed>', NOW), 'stale')
        self.assertEqual(quota_threshold([replace(FIVE_HOURS, used_percent=100)], CLAUDE.id, NOW), 'exhausted')

    def test_backup_routes_skip_paused_and_exhausted_pools(self):
        from opena2a.ops.rootorc_handoff import backup_routes

        rows = [
            dict(agent='antigravity', model='claude-opus-5-5', cli_model_id='opus-medium-fixture',
                 effort='medium', pool='claude-gpt'),
            dict(agent='antigravity', model='claude-opus-5-5', cli_model_id='opus-fixture',
                 effort='high', pool='claude-gpt'),
            dict(agent='antigravity', model='gemini-4-carbon', cli_model_id='carbon-fixture',
                 effort='high', pool='gemini'),
            dict(agent='antigravity', model='gemini-4-neon', cli_model_id='neon-fixture',
                 effort='xhigh', pool='gemini'),
        ]
        routes = backup_routes(rows, [AGY], date(2031, 5, 1))
        self.assertEqual([(item['model'], item['effort']) for item in routes],
                         [('claude-opus-5-5', 'high'), ('gemini-4-neon', 'xhigh')])
        paused = replace(AGY, paused_until=date(2031, 5, 2))
        self.assertEqual(backup_routes(rows, [paused], date(2031, 5, 1)), [])
        self.assertEqual(backup_routes(rows, [paused], date(2031, 5, 2)), routes)
        pro = replace(AGY, plan='pro')
        self.assertEqual([item['model'] for item in backup_routes(rows, [pro], date(2031, 5, 1))],
                         ['gemini-4-neon'])

    def test_backup_start_is_once_per_rootorc(self):
        from opena2a.ops.operation_plan import OperationPlans
        from opena2a.ops.rootorc_handoff import start_backup

        with TemporaryDirectory() as tmproot:
            store = OperationPlans(Path(tmproot), clock=lambda: NOW)
            route = {'account': AGY.id, 'pool': 'gemini'}
            plan_id = store.create({'runtime': 'fixture-runtime', 'routes': [route]})
            host = Mock()
            host.operator.return_value = (('fixture', 'fixture', 'rootorc'), 'term_owner', 'i', (2, 3))
            host.launch_backup.return_value = {'replacement': 'term_backup', 'launch_incarnation': 'inc-backup'}
            store.authorize(plan_id, host, pid=10)
            self.assertEqual(start_backup(store, plan_id, host, route), 'launched')
            self.assertEqual(start_backup(store, plan_id, host, route), 'launched')
            host.launch_backup.assert_called_once()

    def test_stale_quota_emits_rootorc_event_without_launching(self):
        from contextlib import closing
        from unittest.mock import patch

        from opena2a.daemon.events import event_view
        from opena2a.daemon.orca import RegistryConfig, RuntimeSnapshot, Session, _key
        from opena2a.ops.operation_plan import OperationPlans
        from opena2a.ops.rootorc_handoff import poll_backups
        from opena2a.quota.forecast import load_quota_rules
        from opena2a.store import open_db

        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = OperationPlans(root / 'rootorc-backup', clock=lambda: NOW)
            canonical = ['fixture-authority', 'fixture-profile', 'fixture-rootorc']
            spec = {'runtime': 'fixture-runtime', 'registry': canonical, 'handle': 'term_old',
                    'account': CLAUDE.id, 'routes': [], 'incarnation': 'fixture-incarnation'}
            plan = store.create(spec)
            operator = Mock()
            operator.operator.return_value = (tuple(canonical), 'term_old', 'fixture-incarnation', (4, 2))
            store.authorize(plan, operator, pid=2)
            registry = RegistryConfig({'fixture': True}, 'local', spec['runtime'], b'x' * 32)
            owner = _key(registry.secret, 'recipient', *canonical)
            scope = '1' * 64
            session = Session('2' * 64, 'claude', owner=owner, scope=scope,
                              session_ref={'terminal_handle': spec['handle']})
            snapshot = RuntimeSnapshot('active', True, scope, (session,), registry_config=registry,
                                       runtime_id=spec['runtime'], routing_ready=True)
            with (closing(open_db(root / 'fixture.sqlite')) as conn,
                  patch('opena2a.ops.rootorc_handoff.RootorcHost') as host,
                  patch('opena2a.ops.rootorc_handoff.load_accounts', return_value=[CLAUDE])):
                poll_backups(conn, root=root, snapshot=snapshot,
                             rows=[replace(FIVE_HOURS, flags=('stale',))],
                             quota_rules=load_quota_rules(), now=NOW, runner=Mock())
                event_id, = conn.execute("SELECT id FROM daemon_events WHERE code = 'claude_quota_stale'").fetchone()
                self.assertEqual(event_view(conn, event_id)['severity'], 'rootorc')
                host.assert_not_called()

class RootorcTakeoverTests(unittest.TestCase):
    def setUp(self):
        from opena2a.ops.operation_plan import OperationPlans

        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = OperationPlans(self.root / 'plans', clock=lambda: NOW)
        self.spec = {'runtime': 'fixture-runtime', 'handle': 'term_old', 'registry': ['fixture', 'fixture', 'fixture'],
                     'run': 'run-fixture', 'session': 'fixture-session'}
        self.plan_id = self.store.create(self.spec)
        self.host = Mock()
        self.host.operator.return_value = (('fixture', 'fixture', 'rootorc'), 'term_owner', 'i', (2, 3))
        self.host.takeover_source.return_value = 'exhausted'
        self.host.read_predecessor.return_value = ('Synthetic public continuation', 'adapter')
        self.host.takeover_caller.return_value = SimpleNamespace(
            handle='term_new', incarnation='fixture-backup', agent='codex')
        self.store.authorize(self.plan_id, self.host, pid=10)
        with self.store.locked(self.plan_id) as record:
            record.update(phase='handoff_ready', replacement='term_new', route={'agent': 'codex'},
                          backup_incarnation='fixture-backup')
            self.store.save(record)

    def test_rootorc_takeover_preserves_run_tasks_and_name(self):
        from opena2a.ops.rootorc_handoff import prepare_takeover, read_takeover, take_over

        receipt = prepare_takeover(self.store, self.plan_id, self.host, pid=10)
        self.assertTrue(receipt['handoff_missing'])
        page = read_takeover(self.store, self.plan_id, self.host, pid=10, digest=receipt['digest'], offset=0, limit=1000)
        self.assertIn('Synthetic public continuation', page['text'])
        self.assertEqual(take_over(self.store, self.plan_id, self.host, pid=10), 'taken_over')
        self.host.transfer_run.assert_called_once()
        self.assertEqual(self.host.transfer_run.call_args.args[0]['spec']['run'], self.spec['run'])
        self.assertTrue(self.store.read(self.plan_id)['handoff_missing'])

    def test_takeover_is_fenced_and_never_returns_on_reset(self):
        from opena2a.ops.operation_plan import PlanError
        from opena2a.ops.rootorc_handoff import prepare_takeover, read_takeover, take_over

        receipt = prepare_takeover(self.store, self.plan_id, self.host, pid=10)
        with self.assertRaisesRegex(PlanError, 'handoff_read_required'):
            take_over(self.store, self.plan_id, self.host, pid=10)
        read_takeover(self.store, self.plan_id, self.host, pid=10, digest=receipt['digest'], offset=0, limit=1000)
        self.host.takeover_source.return_value = 'below'
        with self.assertRaisesRegex(PlanError, 'claude_limit_unverified'):
            take_over(self.store, self.plan_id, self.host, pid=10)
        self.host.transfer_run.assert_not_called()
        self.host.takeover_source.return_value = 'exhausted'
        self.assertEqual(take_over(self.store, self.plan_id, self.host, pid=10), 'taken_over')
        self.host.takeover_source.return_value = 'below'
        self.assertEqual(take_over(self.store, self.plan_id, self.host, pid=10), 'taken_over')
        self.host.transfer_run.assert_called_once()

    def test_missing_source_history_does_not_block_run(self):
        from opena2a.ops.rootorc_handoff import emit_takeover_events, prepare_takeover, take_over
        from opena2a.daemon.events import event_view
        from opena2a.daemon.orca import RegistryConfig, RuntimeSnapshot
        from opena2a.store import open_db

        self.host.read_predecessor.side_effect = FileNotFoundError
        receipt = prepare_takeover(self.store, self.plan_id, self.host, pid=10)
        self.assertEqual(receipt['coverage'], 'history_unavailable')
        self.assertEqual(receipt['characters'], 0)
        self.assertEqual(take_over(self.store, self.plan_id, self.host, pid=10), 'taken_over')
        snapshot = RuntimeSnapshot(runtime_id=self.spec['runtime'], registry_config=RegistryConfig(None, 'local', None, b'x' * 32),
                                   routing_ready=True)
        conn = open_db(self.root / 'fixtures.sqlite')
        self.addCleanup(conn.close)
        emit_takeover_events(conn, [self.store.read(self.plan_id)], snapshot, NOW)
        row = conn.execute('SELECT id FROM daemon_events WHERE code = ?', ('rootorc_handoff_missing',)).fetchone()
        self.assertEqual(event_view(conn, row['id'])['severity'], 'human')

    def test_conflicting_run_rebind_never_writes_and_success_is_idempotent(self):
        from opena2a.ops.coordination import CoordinationError, bind_run

        reader = Mock()
        record = {'id': 'run-fixture', 'consumer_generation': 3, 'coordinator_handle': 'term_third'}
        reader.query.return_value = {'run': record}
        with self.assertRaisesRegex(CoordinationError, 'run_binding_conflict'):
            bind_run(reader, 'run-fixture', 'term_old', 'term_new', 'fixture-request')
        reader.query.assert_called_once()
        old = dict(record, coordinator_handle='term_old')
        new = dict(record, coordinator_handle='term_new', consumer_generation=4)
        reader.query.reset_mock()
        reader.query.side_effect = [{'run': old}, {}, {'run': new}, {'run': new}]
        bind_run(reader, 'run-fixture', 'term_old', 'term_new', 'fixture-request')
        bind_run(reader, 'run-fixture', 'term_old', 'term_new', 'fixture-request')
        self.assertEqual([call.args[1] for call in reader.query.call_args_list],
                         ['run-show', 'run-use', 'run-show', 'run-show'])

    def test_exhausted_backup_notice_claims_once_and_always_notifies_human(self):
        from opena2a.ops.rootorc_handoff import emit_takeover_events, notify_backup
        from opena2a.daemon.orca import RegistryConfig, RuntimeSnapshot
        from opena2a.store import open_db

        self.host.wake_backup.return_value = 'submitted'
        notify_backup(self.store, self.plan_id, self.host)
        notify_backup(self.store, self.plan_id, self.host)
        self.host.wake_backup.assert_called_once()
        record = self.store.read(self.plan_id)
        self.assertEqual(record['activation_notice'], 'submitted')
        snapshot = RuntimeSnapshot(runtime_id=self.spec['runtime'],
                                   registry_config=RegistryConfig(None, 'local', None, b'x' * 32))
        conn = open_db(self.root / 'fixture.sqlite')
        self.addCleanup(conn.close)
        emit_takeover_events(conn, [record], snapshot, NOW)
        self.assertEqual(conn.execute('SELECT code, severity FROM daemon_events').fetchone()[:],
                         ('rootorc_takeover_due', 'human'))
