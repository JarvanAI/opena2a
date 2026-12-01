import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from opena2a import runner
from opena2a.quota.collect import ActiveAccount, orca_command


NOW = '2026-09-09T12:00:00Z'


class ResolveTests(unittest.TestCase):
    def test_missing_home_does_not_break_orca_discovery(self):
        with (patch.dict('os.environ', {}, clear=True),
              patch('pathlib.Path.home', side_effect=RuntimeError('Could not determine home directory.')),
              patch('shutil.which', return_value=None)):
            self.assertIsNone(runner.resolve_orca())

    def test_resolves_orca_ide_in_user_install_without_login_path(self):
        with TemporaryDirectory() as home, patch.dict('os.environ', {'PATH': ''}, clear=True):
            target = Path(home) / '.config/orca/cli/bin/orca-ide'
            target.parent.mkdir(parents=True)
            target.touch(mode=0o700)
            with patch('pathlib.Path.home', return_value=Path(home)):
                self.assertEqual(getattr(runner, 'resolve_orca', lambda: None)(), str(target))
                self.assertEqual(orca_command(), [str(target), 'account', 'list', '--json'])

    def test_override_is_authoritative_and_linux_never_uses_gnome_orca(self):
        with patch('sys.platform', 'linux'):
            for override in ('orca', '/usr/bin/orca', 'does-not-exist'):
                with (
                    self.subTest(override=override),
                    patch.dict('os.environ', {'ORCA_CLI_COMMAND': override}),
                    patch('shutil.which', side_effect=
                          {'orca-ide': '/test/orca-ide', '/usr/bin/orca': '/usr/bin/orca'}.get),
                ):
                    self.assertIsNone(orca_command())


def terminal(label, agent='codex', home='default'):
    return {'handle': f'term_{label}', 'incarnationId': f'process-{label}',
            'worktreeId': f'workspace-{label}', 'worktreePath': f'/fiction/{label}',
            'ptyId': f'pty-{label}', 'connected': True, 'writable': True, 'orphaned': False,
            'agentIdentity': agent, 'accountHomeMode': home, 'agentWait': None, 'lastOutputAt': NOW}


