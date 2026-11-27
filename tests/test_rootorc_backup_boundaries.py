"""Exercise backup routing and runtime fences with synthetic evidence."""

from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from opena2a.catalog.inventory import collect
from opena2a.daemon.orca import RegistryConfig, RuntimeReader
from opena2a.ops.operation_plan import OperationPlans, PlanError
from opena2a.quota.accounts import Account
from opena2a.runner import CommandError
from opena2a.store import open_db
from test_rootorc_backup import AGY, CLAUDE, FIVE_HOURS, NOW, WEEKLY


class BackupBoundaries(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {'OPENA2A_DATA_DIR': str(self.root / 'data'),
                                                  'OPENA2A_CONFIG_DIR': str(self.root / 'config')}))
        self.conn = self.enterContext(closing(open_db(self.root / 'fixture.sqlite')))

    def _backup_plan_for_approval(self):
        from opena2a.ops.rootorc_handoff import backup_routes
        from opena2a.paths import data_dir

        models = [
            dict(agent='antigravity', model='claude-opus-5-5', effort='high',
                 cli_model_id='opus-fixture', pool='claude-gpt'),
            dict(agent='antigravity', model='gemini-4-neon', effort='high',
                 cli_model_id='neon-fixture', pool='gemini'),
        ]
        routes = backup_routes(models, [AGY], date(2031, 5, 1))
        spec = {'runtime': 'fixture-runtime', 'routes': routes}
        store = OperationPlans(data_dir() / 'rootorc-backup')
        host = self.enterContext(patch('opena2a.cli_rootorc.RootorcHost')).return_value
        host.operator.return_value = (('fixture', 'fixture', 'rootorc'), 'term_operator', 'fixture-inc', (3, 4))
        host.terminal.return_value = ('term_approver', 'fixture-inc')
        return store, store.create(spec), host

    def _backup_cli(self, *args):
        from contextlib import redirect_stdout
        from io import StringIO
        from opena2a.cli_rootorc import main

        with redirect_stdout(StringIO()) as output:
            code = main(['backup', *args])
        return code, json.loads(output.getvalue())

    def _select_backup_route(self, record, *, eligible_routes=None):
        from opena2a.ops.rootorc_handoff import select_route
        from opena2a.quota.forecast import load_quota_rules

        rows = [
            replace(FIVE_HOURS, account=AGY.id, agent=AGY.agent, pool=pool, period=period, used_percent=20)
            for pool in ('claude-gpt', 'gemini') for period in ('5h', 'weekly')
        ]
        return select_route(self.conn, record, (), rows, [AGY], load_quota_rules(), NOW,
                            eligible_routes=eligible_routes)

    def test_human_confirmation_can_select_neon_over_available_opus(self):
        store, plan_id, _ = self._backup_plan_for_approval()
        pending = store.read(plan_id)
        opus, neon = pending['spec']['routes']
        self.assertEqual(self._select_backup_route(pending), opus)
        self.assertEqual(
            self._backup_cli('--confirm', plan_id, '--approved-by', 'human', '--asked-at', pending['created_at'],
                             '--route', 'antigravity/gemini-4-neon/high'),
            (0, {'code': 'approved', 'plan_id': plan_id}),
        )
        record = store.read(plan_id)
        self.assertEqual(record['spec'], pending['spec'])
        self.assertEqual(record['approval']['routes'],
                         [dict(agent='antigravity', model='gemini-4-neon', effort='high')])
        self.assertEqual(self._select_backup_route(record), neon)
        self.assertIsNone(self._select_backup_route(record, eligible_routes=[opus]))

    def test_confirmation_rejects_any_route_outside_the_plan_without_saving(self):
        store, plan_id, _ = self._backup_plan_for_approval()
        pending = store.read(plan_id)
        self.assertEqual(
            self._backup_cli('--confirm', plan_id, '--route', 'antigravity/gemini-4-neon/high',
                             '--route', 'antigravity/gemini-4-neon/xhigh'),
            (2, {'code': 'route_not_in_plan'}),
        )
        self.assertEqual(store.read(plan_id), pending)

    def test_confirmation_without_routes_preserves_the_default_order(self):
        store, plan_id, _ = self._backup_plan_for_approval()
        self.assertEqual(self._backup_cli('--confirm', plan_id), (0, {'code': 'approved', 'plan_id': plan_id}))
        record = store.read(plan_id)
        self.assertNotIn('routes', record['approval'])
        self.assertEqual(self._select_backup_route(record), record['spec']['routes'][0])

    def test_status_shows_only_approved_route_selectors_in_plan_order(self):
        store, plan_id, _ = self._backup_plan_for_approval()
        self.assertEqual(
            self._backup_cli('--confirm', plan_id, '--route', 'antigravity/gemini-4-neon/high',
                             '--route', 'antigravity/claude-opus-5-5/high',
                             '--route', 'antigravity/gemini-4-neon/high'),
            (0, {'code': 'approved', 'plan_id': plan_id}),
        )
        selectors = [
            dict(agent='antigravity', model='claude-opus-5-5', effort='high'),
            dict(agent='antigravity', model='gemini-4-neon', effort='high'),
        ]
        record = store.read(plan_id)
        self.assertEqual(record['approval']['routes'], selectors)
        self.assertEqual(self._select_backup_route(record), record['spec']['routes'][0])
        code, status = self._backup_cli('--status', plan_id)
        self.assertEqual(code, 0)
        self.assertEqual(status['approved_routes'], selectors)
        for private in (AGY.id, AGY.agyw_profile, *record['approval']['endpoint']):
            self.assertNotIn(private, json.dumps(status))

    def test_launch_rejects_unapproved_routes_and_checks_existing_spec_membership(self):
        from opena2a.ops.rootorc_handoff import start_backup

        store, plan_id, host = self._backup_plan_for_approval()
        opus, neon = store.read(plan_id)['spec']['routes']
        self.assertEqual(
            self._backup_cli('--confirm', plan_id, '--route', 'antigravity/gemini-4-neon/high'),
            (0, {'code': 'approved', 'plan_id': plan_id}),
        )
        with self.assertRaisesRegex(PlanError, '^route_not_approved$'):
            start_backup(store, plan_id, host, opus)
        with self.assertRaisesRegex(PlanError, '^plan_changed$'):
            start_backup(store, plan_id, host, dict(neon, profile='another-fixture'))
        self.assertEqual(store.read(plan_id)['phase'], 'planned')
        host.prepare_launch.assert_not_called()
        host.launch_backup.return_value = {'replacement': 'term_backup', 'launch_incarnation': 'inc-backup'}
        self.assertEqual(start_backup(store, plan_id, host, neon), 'launched')
        self.assertEqual(store.read(plan_id)['route'], neon)

    def test_backup_routes_use_the_same_chain_as_recommendation(self):
        from opena2a.ops.rootorc_handoff import catalog_routes

        codex = Account('<codex-fixture>', 'codex', 'plus', 'fixture-codex', None, True)
        output = ('claude-opus-5-5-high\tClaude Opus 5.5 (High)\n'
                  'gemini-4-carbon-high\tGemini 4 Carbon (High)\n'
                  'gemini-4-neon-high\tGemini 4 Neon (High)\n'
                  'gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n'
                  'gemini-4-hydrogen-xhigh\tGemini 4 Hydrogen (XHigh)\n')
        cache = self.root / 'models.json'
        cache.write_text(json.dumps({'models': [{'slug': 'gpt-6.2-astra', 'visibility': 'list',
                                                'supported_reasoning_levels': ['high', 'xhigh']}]}), encoding='utf-8')
        collect(self.conn, agents=['antigravity', 'codex', 'claude'], runner=lambda argv: output, now=NOW,
                codex_cache_path=cache)
        routes = catalog_routes(self.conn, [CLAUDE, AGY, codex], NOW)
        self.assertEqual([(row['model'], row['effort']) for row in routes],
                         [('claude-opus-5-5', 'high'), ('gemini-4-neon', 'high'), ('gpt-6.2-astra', 'high')])
        self.assertEqual(routes[0]['effort'], 'high')

    def test_account_query_is_host_local_and_fenced(self):
        calls = []
        def run(argv, *, timeout):
            calls.append(tuple(argv))
            return json.dumps({'ok': True, '_meta': {'runtimeId': 'fixture-runtime'}, 'result': {'value': 1}})
        config = RegistryConfig(None, 'local', 'fixture-runtime', b'')
        with patch('opena2a.daemon.orca.resolve_orca', return_value='fixture-orca'):
            reader = RuntimeReader(config, run, b'')
            self.assertEqual(reader.local_accounts(), {'value': 1})
        self.assertEqual(calls, [('fixture-orca', 'account', 'list', '--json')])
        for bad, code in (({'ok': True, '_meta': {'runtimeId': 'wrong'}, 'result': {}}, 'orca_runtime_changed'),
                          ({'ok': False}, 'orca_unavailable'), ('bad json', 'orca_schema')):
            reader.runner = lambda *a, **kw: bad if isinstance(bad, str) else json.dumps(bad)
            with self.assertRaisesRegex(CommandError, code):
                reader.local_accounts()
        reader.config = replace(config, environment='remote')
        reader.runner = Mock()
        with self.assertRaisesRegex(CommandError, 'local_runtime_required'):
            reader.local_accounts()
        reader.runner.assert_not_called()

    def test_failed_preflight_is_not_a_claimed_launch(self):
        from opena2a.ops.rootorc_handoff import start_backup
        from opena2a.ops.session_relocate import RelocateError

        store = OperationPlans(self.root / 'plans', clock=lambda: NOW)
        route = {'agent': 'codex'}
        plan_id = store.create({'runtime': 'fixture-runtime', 'routes': [route]})
        host = Mock()
        host.operator.return_value = (('fixture', 'fixture', 'rootorc'), 'term_operator', 'inc', (3, 4))
        store.authorize(plan_id, host, pid=3)
        host.prepare_launch.side_effect = RelocateError('target_unverified')
        with self.assertRaisesRegex(RelocateError, 'target_unverified'):
            start_backup(store, plan_id, host, route)
        self.assertEqual(store.read(plan_id)['phase'], 'planned')
        host.launch_backup.assert_not_called()

    def test_quota_window_boundaries(self):
        from opena2a.ops.rootorc_handoff import quota_threshold

        for short, weekly, expected in ((89, 94, 'below'), (90, 94, 'threshold'),
                                        (89, 95, 'threshold'), (89, 100, 'exhausted')):
            rows = [replace(FIVE_HOURS, used_percent=short), replace(WEEKLY, used_percent=weekly)]
            self.assertEqual(quota_threshold(rows, CLAUDE.id, NOW), expected)
        within = replace(FIVE_HOURS, observed_at='2031-05-01T11:50:00Z')
        aged = replace(within, observed_at='2031-05-01T11:49:59Z')
        self.assertEqual(quota_threshold([within], CLAUDE.id, NOW), 'threshold')
        self.assertEqual(quota_threshold([aged], CLAUDE.id, NOW), 'stale')

    def test_capacity_counts_only_active_local_peers_and_excludes_exhaustion(self):
        from opena2a.ops.rootorc_handoff import backup_routes, select_route
        from opena2a.quota.forecast import load_quota_rules

        alt = replace(AGY, id='<agy-fallback>', agyw_profile='fixture-other')
        model = dict(agent='antigravity', model='gemini-4-neon', effort='high',
                     cli_model_id='gemini-4-neon-high', pool='gemini')
        routes = backup_routes([model], [AGY, alt], date(2031, 5, 1))
        route_a = next(route for route in routes if route['account'] == AGY.id)
        route_b = next(route for route in routes if route['account'] == alt.id)
        plan = {'id': 'root-plan', 'spec': {'runtime': 'fixture', 'routes': [route_a, route_b]}}
        peer = {'id': 'peer-plan', 'spec': {'runtime': 'fixture'}, 'expires_at': '2031-05-02T00:00:00Z',
                'phase': 'launched', 'revoked': False, 'route': route_a}
        cap = SimpleNamespace(tasks_remaining=None, quality='insufficient_samples')
        window = SimpleNamespace(status='ok', estimate=SimpleNamespace(period='5h'),
                                 prediction=SimpleNamespace(status='lasts_to_reset'))
        evidence = SimpleNamespace(capacity=cap, windows=[window], expected_periods=('5h',))

        with patch('opena2a.ops.rootorc_handoff._quota_evidence', return_value=(evidence, [])):
            def choose(peers, accounts=(AGY, alt)):
                return select_route(self.conn, plan, peers, [], accounts, load_quota_rules(), NOW)
            self.assertEqual(choose([peer]), route_b)
            for prior in (dict(peer, phase='taken_over'), dict(peer, revoked=True),
                          dict(peer, spec={'runtime': 'another-fixture'})):
                self.assertEqual(choose([prior]), route_a)
            self.assertEqual(choose([], (replace(AGY, paused_until=date(2031, 5, 2)), alt)), route_b)
            self.assertIsNone(choose([], (replace(AGY, paused_until=date(2031, 5, 2)),)))
            window.prediction.status = 'exhausts_before_reset'
            self.assertIsNone(choose([]))
        self.assertEqual(backup_routes([dict(model, status='forbidden')], [AGY], date(2031, 5, 1)), [])
        self.assertEqual(backup_routes([model], [replace(AGY, reserved_pools=('gemini',))], date(2031, 5, 1)), [])

    def test_launch_commands_use_provider_guards_and_pinned_native_retry(self):
        from opena2a.ops.operation_plan import PlanError
        from opena2a.ops.rootorc_handoff import RootorcHost, backup_title

        codex = Account('<codex-fixture>', 'codex', 'plus', 'fixture-codex', None, True)
        host = object.__new__(RootorcHost)
        host.account_path = self.root / 'accounts.toml'
        host.runner = Mock()
        host.reader = Mock()
        reader = host.reader.return_value
        reader.capabilities = {'agent.launch.surface.v1', 'agent.launch.replay.v1'}
        reader.local_accounts.return_value = {'codex': {'accounts': [], 'activeAccountId': None}}
        host.codex_profile = Mock(return_value=codex.source_key)
        host.target = Mock(return_value=('fixture-worktree', str(self.root)))
        spec = {'workspace': 'fixture-worktree', 'worktree': str(self.root), 'runtime': 'fixture-runtime',
                'handle': 'term_source'}
        cid = '0' * 32
        operation = '1920000000000-' + cid
        route = {'agent': 'codex', 'account': codex.id, 'profile': codex.source_key, 'pool': 'default',
                 'model': 'gpt-6.2-astra', 'cli_model': 'gpt-6.2-astra', 'effort': 'high'}
        agy = {'agent': 'antigravity', 'account': AGY.id, 'profile': AGY.agyw_profile, 'pool': 'gemini',
               'model': 'gemini-4-neon', 'cli_model': 'gemini-4-neon-xhigh', 'effort': 'xhigh'}
        versions = {'orca': '1.4.263', 'agy': '1.5.13', 'agyw': '0.3.0'}
        with (patch('opena2a.ops.rootorc_handoff.load_accounts', return_value=[codex, AGY]) as accounts,
              patch('opena2a.daemon.service._playbook_versions', return_value=versions) as tools):
            prepared = host.prepare_launch(spec, cid, route, operation)
            self.assertEqual(prepared[1][:2], ('agent', 'launch'))
            self.assertEqual(prepared[1][prepared[1].index('--retry-launch') + 1], operation)
            self.assertEqual(prepared[1][prepared[1].index('--effort') + 1], 'high')
            reader.query.side_effect = [{'outcome': {'kind': 'terminal', 'handle': 'term_new'},
                                         'operationId': operation}, {}]
            endpoint = SimpleNamespace(handle='term_new', path=str(self.root), workspace='fixture-worktree',
                                       incarnation='inc-new')
            host.endpoint = Mock(side_effect=[({'title': 'Codex'}, endpoint),
                                              ({'title': backup_title(cid)}, endpoint)])
            result = host.launch_backup(spec, cid, prepared)
            self.assertEqual(result, {'replacement': 'term_new', 'launch_incarnation': 'inc-new'})
            self.assertEqual(reader.query.call_args.args[:2], ('terminal', 'rename'))
            self.assertNotIn('send', [call.args[1] for call in reader.query.call_args_list])
            self.assertIn('opena2a agy-launch', host.prepare_launch(spec, cid, agy, operation)[1][-1])
            self.assertIn('P-agyw-launch', [call.args[0] for call in tools.call_args_list])
            accounts.return_value = [codex, replace(AGY, paused_until=date(2099, 1, 1))]
            with self.assertRaisesRegex(PlanError, 'backup_account_unavailable'):
                host.prepare_launch(spec, cid, agy, operation)
            host.codex_profile.return_value = 'fixture-other'
            with self.assertRaisesRegex(PlanError, 'backup_account_unavailable'):
                host.prepare_launch(spec, cid, route, operation)

    def test_launch_timeout_recovers_without_a_new_launch_id(self):
        from opena2a.ops.rootorc_handoff import _recover_launch, start_backup

        store = OperationPlans(self.root / 'plans', clock=lambda: NOW)
        route = {'agent': 'codex'}
        plan = store.create({'runtime': 'fixture-runtime', 'routes': [route]})
        host = Mock()
        host.operator.return_value = (('fixture', 'fixture', 'rootorc'), 'term_operator', 'inc', (3, 4))
        store.authorize(plan, host, pid=3)
        host.launch_backup.side_effect = [CommandError('timeout'), {'replacement': 'term_new'}]
        with self.assertRaisesRegex(CommandError, 'timeout'):
            start_backup(store, plan, host, route)
        operation = store.read(plan)['launch_operation']
        self.assertEqual(store.read(plan)['phase'], 'launch_pending')
        self.assertEqual(_recover_launch(store, plan, host)['phase'], 'launched')
        self.assertEqual([call.args[-1] for call in host.prepare_launch.call_args_list], [operation, operation])

    def test_poll_refreshes_accounts_and_handles_approval_and_lost_receipt(self):
        from opena2a.daemon.orca import RuntimeSnapshot, Session, _key
        from opena2a.daemon.service import private_lock
        from opena2a.daemon.events import event_view
        from opena2a.ops.rootorc_handoff import poll_backups
        from opena2a.ops.session_relocate import RelocateError
        from opena2a.quota.forecast import load_quota_rules
        from opena2a.timeutil import format_utc, utc_now

        identity = ['fixture-authority', 'fixture-profile', 'fixture-rootorc']
        runtime = 'fixture-runtime'
        cfg = RegistryConfig({'fixture': True}, 'local', runtime, b'x' * 32)
        scope = '1' * 64
        spec = {'runtime': runtime, 'registry': identity, 'handle': 'term_source', 'account': CLAUDE.id,
                'incarnation': 'inc-source', 'routes': [{'agent': 'antigravity'}]}
        owner = _key(cfg.secret, 'recipient', *identity)
        key = _key(cfg.secret, runtime, 'terminal', spec['handle'], spec['incarnation'])
        session = Session(key, 'claude', owner=owner, scope=scope, session_ref={'terminal_handle': spec['handle']})
        snapshot = RuntimeSnapshot('active', True, scope, (session,), registry_config=cfg,
                                   runtime_id=runtime, routing_ready=True)
        store = OperationPlans(self.root / 'rootorc-backup', clock=lambda: NOW)
        plan = store.create(spec)
        with (patch('opena2a.ops.rootorc_handoff.load_accounts', return_value=[CLAUDE]) as accounts,
              patch('opena2a.ops.rootorc_handoff.RootorcHost') as construct,
              patch('opena2a.ops.rootorc_handoff.catalog_routes', return_value=spec['routes']),
              patch('opena2a.ops.rootorc_handoff.select_route', return_value=spec['routes'][0]) as select):
            host = construct.return_value
            from opena2a.daemon.service import DaemonConfig
            host.config = DaemonConfig()
            host.operator.return_value = (tuple(identity), 'term_operator', 'inc', (3, 4))
            def poll(rows=(FIVE_HOURS,), at=NOW):
                return poll_backups(self.conn, root=self.root, snapshot=snapshot, rows=rows,
                                    quota_rules=load_quota_rules(), now=at, runner=Mock())
            def open_codes():
                return {row[0] for row in self.conn.execute('SELECT code FROM daemon_events WHERE closed_at IS NULL')}

            def review():
                return self.conn.execute("""
                    SELECT id, evidence, human_at FROM daemon_events
                    WHERE code = 'rootorc_backup_review' AND closed_at IS NULL
                """).fetchone()

            accounts.return_value = []
            poll()
            self.assertIn('claude_quota_stale', open_codes())
            accounts.return_value = [CLAUDE]
            poll()
            construct.assert_not_called()
            store.authorize(plan, host, pid=3)
            host.verify_claude.return_value = 'stale'
            poll()
            self.assertEqual(open_codes(), {'claude_quota_stale'})
            host.verify_claude.return_value = 'threshold'
            with private_lock(store.root / 'allocation.lock', blocking=False):
                poll()
            host.launch_backup.assert_not_called()
            host.verify_claude.side_effect = RelocateError('registry_unverified')
            poll()
            self.assertEqual(open_codes(), {'rootorc_backup_review'})
            first = review()
            self.assertEqual(first['evidence'], 'backup_needs_review:registry_unverified')
            self.assertEqual(event_view(self.conn, first['id'])['evidence'], first['evidence'])
            self.assertEqual(store.read(plan)['last_review'], {'code': 'registry_unverified', 'at': NOW})
            with self.conn:
                self.conn.execute('UPDATE daemon_events SET human_at = ? WHERE id = ?', (NOW, first['id']))
            plan_path = store.root / (plan + '.json')
            mtime = plan_path.stat().st_mtime_ns
            later = format_utc(utc_now(NOW) + timedelta(minutes=1))
            with patch('opena2a.ops.operation_plan.OperationPlans.save', side_effect=AssertionError('rewritten')):
                poll(at=later)
            self.assertEqual(plan_path.stat().st_mtime_ns, mtime)
            self.assertEqual(review()['id'], first['id'])

            next_day = format_utc(utc_now(NOW) + timedelta(days=1))
            with store.locked(plan) as current:
                current['expires_at'] = format_utc(utc_now(NOW) + timedelta(days=2))
                store.save(current)
            fresh = replace(FIVE_HOURS, observed_at=next_day, resets_at=format_utc(
                utc_now(next_day) + timedelta(hours=1)))
            poll(rows=(fresh,), at=next_day)
            self.assertEqual(store.read(plan)['last_review'], {'code': 'registry_unverified', 'at': next_day})
            self.assertEqual(review()['id'], first['id'])

            host.verify_claude.side_effect = CommandError('/fixture/private')
            poll(rows=(fresh,), at=next_day)
            self.assertEqual(review()['evidence'], 'backup_needs_review:command_error')
            self.assertEqual(store.read(plan)['last_review']['code'], 'command_error')

            host.verify_claude.side_effect = None
            select.return_value = None
            poll(rows=(fresh,), at=next_day)
            self.assertEqual(review()[:], (first['id'], 'backup_needs_review:no_eligible_route', NOW))
            self.assertEqual(store.read(plan)['last_review'], {'code': 'no_eligible_route', 'at': next_day})
            self.assertEqual(self.conn.execute("""
                SELECT count(*) FROM daemon_events WHERE code = 'rootorc_backup_review'
            """).fetchone()[0], 1)
            with patch('opena2a.ops.operation_plan.OperationPlans.save', side_effect=AssertionError('rewritten')):
                poll(rows=(fresh,), at=next_day)
            self.assertEqual(self.conn.execute("""
                SELECT count(*) FROM daemon_events WHERE code = 'rootorc_backup_threshold'
            """).fetchone()[0], 2)  # The earlier unapproved alert and the current verified threshold.
            select.return_value = spec['routes'][0]
            accounts.return_value = [CLAUDE, replace(AGY, paused_until=date(2099, 1, 1))]
            host.launch_backup.side_effect = CommandError('timeout')
            poll(rows=(fresh,), at=next_day)
            self.assertEqual(select.call_args.args[4], accounts.return_value)
            self.assertEqual(store.read(plan)['phase'], 'launch_pending')
            self.assertNotIn('last_review', store.read(plan))
            host.find_backup.return_value = None
            poll(rows=(replace(fresh, period='weekly', used_percent=WEEKLY.used_percent),), at=next_day)
            self.assertIn('rootorc_backup_review', open_codes())
            host.find_backup.return_value = {'replacement': 'term_backup', 'launch_incarnation': 'inc-backup'}
            host.ready_backup.return_value = SimpleNamespace(incarnation='inc-backup')
            poll(rows=(fresh,), at=next_day)
            self.assertEqual(open_codes(), {'rootorc_backup_ready'})
            self.assertEqual(store.read(plan)['backup_incarnation'], 'inc-backup')
            self.assertEqual(host.launch_backup.call_count, 1)
            ready = self.conn.execute("SELECT session_ref FROM daemon_events WHERE code = 'rootorc_backup_ready'").fetchone()[0]
            self.assertEqual(json.loads(ready), {'terminal_handle': spec['handle']})
            host.ready_backup.side_effect = CommandError('terminal_not_found')
            poll(rows=(fresh,), at=next_day)
            self.assertEqual(open_codes(), {'rootorc_backup_review'})
            store.authorize(plan, host, pid=3, revoke=True)
            poll(rows=(fresh,), at=next_day)
            self.assertEqual(open_codes(), set())

    def test_poll_matches_launched_backup_predecessor_from_observed_runtime(self):
        from opena2a.daemon.events import DetectionRules, detect_events
        from opena2a.daemon.orca import observe_runtime, recipients_for
        from opena2a.daemon.service import DaemonConfig
        from opena2a.ops.rootorc_handoff import poll_backups
        from opena2a.quota.collect import ActiveAccount
        from opena2a.quota.forecast import load_quota_rules
        from test_daemon_orca import SyntheticRuntime

        runtime = SyntheticRuntime()
        runtime.workers = []
        predecessor = runtime.terminals[0]
        directory = runtime.directory()
        identity = directory['agents'][0]['key']
        cfg = RegistryConfig({'fixture': True}, 'local', 'runtime-test', b'x' * 32)
        spec = {'runtime': cfg.runtime_id, 'registry': identity, 'handle': predecessor['handle'],
                'account': CLAUDE.id, 'incarnation': predecessor['incarnationId']}
        for agent, phase in (('codex', 'launched'), (None, 'handoff_ready')):
            with (self.subTest(agent=agent),
                  patch('opena2a.daemon.orca.resolve_orca', return_value='/test/orca-ide'),
                  patch('opena2a.daemon.orca.read_directory', return_value=directory),
                  patch('opena2a.ops.rootorc_handoff.load_accounts', return_value=[CLAUDE]),
                  patch('opena2a.ops.rootorc_handoff.RootorcHost') as construct):
                predecessor['agentIdentity'] = agent
                snapshot = observe_runtime(cfg, runner=runtime, now=NOW)
                source = [s for s in snapshot.sessions if s.session_ref.get('terminal_handle') == spec['handle']]
                self.assertEqual(len(source), 1)
                self.assertEqual(source[0].agent, agent)
                recipient = next(r for r in snapshot.recipients if r.mailbox == 'run:run-1')
                self.assertEqual(source[0].owner, recipient.key)

                root = self.root / str(agent)
                store = OperationPlans(root / 'rootorc-backup', clock=lambda: NOW)
                plan = store.create(spec)
                host = construct.return_value
                host.config = DaemonConfig()
                host.operator.return_value = (tuple(identity), 'term_operator', 'inc', (3, 4))
                host.ready_backup.return_value = SimpleNamespace(incarnation='inc-backup')
                store.authorize(plan, host, pid=3)
                with store.locked(plan) as record:
                    record.update(phase='launched', replacement='term_backup', launch_incarnation='inc-backup',
                                  route={'agent': 'antigravity'})
                    store.save(record)
                poll_backups(self.conn, root=root, snapshot=snapshot, rows=[FIVE_HOURS],
                             quota_rules=load_quota_rules(), now=NOW, runner=Mock())
                result = store.read(plan)
                self.assertEqual(result['phase'], phase)
                self.assertEqual(result.get('backup_incarnation'), 'inc-backup' if agent is None else None)
                events = detect_events(self.conn, snapshot, (), now=NOW, rules=DetectionRules())
                self.assertEqual([event.code for event in events], ['rootorc_backup_ready'] if agent is None else [])
                if agent is None:
                    self.assertEqual(recipients_for(events[0], snapshot, active_accounts={}), (recipient,))
                    account_event = SimpleNamespace(scope='account', agent='claude', account=CLAUDE.id, pool='default')
                    active = {'claude': ActiveAccount(CLAUDE.id, NOW, 'known')}
                    self.assertEqual(recipients_for(account_event, snapshot, active_accounts=active), ())

    def test_backup_status_reads_only_approved_receipt_review_and_open_scoped_codes(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from opena2a.__main__ import main
        from opena2a.daemon.events import DetectionRules, _close, _open, detect_events
        from opena2a.daemon.orca import RuntimeSnapshot, Session, _key
        from opena2a.daemon.service import _service_secret
        from opena2a.paths import data_dir

        root = data_dir()
        root.mkdir(mode=0o700)
        store = OperationPlans(root / 'rootorc-backup', clock=lambda: NOW)
        spec = {'runtime': 'fixture-runtime', 'handle': 'term_private', 'incarnation': 'fixture-inc',
                'account': CLAUDE.id, 'worktree': '/fixture/private', 'run': 'run-fixture'}
        plan = store.create(spec)

        def status():
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(main(['rootorc', 'backup', '--status', plan]), 0)
            line, = out.getvalue().splitlines()
            for value in (spec['account'], spec['handle'], spec['worktree']):
                self.assertNotIn(value, line)
            return json.loads(line)

        self.assertEqual(status(), dict(code='planned', plan_id=plan, revoked=False, approved=False,
                                        approved_routes=None, last_review=None, open_events=[],
                                        daemon_code_stale=False))
        self.assertFalse((root / 'opena2a.sqlite').exists())
        self.assertFalse((root / 'daemon-key').exists())
        host = Mock()
        host.operator.return_value = (('fixture', 'fixture', 'rootorc'), spec['handle'], 'fixture-inc', (3, 4))
        store.authorize(plan, host, pid=3)
        last_review = {'code': 'registry_unverified', 'at': NOW}
        with store.locked(plan) as record:
            record['last_review'] = last_review
            store.save(record)
        (root / 'daemon-health.json').write_text(json.dumps(dict(
            mode='continuous', last_iteration_at='2020-01-01T00:00:00Z', degraded=['daemon_code_stale'])), encoding='utf-8')
        secret = _service_secret(root)
        runtime = _key(secret, spec['runtime'], 'runtime')
        terminal = _key(secret, spec['runtime'], 'terminal', spec['handle'], spec['incarnation'])
        dispatch = 'dispatch-fixture'
        session_key = _key(secret, spec['runtime'], 'dispatch', spec['run'], dispatch, spec['incarnation'])
        wrong_key = _key(secret, spec['runtime'], 'dispatch', spec['run'], dispatch, 'old-inc')
        with closing(open_db(root / 'opena2a.sqlite')) as conn:
            sessions = tuple(Session(key, 'claude', scope=runtime, session_ref={
                'terminal_handle': spec['handle'], 'dispatch_id': dispatch,
            }) for key in (session_key, wrong_key))
            detect_events(conn, RuntimeSnapshot('active', True, runtime, sessions), (), now=NOW,
                          rules=DetectionRules())
            with conn:
                _open(conn, 'rootorc_backup_review', 'session', terminal, 'backup_needs_review', NOW)
                _open(conn, 'claude_quota_stale', 'session', session_key, 'claude_quota_unusable', NOW)
                _open(conn, 'rootorc_backup_threshold', 'session', wrong_key, 'claude_threshold', NOW)
                _open(conn, 'rootorc_backup_ready', 'session', terminal, 'backup_handoff_ready', NOW)
                _close(conn, 'session', terminal, 'rootorc_backup_ready', NOW, 'backup_state_changed')
                _open(conn, 'quota_limit', 'session', terminal, 'terminal_marker', NOW)
        self.assertEqual(status(), dict(code='planned', plan_id=plan, revoked=False, approved=True,
                                        approved_routes=None, last_review=last_review, daemon_code_stale=True,
                                        open_events=['claude_quota_stale', 'rootorc_backup_review']))

    def test_backup_cli_revokes_and_replaces_an_unapproved_plan(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from opena2a.cli_rootorc import main
        from opena2a.store import open_db_readonly

        host = Mock()
        host.prepare_backup.return_value = {'runtime': 'fixture-runtime',
                                           'registry': ['fixture', 'fixture', 'rootorc']}
        host.operator.return_value = (('fixture', 'fixture', 'rootorc'), 'term_operator', 'inc', (3, 4))
        route = dict(agent='codex', model='gpt-6.2-astra', effort='xhigh', account='<codex-fixture>')
        with (patch('opena2a.cli_rootorc.RootorcHost', return_value=host),
              patch('opena2a.cli_rootorc.load_accounts', return_value=[CLAUDE]),
              patch('opena2a.cli_rootorc.catalog_routes', return_value=[route]),
              patch('opena2a.cli_rootorc.open_db_readonly', side_effect=lambda: open_db_readonly(self.root / 'fixture.sqlite'))):
            def invoke(*args):
                with redirect_stdout(StringIO()) as output:
                    code = main(['backup', *args])
                return code, json.loads(output.getvalue())
            code, planned = invoke('--terminal', 'term_source')
            self.assertEqual(code, 0)
            self.assertEqual(planned['handoff_command'],
                             f"opena2a rootorc handoff --plan-id {planned['plan_id']} --file <private-file>")
            self.assertEqual(invoke('--terminal', 'term_source')[1]['code'], 'backup_plan_exists')
            self.assertEqual(invoke('--revoke', planned['plan_id'])[0], 0)
            self.assertEqual(invoke('--confirm', planned['plan_id'])[1]['code'], 'approval_revoked')
            self.assertNotEqual(invoke('--terminal', 'term_source')[1]['plan_id'], planned['plan_id'])
            host.launch_backup.assert_not_called()

    def test_wake_backup_rechecks_agy_composer_before_requesting_submission(self):
        from opena2a.ops.rootorc_handoff import RootorcHost
        from test_agy_switch import AGY_STATUS_FOOTER, composer_screen

        host = object.__new__(RootorcHost)
        host.reader = Mock()
        host.registry_identity = Mock(return_value=None)
        reader = host.reader.return_value
        reader.capabilities = {'terminal.prompt-delivery.v1'}
        endpoint = SimpleNamespace(handle='term_backup', incarnation='fixture-inc', path=str(self.root),
                                   workspace='fixture-worktree', agent='antigravity', waiting=False,
                                   last_output_at=NOW)
        row = {'tabId': 'fixture-tab', 'leafId': 'fixture-leaf'}
        host._backup_endpoint = Mock(return_value=(row, endpoint))
        host._backup_process = Mock()
        record = {'spec': {'runtime': 'fixture-runtime'}, 'route': {'agent': 'antigravity'},
                  'id': '0' * 32, 'backup_incarnation': endpoint.incarnation}
        agent_view = {'truncated': False, 'agents': [dict(
            kind='terminal', worktreeId=endpoint.workspace, paneKey='fixture-tab:fixture-leaf', state='done',
        )]}

        def screen(prompt):
            return {'terminal': composer_screen(endpoint, prompt, prefix=('fixture output',) * 76,
                                                suffix=(AGY_STATUS_FOOTER,))}

        empty, draft = screen('>'), screen('> fixture draft')
        runs = {'runs': [], 'nextCursor': None}
        receipt = {'send': {'accepted': True, 'prompt': {
            'provider': 'native', 'processIncarnation': endpoint.incarnation,
        }}}
        approve = Mock()
        reader.query.side_effect = [agent_view, empty, runs, agent_view, draft]
        with self.assertRaisesRegex(PlanError, 'backup_prompt_unready'):
            host.wake_backup(record, approve=approve)
        approve.assert_not_called()
        self.assertEqual(reader.query.call_count, 5)
        self.assertEqual(reader.query.call_args_list[-1],
                         call('terminal', 'read', '--terminal', endpoint.handle, '--screen', '--limit', '80'))

        reader.query.side_effect = [agent_view, empty, runs, agent_view, empty, receipt]
        self.assertEqual(host.wake_backup(record, approve=approve), 'submitted')
        approve.assert_called_once_with()
        send = reader.query.call_args.args
        self.assertEqual(send[:4], ('terminal', 'send', '--terminal', endpoint.handle))
        self.assertEqual(send[6:10], ('--enter', '--wait-submit', '1', '--retry-request'))

    def test_prepare_and_verify_use_current_registry_worktree_and_no_restart_args(self):
        from opena2a.ops.operation_plan import PlanError
        from opena2a.ops.rootorc_handoff import RootorcHost

        host = object.__new__(RootorcHost)
        host.reader = Mock()
        host.system_claude = Mock(return_value=True)
        reader = host.reader.return_value
        reader.runtime_id = 'fixture-runtime'
        endpoint = SimpleNamespace(path=str(self.root), workspace='fixture-worktree', incarnation='fixture-inc')
        host.endpoint = Mock(return_value=({}, endpoint))
        host.claude = Mock(return_value=SimpleNamespace(process=SimpleNamespace(key=(2, 3)),
                                                      config=self.root, session='fixture-session'))
        identity = ['fixture-authority', 'fixture-profile', 'fixture-rootorc']
        host.registry_identity = Mock(return_value=identity)
        host.target = Mock(return_value=(endpoint.workspace, endpoint.path))
        reader.query.return_value = {'run': {'id': 'run-fixture', 'coordinator_handle': 'term_src',
                                             'consumer_generation': 1}}
        spec = host.prepare_backup('term_src', CLAUDE, [])
        self.assertEqual(spec['registry'], identity)
        host.registry_identity.assert_called_with(reader, endpoint, run='run-fixture')
        self.assertFalse(host.claude.call_args.kwargs['check_restart'])
        host.registry_identity.return_value = None
        for directory, reason in ((None, 'directory_unconfigured'), ({}, 'record_missing')):
            host.config = SimpleNamespace(directory=directory)
            with self.assertRaisesRegex(PlanError, '^registry_unverified$') as caught:
                host.prepare_backup('term_src', CLAUDE, [])
            self.assertEqual(caught.exception.reason, reason)
        host.registry_identity.return_value = identity
        with patch('opena2a.ops.rootorc_handoff._system_quota', return_value='threshold') as quota:
            self.assertEqual(host.verify_claude(spec, [CLAUDE], NOW, 10), 'threshold')
            endpoint.workspace = 'other-worktree'
            with self.assertRaisesRegex(PlanError, 'plan_changed'):
                host.verify_claude(spec, [CLAUDE], NOW, 10)
            endpoint.workspace = spec['workspace']
            host.registry_identity.return_value = ['other', 'other', 'other']
            with self.assertRaisesRegex(PlanError, 'plan_changed'):
                host.verify_claude(spec, [CLAUDE], NOW, 10)
            quota.assert_called_once()

    def test_backup_cli_reports_fixed_domain_codes(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from opena2a.cli_rootorc import main
        from opena2a.daemon.service import DaemonError
        from opena2a.ops.playbooks import PlaybookError
        from opena2a.ops.session_relocate import RelocateError
        from opena2a.sessions.relocation import RelocationError
        from opena2a.store import StoreError

        for error, expected in (
            (RelocationError('session_unverified'), 'session_unverified'),
            (RelocateError('claude_config_unverified'), 'claude_config_unverified'),
            (PlaybookError('playbook_index_invalid'), 'playbook_index_invalid'),
            (DaemonError('config_invalid'), 'config_invalid'),
            (StoreError('schema_newer'), 'schema_newer'),
            (ValueError('unclassified detail'), 'backup_unavailable'),
        ):
            with (self.subTest(error=type(error)), patch('opena2a.cli_rootorc.RootorcHost', side_effect=error),
                  redirect_stdout(StringIO()) as out):
                self.assertEqual(main(['backup', '--terminal', 'term_source']), 2)
                self.assertEqual(json.loads(out.getvalue()), {'code': expected})

    def test_run_cycle_routes_stale_evidence_without_launch_or_input(self):
        from opena2a.daemon.orca import Recipient, RuntimeSnapshot, Session, _key
        from opena2a.daemon.service import DaemonRules, run_cycle
        from opena2a.quota.forecast import load_quota_rules
        from test_daemon_delivery import Transport

        key = ['fixture-authority', 'fixture-profile', 'fixture-rootorc']
        cfg = RegistryConfig({'fixture': True}, 'local', 'fixture-runtime', b'x' * 32)
        owner = _key(cfg.secret, 'recipient', *key)
        sid = _key(cfg.secret, cfg.runtime_id, 'terminal', 'term_fixture', 'inc-fixture')
        recipient = Recipient(owner, tuple(key), 'run:run-fixture')
        session = Session(sid, 'claude', scope='1' * 64, owner=owner, session_ref={'terminal_handle': 'term_fixture'})
        snapshot = RuntimeSnapshot('active', True, '1' * 64, (session,), recipients=(recipient,),
                                   registry_config=cfg, runtime_id=cfg.runtime_id, routing_ready=True)
        store = OperationPlans(self.root / 'rootorc-backup', clock=lambda: NOW)
        store.create({'registry': key, 'runtime': cfg.runtime_id, 'handle': 'term_fixture',
                      'incarnation': 'inc-fixture', 'account': CLAUDE.id})
        transport = Transport()
        runner = Mock()
        with (patch('opena2a.daemon.service.observe_runtime', return_value=snapshot),
              patch('opena2a.daemon.service.latest_quota', return_value=[]),
              patch('opena2a.ops.rootorc_handoff.load_accounts', return_value=[])):
            outcome = run_cycle(self.conn, root=self.root, registry=cfg, accounts=[], rules=DaemonRules(),
                                quota_rules=load_quota_rules(), now=NOW, runner=runner, transport=transport)
        self.assertIn('mail_accepted', outcome.delivery)
        self.assertEqual(self.conn.execute('SELECT code, evidence FROM daemon_events').fetchone()[:],
                         ('claude_quota_stale', 'claude_quota_unattributed'))
        runner.assert_not_called()