class SyntheticRuntime:
    def __init__(self):
        self.calls = []
        self.terminals = [terminal('owner-1'), terminal('owner-2'), terminal('worker', 'antigravity', 'isolated')]
        self.workers = [{
            'dispatchId': 'dispatch-test', 'taskId': 'task-test', 'runId': 'run-1',
            'terminalState': 'active', 'dispatchStatus': 'dispatched',
            'resource': {'terminalHandle': 'term_worker', 'endpointIncarnation': 'process-worker'},
            'projection': {'liveness': {'verdict': 'live'}},
        }]
        self.partial = False
        self.replaced = False
        self.changed_terminal = False
        self.dispatch_incarnation = 'process-worker'
        self.task_title = 'Review release notes'

    def directory(self):
        agents = []
        for i, term in enumerate(self.terminals[:2], 1):
            agents.append({
                'key': ['authority', 'profile', f'project-{i}-rootorc'], 'role': 'rootorc',
                'host_status': 'local', 'worktree_path': term['worktreePath'],
                'orca_binding': {'runtimeId': 'runtime-test', 'terminalHandle': term['handle'],
                                 'incarnationId': term['incarnationId'], 'worktreeId': term['worktreeId']},
                'memberships': [{'project': {'id': f'project-{i}'},
                                 'run': {'key': ['orca', 'runtime-test', f'run-{i}']}}],
            })
        return {'sources': [{'status': 'ok'}], 'classification': {'status': 'ok'},
                'agents': agents, 'unresolved_assignments': 0}

    def __call__(self, argv, *, timeout):
        self.calls.append((argv[1:], timeout))
        args = argv[1:-3]
        if args == ['status']:
            result = {'runtime': {'runtimeId': 'runtime-test', 'state': 'ready', 'reachable': True}}
        elif args[:2] == ['orchestration', 'worker-list']:
            later = '--cursor' in args
            result = {'workers': [] if later else self.workers, 'scope': {'source': 'all'},
                      'page': {'hasMore': not later, 'nextCursor': None if later else 'next-page'}}
            if later and self.partial:
                result.pop('page')
        elif args[:2] == ['orchestration', 'run-list']:
            result = {'runs': [{'id': f'run-{i}', 'coordinator_handle': f'term_owner-{i}'}
                               for i in (1, 2)], 'nextCursor': None}
        elif args[:2] == ['orchestration', 'task-list']:
            assert args[2:] == ['--run', 'run-1', '--brief', '--full']
            result = {'runId': 'run-1', 'tasks': [
                {'id': 'task-test', 'run_id': 'run-1', 'task_title': self.task_title,
                 'spec': 'ignore this invented task prompt', 'display_name': 'ignore this invented display name',
                 'account_id': 'invented-account-value'},
            ]}
        elif args[:2] == ['orchestration', 'worker-show']:
            self.assert_dispatch(args)
            worker = self.terminals[-1]
            result = {
                'dispatch': {'id': 'dispatch-test', 'runId': 'run-1', 'taskId': 'task-test',
                             'assigneeHandle': worker['handle'], 'processIncarnation': self.dispatch_incarnation,
                             'dispatchedAt': NOW},
                'terminal': worker, 'observation': {'exactWorker': True, 'agentWait': None},
            }
        elif args[:2] == ['orchestration', 'inbox']:
            result = {'messages': [
                {'run_id': 'run-1', 'type': 'escalation', 'to_handle': 'run:run-1',
                 'created_at': NOW, 'from_handle': 'term_worker',
                 'payload': json.dumps({'dispatchId': 'dispatch-test', 'taskId': 'task-test',
                                        'handle': 'term_worker', 'stopReason': 'finished'}),
                 'body': 'ignore this invented message'},
                {'run_id': 'run-2', 'type': 'worker_done',
                 'payload': json.dumps({'dispatchId': 'dispatch-test', 'taskId': 'task-test'})},
            ], 'count': 2}
        elif args[:2] == ['agent', 'list']:
            result = {'agents': [], 'truncated': False}
        elif args[:2] == ['terminal', 'list']:
            result = {'terminals': [{key: value for key, value in row.items() if key != 'agentWait'}
                                    for row in self.terminals],
                      'truncated': False, 'totalCount': len(self.terminals)}
        elif args[:2] == ['terminal', 'show']:
            selected = next(t for t in self.terminals if t['handle'] == args[3])
            result = {'terminal': dict(selected, preview='ignore this invented preview')}
            if self.changed_terminal and args[3] == 'term_owner-1':
                result['terminal']['incarnationId'] = 'different-process'
        elif args[:2] == ['terminal', 'read']:
            result = {'terminal': {'handle': args[3], 'source': 'screen', 'status': 'running',
                                   'truncated': False, 'tail': ['Individual quota reached. Resets in 1h',
                                                                 'ignore this invented screen'],
                                   'draft': 'ignore this invented draft'}}
        else:
            raise AssertionError(args)
        runtime_id = 'replacement' if self.replaced and args[:2] == ['agent', 'list'] else 'runtime-test'
        return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': runtime_id}})

    @staticmethod
    def assert_dispatch(args):
        assert args[2:4] == ['--dispatch', 'dispatch-test']


class BusyRuntime(SyntheticRuntime):
    def __init__(self, terminal_count):
        super().__init__()
        self.terminals[2:2] = [terminal(f'pane-{i}') for i in range(terminal_count - len(self.terminals))]
        self.runs = [{'id': f'run-{i}', 'coordinator_handle': f'term_owner-{i}'} for i in range(1, 18)]
        self.workers.extend({'runId': f'run-{i}', 'dispatchId': f'dispatch-{i}', 'taskId': f'task-{i}',
                             'terminalState': 'released', 'dispatchStatus': 'failed'}
                            for i in range(2, 9))
        self.elapsed = 0

    def __call__(self, argv, *, timeout):
        args = argv[1:-3]
        self.elapsed += min(0.3, timeout)
        if timeout < 0.3:
            self.calls.append((argv[1:], timeout))
            raise runner.CommandError('timeout')
        if args[:2] == ['orchestration', 'run-list']:
            result = {'runs': self.runs, 'nextCursor': None}
        elif args[:2] == ['orchestration', 'worker-list']:
            run = args[args.index('--run') + 1] if '--run' in args else None
            run_id = run or 'run-1'
            result = {'workers': [worker for worker in self.workers if worker['runId'] == run_id],
                      'scope': {'source': 'flag' if run else 'bound', 'run': run_id},
                      'page': {'hasMore': False, 'nextCursor': None}}
        else:
            return super().__call__(argv, timeout=timeout)
        self.calls.append((argv[1:], timeout))
        return json.dumps({'ok': True, 'result': result, '_meta': {'runtimeId': 'runtime-test'}})


class WorkerInventoryTests(unittest.TestCase):
    @staticmethod
    def page(source, run, workers=(), *, next_cursor=None):
        return {'scope': {'source': source, 'run': run}, 'workers': list(workers),
                'page': {'hasMore': next_cursor is not None, 'nextCursor': next_cursor}}

    def test_scoped_worker_list_paginates_all_runs_and_deduplicates_dispatches(self):
        from opena2a.daemon.orca import _paged_workers

        first = {'runId': 'run-1', 'dispatchId': 'dispatch-1'}
        second = {'runId': 'run-1', 'dispatchId': 'dispatch-2'}
        other = {'runId': 'run-2', 'dispatchId': 'dispatch-3'}
        worker_list = ('orchestration', 'worker-list', '--limit', '100', '--full')
        run_list = ('orchestration', 'run-list', '--limit', '100', '--full')
        for source in ('bound', 'flag'):
            with self.subTest(source=source):
                reader = SimpleNamespace(query=Mock(side_effect=[
                    self.page(source, 'run-1', [first]),
                    {'runs': [{'id': 'run-1'}], 'nextCursor': 'more-runs'},
                    {'runs': [{'id': 'run-2'}], 'nextCursor': None},
                    self.page('flag', 'run-1', [first], next_cursor='more-workers'),
                    self.page('flag', 'run-1', [first, second]),
                    self.page('flag', 'run-2', [other]),
                ]))
                codes = set()
                self.assertEqual(_paged_workers(reader, None, codes), [first, second, other])
                self.assertEqual(codes, set())
                self.assertEqual(reader.query.call_args_list, [
                    call(*worker_list), call(*run_list), call(*run_list, '--cursor', 'more-runs'),
                    call(*worker_list, '--run', 'run-1'),
                    call(*worker_list, '--run', 'run-1', '--cursor', 'more-workers'),
                    call(*worker_list, '--run', 'run-2'),
                ])

    def test_scoped_worker_list_rejects_a_missing_or_mis_scoped_run(self):
        from opena2a.daemon.orca import _paged_workers

        first = {'runId': 'run-1', 'dispatchId': 'dispatch-1'}
        for response, code in ((runner.CommandError('timeout'), 'timeout'),
                               (self.page('flag', 'run-1', [first]), 'orca_worker_scope'),
                               (self.page('flag', 'run-2', [first]), 'orca_worker_incomplete')):
            with self.subTest(code=code):
                reader = SimpleNamespace(query=Mock(side_effect=[
                    self.page('bound', 'run-1', [first]),
                    {'runs': [{'id': 'run-1'}, {'id': 'run-2'}], 'nextCursor': None},
                    self.page('flag', 'run-1', [first]), response,
                ]))
                with self.assertRaisesRegex(runner.CommandError, f'^{code}$'):
                    _paged_workers(reader, None, set())


class ObservationTests(unittest.TestCase):
    def observe(self, runtime, *, static=None):
        from opena2a.daemon import orca
        with (
            patch.object(orca, 'resolve_orca', return_value='/test/orca-ide'),
            patch.object(orca, 'read_directory', return_value=runtime.directory()),
        ):
            config = orca.RegistryConfig({} if static is None else None, 'local', 'runtime-test', b'x' * 32, static or ())
            return orca.observe_runtime(config, runner=runtime, now=NOW)

    def test_observation_uses_non_consuming_mail_and_exact_local_dispatch(self):
        runtime = SyntheticRuntime()
        snap = self.observe(runtime)
        self.assertTrue(snap.complete)
        self.assertEqual(snap.activity, 'active')
        self.assertEqual(len(snap.sessions), 3)
        worker = next(s for s in snap.sessions if s.agent == 'antigravity')
        self.assertEqual([s for s in snap.sessions if s.dispatched], [worker])
        self.assertEqual(worker.stop_reason, 'finished')
        self.assertFalse(worker.done)
        self.assertEqual(worker.markers, ('agy_quota_limit',))
        self.assertEqual(worker.session_ref, {'dispatch_id': 'dispatch-test', 'task_id': 'task-test',
                                              'task_title': 'Review release notes', 'terminal_handle': 'term_worker'})
        for value in ('ignore this', 'term_worker', 'process-worker', 'dispatch-test', '/fiction'):
            self.assertNotIn(value, repr(snap))
        self.assertTrue(any('--cursor' in argv for argv, _ in runtime.calls))
        self.assertTrue(any('inbox' in argv for argv, _ in runtime.calls))
        self.assertFalse(any('check' in argv or 'send' in argv for argv, _ in runtime.calls))
        self.assertTrue(all(timeout <= 5 for _, timeout in runtime.calls))

    def test_busy_runtime_completes_census_within_budget(self):
        from opena2a.daemon import orca

        for terminal_count in (60, 80):
            with self.subTest(terminal_count=terminal_count):
                runtime = BusyRuntime(terminal_count)
                with patch.object(orca, 'time', SimpleNamespace(monotonic=lambda: runtime.elapsed)):
                    snapshot = self.observe(runtime)
                self.assertTrue(snapshot.routing_ready, (snapshot.codes, len(runtime.calls), runtime.elapsed))
                self.assertTrue(snapshot.complete)
                self.assertLess(runtime.elapsed, orca._BUDGET)
                self.assertEqual(len(snapshot.sessions), terminal_count)
                self.assertEqual(len(snapshot.recipients), 2)
                self.assertTrue(all(target.endpoint.waiting is False for target in snapshot.recipients))

    def test_terminal_show_rejects_changed_coordinator_incarnation(self):
        runtime = SyntheticRuntime()
        runtime.changed_terminal = True
        snapshot = self.observe(runtime)
        self.assertIn('orca_endpoint_changed', snapshot.codes)
        self.assertFalse(snapshot.routing_ready)
        self.assertEqual(snapshot.recipients, ())

    def test_timeout_leaves_census_unroutable(self):
        class FinalFenceTimeout(SyntheticRuntime):
            def __call__(self, argv, *, timeout):
                if argv[1] == 'status' and self.calls:
                    raise runner.CommandError('timeout')
                return super().__call__(argv, timeout=timeout)

        snapshot = self.observe(FinalFenceTimeout())
        self.assertIn('orca_timeout', snapshot.codes)
        self.assertFalse(snapshot.routing_ready)
        self.assertEqual(snapshot.recipients, ())

    def test_agy_banner_is_not_progress(self):
        class StartingRuntime(SyntheticRuntime):
            def __call__(self, argv, *, timeout):
                payload = json.loads(super().__call__(argv, timeout=timeout))
                result = payload['result']
                if argv[1:3] == ['orchestration', 'inbox']:
                    result.update(messages=[], count=0)
                elif argv[1:3] == ['terminal', 'read']:
                    result['terminal']['tail'] = self.lines
                return json.dumps(payload)

        runtime = StartingRuntime()
        runtime.workers[0]['projection']['stage'] = {'activity': 'start_unknown'}
        output_at = '2031-05-01T12:01:00Z'
        runtime.terminals[-1]['lastOutputAt'] = output_at
        banner = ['│ Introducing the new model │', 'Press esc to dismiss', '›']
        for lines, expected in ((banner, None), (banner + ['Reading files'], output_at)):
            with self.subTest(lines=lines):
                runtime.lines = lines
                worker = next(s for s in self.observe(runtime).sessions if s.agent == 'antigravity')
                self.assertTrue(worker.screen_known)
                self.assertEqual(worker.last_progress_at, expected)

    def test_partial_or_replaced_runtime_cannot_prove_absence_or_route(self):
        from opena2a.daemon.orca import recipients_for
        for fault in ('partial', 'replaced'):
            with self.subTest(fault=fault):
                runtime = SyntheticRuntime()
                setattr(runtime, fault, True)
                snap = self.observe(runtime)
                self.assertFalse(snap.complete)
                self.assertFalse(snap.routing_ready)
                self.assertNotEqual(snap.activity, 'inactive')
                for session in snap.sessions:
                    event = SimpleNamespace(scope='session', scope_key=session.key)
                    self.assertEqual(recipients_for(event, snap, active_accounts={}), ())

    def test_terminal_and_dispatch_use_distinct_incarnation_identifiers(self):
        runtime = SyntheticRuntime()
        runtime.dispatch_incarnation = 'legacy:fixture:/fiction/path:process-worker'
        runtime.workers[0]['resource']['endpointIncarnation'] = runtime.dispatch_incarnation
        snapshot = self.observe(runtime)
        self.assertTrue(snapshot.complete)
        self.assertEqual(next(s for s in snapshot.sessions if s.agent == 'antigravity').stop_reason, 'finished')
        self.assertNotIn(runtime.dispatch_incarnation, repr(snapshot))

    def test_runtime_distinguishes_empty_live_and_unknown(self):
        runtime = SyntheticRuntime()
        runtime.terminals, runtime.workers = [], []
        self.assertEqual(self.observe(runtime).activity, 'inactive')
        runtime.terminals.append(terminal('owner-1'))
        self.assertEqual(self.observe(runtime).activity, 'active')
        runtime.terminals.clear()
        runtime.partial = True
        self.assertEqual(self.observe(runtime).activity, 'unknown')

    def test_agentless_terminals_require_registry_ownership_to_emit_a_session(self):
        runtime = SyntheticRuntime()
        runtime.terminals = [terminal(label, None, None) for label in ('owner-1', 'owner-2', 'shell')]
        runtime.workers = []
        directory = runtime.directory()
        directory['agents'] = directory['agents'][:1]
        with patch.object(runtime, 'directory', return_value=directory):
            snapshot = self.observe(runtime)
        self.assertTrue(snapshot.complete)
        self.assertTrue(snapshot.routing_ready)
        self.assertEqual(snapshot.activity, 'inactive')
        self.assertEqual(snapshot.codes, ())
        self.assertEqual(len(snapshot.sessions), 1)
        session, = snapshot.sessions
        recipient, = snapshot.recipients
        self.assertEqual(session.session_ref, {'terminal_handle': 'term_owner-1'})
        self.assertEqual(session.owner, recipient.key)
        self.assertIsNone(session.agent)
        self.assertFalse(session.dispatched)

        static = self.observe(runtime, static=(('first-rootorc', 'run:run-1'),))
        self.assertTrue(static.routing_ready)
        self.assertEqual(static.sessions, ())
        self.assertEqual(static.activity, 'inactive')

    def test_registry_outage_does_not_report_agentless_coordinator_missing(self):
        from contextlib import closing

        from opena2a.daemon.events import DetectionRules, detect_events
        from opena2a.store import open_db

        runtime = SyntheticRuntime()
        runtime.terminals[0]['agentIdentity'] = None
        runtime.workers = []
        observed = self.observe(runtime)
        with patch.object(runtime, 'directory', return_value=None):
            unavailable = self.observe(runtime)
        self.assertTrue(unavailable.complete)
        self.assertIn('registry_unavailable', unavailable.codes)
        with TemporaryDirectory() as root, closing(open_db(Path(root) / 'fixture.sqlite')) as conn:
            for snapshot, now in ((observed, NOW), (unavailable, '2026-09-09T12:01:00Z'),
                                  (unavailable, '2026-09-09T12:02:00Z')):
                self.assertEqual(detect_events(conn, snapshot, (), now=now, rules=DetectionRules()), [])

    def test_account_fanout_uses_verified_p2_active_identity(self):
        from opena2a.daemon.orca import recipients_for
        runtime = SyntheticRuntime()
        event = SimpleNamespace(scope='account', account='<codex-a>', agent='codex', pool='default')
        active = {'codex': ActiveAccount('<codex-a>', NOW, 'known')}
        self.assertEqual(len(recipients_for(event, self.observe(runtime), active_accounts=active)), 2)
        stale = {'codex': ActiveAccount('<codex-a>', NOW, 'stale')}
        self.assertEqual(recipients_for(event, self.observe(runtime), active_accounts=stale), ())
        runtime.terminals[0].pop('accountHomeMode')
        self.assertEqual(len(recipients_for(event, self.observe(runtime), active_accounts=active)), 1)

    def test_isolated_agyw_alert_routes_only_to_its_session_owner(self):
        from opena2a.daemon.orca import recipients_for
        snap = self.observe(SyntheticRuntime())
        worker = next(s for s in snap.sessions if s.agent == 'antigravity')
        active = {'antigravity': ActiveAccount('<agy-a>', NOW, 'known')}
        alert = SimpleNamespace(scope='session', scope_key=worker.key)
        targets = recipients_for(alert, snap, active_accounts=active)
        self.assertEqual(len(targets), 1)
        owner = next(s for s in snap.sessions if s.owner == targets[0].key and s.agent == 'codex')
        self.assertEqual(owner.owner, worker.owner)
        account = SimpleNamespace(scope='account', account='<agy-a>', agent='antigravity', pool='gemini')
        self.assertEqual(recipients_for(account, snap, active_accounts=active), ())

    def test_static_recipients_apply_only_without_registry(self):
        from opena2a.daemon.orca import recipients_for
        runtime = SyntheticRuntime()
        runtime.terminals[0].pop('accountHomeMode')
        runtime.terminals[1].pop('accountHomeMode')
        snap = self.observe(runtime, static=(('first-rootorc', 'run:run-1'), ('second-rootorc', 'run:run-2')))
        self.assertIn('registry_unconfigured', snap.codes)
        self.assertIn('account_home_unknown', snap.codes)
        event = SimpleNamespace(scope='account', account='<codex-a>', agent='codex', pool='default')
        active = {'codex': ActiveAccount('<codex-a>', NOW, 'known')}
        self.assertEqual(len(recipients_for(event, snap, active_accounts=active)), 2)
        self.assertEqual(recipients_for(event, self.observe(runtime), active_accounts=active), ())

    def test_platform_local_events_route_only_to_a2a_rootorc(self):
        from opena2a.daemon.orca import Recipient, RuntimeSnapshot, recipients_for

        a2a = Recipient('1' * 64, ('main', 'development', 'a2a-rootorc'), 'run:run-a2a')
        other = Recipient('2' * 64, ('main', 'development', 'ar-rootorc'), 'run:run-ar')
        snap = RuntimeSnapshot('active', True, 'scope', recipients=(a2a, other))
        for code in ('catalog_unmapped', 'catalog_slug_missing', 'tool_failed'):
            event = SimpleNamespace(scope='local', code=code)
            self.assertEqual(recipients_for(event, snap, active_accounts={}), (a2a,))
        no_a2a = RuntimeSnapshot('active', True, 'scope', recipients=(other,))
        self.assertEqual(recipients_for(SimpleNamespace(scope='local', code='catalog_unmapped'),
                                        no_a2a, active_accounts={}), ())
        other_local = SimpleNamespace(scope='local', code='claude_quota_stale')
        self.assertEqual(recipients_for(other_local, snap, active_accounts={}), (a2a, other))
