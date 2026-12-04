import contextlib
from datetime import date
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.catalog.aa import save_snapshot
from opena2a.catalog.inventory import collect
from opena2a.quota.collect import CollectResult, SOURCES, _save_run
from opena2a.quota.model import Observation, ParseResult
from opena2a.router.records import load_task_deltas
from opena2a.store import open_db

from opena2a import cli_recommend


NOW = '2030-01-01T12:00:00Z'
END = '2030-01-01T12:07:00Z'
OLD = '2030-01-01T08:30:00Z'
RESET = '2030-01-01T16:00:00Z'
ACCOUNT = '<agy-test>'
PROFILE = 'Fixture_Home-01'
SOURCE_ID = 'fixture-source-id'
SECRET = 'fixture@example.com'
CONFIG = f'''
[[account]]
id = "{ACCOUNT}"
agent = "antigravity"
plan = "ultra"
agy_account = "{SOURCE_ID}"
agyw_profile = "{PROFILE}"
'''
LAUNCH_SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'opena2a' / 'scripts' / 'launch_route.py'
LABELS = f'''
schema_version = 1
[[labels]]
id = "fixture-label"
agent = "antigravity"
model = "gemini-4-neon"
effort = "medium"
value = "recommended"
reason = "other"
evidence = "{SECRET}"
source = "human"
set_by = "fixture author"
set_at = 2029-12-01
premise = "fixture private advice text"
'''


class CliRecommendTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.config = Path(temp) / 'fixture-private-config'
        self.config.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(self.config), 'OPENA2A_DATA_DIR': str(Path(temp) / 'data'),
        }))
        self.enterContext(patch('opena2a.ops.agy_switch_host.default_home', return_value=Path(temp)))
        (self.config / 'accounts.toml').write_text(CONFIG, encoding='utf-8')
        (self.config / 'labels.toml').write_text(LABELS, encoding='utf-8')
        (self.config / 'advice.toml').write_text(f'[[advice]]\nid = "A-01"\ntext = "{SECRET}"\n', encoding='utf-8')
        unexpected_collect = self.enterContext(patch.object(
            cli_recommend, 'collect_quota', side_effect=AssertionError('use a fixture for quota collection'),
        ))
        self.addCleanup(unexpected_collect.assert_not_called)
        self.conn = self.enterContext(contextlib.closing(open_db()))
        self.clock = NOW

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              patch.object(cli_recommend, '_clock', side_effect=lambda: (self.clock, date(2030, 1, 1)))):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def prepare(self):
        collect(
            self.conn, runner=lambda argv: 'gemini-4-neon-medium\tFixture model\n',
            agents=['antigravity'], now=NOW,
        )
        save_snapshot(self.conn, 5, [{
            'slug': 'gemini-4-neon-medium', 'name': 'Fixture Neon',
            'evaluations': {'artificial_analysis_intelligence_index': 58.0},
            'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': 1.4}},
        }], NOW)
        _save_run(self.conn, 'agy-auth', NOW, ParseResult(active={'antigravity': ACCOUNT}), 'no_data')

    def observation(self, conn, period, minute, used=23, source='agy-auth', started=None):
        return _save_run(conn, source, started or minute, ParseResult([
            Observation(ACCOUNT, 'antigravity', 'gemini', period, used, RESET, minute),
        ], active={'antigravity': ACCOUNT} if source == 'agy-auth' else {}), None)

    def read_route(self, role='suborc'):
        code, out, err = self.invoke('recommend', '--role', role, '--task', 'investigation', '--json')
        self.assertEqual((code, err), (0, ''))
        return json.loads(out)

    def test_brief_is_default_and_version_tracks_effective_choices(self):
        self.prepare()
        self.observation(self.conn, 'weekly', NOW)
        args = ('recommend', '--role', 'suborc', '--task', 'investigation')
        code, out, err = self.invoke(*args, '--brief')
        self.assertEqual((code, err), (0, ''))
        self.assertIn(len(out.splitlines()), (3, 4))
        self.assertRegex(out.splitlines()[0], r'^route r-\w+ strategy v1 facts ')
        self.assertRegex(self.invoke(*args)[1].splitlines()[0], r' strategy v1 facts ')
        self.assertIn('Primary c-1', self.invoke(*args, '--explain')[1])
        self.assertEqual(self.invoke('strategy', 'version'), (0, '1\n', ''))
        self.observation(self.conn, 'weekly', END)
        self.clock = END
        self.assertEqual(self.invoke('strategy', 'version'), (0, '1\n', ''))
        (self.config / 'accounts.toml').write_text(CONFIG.replace(ACCOUNT, '<changed>'), encoding='utf-8')
        self.assertEqual(self.invoke('strategy', 'version'), (0, '2\n', ''))
        self.assertEqual(self.invoke('strategy', 'version'), (0, '2\n', ''))

    def test_version_notices_a_launch_change_when_active_identity_ages_out(self):
        self.prepare()
        self.assertEqual(self.invoke('strategy', 'version'), (0, '1\n', ''))
        self.clock = '2030-01-01T15:00:00Z'
        self.assertEqual(self.invoke('strategy', 'version'), (0, '1\n', ''))
        self.clock = '2030-01-01T15:00:01Z'
        self.assertEqual(self.invoke('strategy', 'version'), (0, '2\n', ''))

    def test_high_usage_with_healthy_daemon_queues_refresh_without_collecting(self):
        self.prepare()
        self.observation(self.conn, 'weekly', NOW, 92)
        self.observation(self.conn, '5h', NOW, 93)
        heartbeat = Path(os.environ['OPENA2A_DATA_DIR']) / 'daemon-health.json'
        heartbeat.write_text(json.dumps({'mode': 'continuous', 'last_iteration_at': NOW}), encoding='utf-8')
        route = self.read_route()
        self.assertIsNotNone(route['primary'])
        row = self.conn.execute('SELECT kind, account FROM quota_refresh_requests').fetchone()
        self.assertEqual(tuple(row), ('recommend', ACCOUNT))

    def test_forecast_risk_refreshes_only_the_related_source_without_a_daemon(self):
        from opena2a.quota.forecast import Forecast

        self.prepare()
        self.observation(self.conn, 'weekly', NOW)
        with (patch('opena2a.router.recommend.forecast', return_value=Forecast('exhausts_before_reset')),
              patch.object(cli_recommend, 'collect_quota', return_value=CollectResult({}, {}, [])) as collector):
            self.read_route()
            self.read_route()
        collector.assert_called_once()
        self.assertEqual(collector.call_args.kwargs['sources'], ['agy-auth'])

    def report(self, route, phase, *options, candidate=None):
        candidate = candidate if candidate is not None else route['primary']['candidate_id']
        return self.invoke(
            'report', '--route-id', route['route_id'], '--candidate-id', candidate, '--phase', phase, '--json', *options,
        )

    def test_task_descriptions_appear_in_help_and_json(self):
        from opena2a.router.rules import load_route_rules

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit:
            main(['recommend', '--help'])
        self.assertEqual(exit.exception.code, 0)
        rules = load_route_rules()
        descriptions = rules.task_descriptions
        self.assertEqual(set(descriptions), rules.task_kinds)
        self.assertEqual(descriptions['implement'], '实现与编码，按已批准的方案改代码和测试')
        for task, description in descriptions.items():
            self.assertIn(f'{task}  {description}', out.getvalue())
            role = 'worker' if task == 'implement' else 'suborc'
            code, payload, err = self.invoke('recommend', '--role', role, '--task', task, '--json')
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(json.loads(payload)['task_description'], description)
        for role in ('suborc', 'rootorc'):
            self.assertEqual(self.invoke('recommend', '--role', role, '--task', 'implement'),
                             (2, '', 'route_input\n'))

    def test_recommend_cli_3d_orthogonal_flags_and_legacy_aliases(self):
        for cli_args, expected in (
            (['--role', 'suborc', '--task', 'review', '--difficulty', 'hard', '--json'], ('review', 'hard', None)),
            (['--role', 'suborc', '--task', 'design', '--difficulty', 'hard', '--domain', '3d', '--json'],
             ('design', 'hard', '3d')),
            (['--role', 'suborc', '--task', 'design', '--domain', 'security', '--json'], ('design', 'hard', 'security')),
            (['--role', 'suborc', '--task', 'design', '--difficulty', 'standard', '--domain', 'security', '--json'],
             ('design', 'standard', 'security')),
            (['--role', 'suborc', '--task', 'frontier', '--json'], ('design', 'hard', None)),
            (['--role', 'suborc', '--task', 'research', '--json'], ('design', 'hard', None)),
            (['--role', 'suborc', '--task', '3d', '--json'], ('design', 'hard', '3d')),
            (['--role', 'suborc', '--task', 'frontier', '--specialty', 'security', '--json'],
             ('design', 'hard', 'security')),
        ):
            with self.subTest(args=cli_args):
                code, payload, err = self.invoke('recommend', *cli_args)
                self.assertEqual((code, err), (0, ''))
                data = json.loads(payload)
                self.assertEqual((data['task_kind'], data['difficulty'], data['domain']), expected)
        self.assertEqual(
            self.invoke('recommend', '--role', 'suborc', '--task', 'design', '--domain', 'security', '--specialty', '3d'),
            (2, '', 'invalid_arguments\n'),
        )
        for alias in ('frontier', 'research', '3d'):
            self.assertEqual(
                self.invoke('recommend', '--role', 'suborc', '--task', alias, '--difficulty', 'standard'),
                (2, '', 'route_input\n'),
            )

    def test_recommend_and_report_roundtrip_without_external_calls(self):
        self.prepare()
        forbidden = ['subprocess.Popen', 'urllib.request.urlopen', 'socket.create_connection',
                     'opena2a.server.create_server', 'opena2a.cli_recommend.collect_quota']
        with contextlib.ExitStack() as stack:
            for name in forbidden:
                stack.enter_context(patch(name, side_effect=AssertionError(name)))
            route = self.read_route()
        candidate = route['primary']
        self.assertEqual(candidate['account'], ACCOUNT)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM label_history').fetchone()[0], 0)
        self.assertEqual(
            json.loads(self.conn.execute('SELECT payload FROM decisions').fetchone()[0]), route,
        )

        def refresh(conn, **kwargs):
            readings = self.observation(conn, 'weekly', self.clock, 22 if self.clock == NOW else 29)
            readings.update(self.observation(conn, '5h', self.clock, 44 if self.clock == NOW else 48))
            return CollectResult(dict.fromkeys(SOURCES, 'ok'), {}, [], readings)

        with patch.object(cli_recommend, 'collect_quota', side_effect=refresh):
            self.assertEqual(self.report(route, 'start')[0], 0)
            self.clock = END
            self.assertEqual(self.report(route, 'finish', '--status', 'completed')[0], 0)
        next_route = self.read_route()
        windows = next_route['primary']['quota']['windows']
        self.assertEqual({window['period']: window['sample_count'] for window in windows}, {'5h': 1, 'weekly': 1})
        self.assertEqual(len(list(self.conn.execute('SELECT * FROM outcomes'))), 1)

    def test_report_refreshes_stale_quota_once(self):
        self.prepare()
        for source in SOURCES:
            _save_run(self.conn, source, OLD, ParseResult(), None)
        for phase, extra in [('start', ()), ('finish', ('--status', 'completed'))]:
            self.clock = NOW if phase == 'start' else '2030-01-01T15:01:00Z'
            route = self.read_route()

            def refresh(conn, **kwargs):
                self.assertEqual(set(kwargs['sources']), set(SOURCES) - ({'agy-auth'} if phase == 'start' else set()))
                for source in kwargs['sources']:
                    _save_run(conn, source, self.clock, ParseResult(), None)
                readings = self.observation(conn, 'weekly', self.clock, 32)
                return CollectResult(dict.fromkeys(SOURCES, 'ok'), {}, [], readings)

            if phase == 'finish':
                self.assertEqual(self.report(route, 'start', '--cached')[0], 0)
            with patch.object(cli_recommend, 'collect_quota', side_effect=refresh) as runner:
                self.assertEqual(self.report(route, phase, *extra)[0], 0)
                self.assertEqual(runner.call_count, 1)
                self.assertEqual(self.report(route, phase, *extra)[0], 0)
                self.assertEqual(runner.call_count, 1)
        windows = self.conn.execute('SELECT end_windows FROM outcomes WHERE finished_at IS NOT NULL').fetchone()[0]
        self.assertEqual(json.loads(windows)[0]['observed_at'], self.clock)

    def test_report_uses_collector_receipt_for_deduplicated_rows(self):
        self.prepare()
        self.observation(self.conn, 'weekly', NOW, 23)
        route = self.read_route()
        self.clock = END

        def replay(conn, **kwargs):
            with contextlib.closing(open_db()) as other:
                self.observation(other, '5h', NOW, 16)
            return CollectResult({'agy-auth': 'ok'}, {}, [], {
                ('agy-auth', ACCOUNT, 'gemini', 'weekly', NOW, RESET, 23),
            })

        with patch.object(cli_recommend, 'collect_quota', side_effect=replay):
            self.assertEqual(self.report(route, 'start')[0], 0)
        windows = json.loads(self.conn.execute('SELECT start_windows FROM outcomes').fetchone()[0])
        windows = {window['period']: window for window in windows}
        self.assertEqual(windows['weekly']['observed_at'], NOW)
        self.assertNotIn('refresh_failed', windows['weekly']['flags'])
        self.assertIn('refresh_failed', windows['5h']['flags'])

    def test_report_cached_skips_refresh(self):
        self.prepare()
        self.observation(self.conn, 'weekly', OLD)
        route = self.read_route()
        with patch.object(cli_recommend, 'collect_quota', side_effect=AssertionError('unexpected refresh')):
            self.assertEqual(self.report(route, 'start', '--cached')[0], 0)
            self.clock = END
            self.assertEqual(self.report(route, 'finish', '--status', 'completed', '--cached')[0], 0)
        row = self.conn.execute('SELECT start_windows, end_windows FROM outcomes').fetchone()
        for payload in row:
            self.assertEqual(json.loads(payload)[0]['flags'], ['stale'])

    def test_report_skips_refresh_for_duplicate_or_missing_start(self):
        self.prepare()
        route = self.read_route()
        with (patch.object(cli_recommend, 'collect_scheduled') as refresh,
              patch.object(cli_recommend, 'collect_quota', return_value=CollectResult({}, {}, [])) as collect):
            self.assertEqual(self.report(route, 'finish', '--status', 'completed'), (2, '', 'start_missing\n'))
            start = self.report(route, 'start', '--cached')
            self.assertEqual(start[0], 0)
            self.assertEqual(self.report(route, 'start'), start)
            self.clock = END
            finish = self.report(route, 'finish', '--status', 'completed', '--cached')
            self.assertEqual(finish[0], 0)
            self.assertEqual(self.report(route, 'finish', '--status', 'completed'), finish)
            self.assertEqual(self.report(route, 'finish', '--status', 'failed'), (2, '', 'finish_conflict\n'))
            refresh.assert_not_called()
            collect.assert_not_called()

    def test_report_any_refresh_error_still_records(self):
        self.prepare()
        self.observation(self.conn, 'weekly', NOW)
        for error in (KeyError(SECRET), TypeError(SECRET), sqlite3.OperationalError(SECRET)):
            with self.subTest(error=type(error)):
                route = self.read_route()
                with patch.object(cli_recommend, 'collect_quota', side_effect=error):
                    code, out, err = self.report(route, 'start')
                self.assertEqual((code, err), (0, ''))
                self.assertEqual(json.loads(out)['warnings'], ['refresh_failed'])
                windows = self.conn.execute(
                    'SELECT start_windows FROM outcomes WHERE route_id = ?', (route['route_id'],),
                ).fetchone()[0]
                self.assertIn('refresh_failed', json.loads(windows)[0]['flags'])
                self.assertNotIn(SECRET, out)

    def test_recommend_reports_open_pool_outcomes_and_warns_when_stale(self):
        self.prepare()
        self.clock = '2029-12-31T11:00:00Z'
        old = self.read_route()
        self.assertEqual(self.report(old, 'start', '--cached')[0], 0)
        self.clock = NOW
        current = self.read_route()
        self.assertEqual(current['primary']['quota']['open_outcome_count'], 1)
        self.assertIn(f'open_outcome_stale:{ACCOUNT}', current['warnings'])
        self.assertEqual(self.report(current, 'start', '--cached')[0], 0)
        self.assertEqual(self.read_route()['primary']['quota']['open_outcome_count'], 2)
        self.assertEqual(self.report(old, 'finish', '--status', 'cancelled', '--cached')[0], 0)
        next_route = self.read_route()
        self.assertEqual(next_route['primary']['quota']['open_outcome_count'], 1)
        self.assertNotIn(f'open_outcome_stale:{ACCOUNT}', next_route['warnings'])

    def test_report_refresh_failure_warns_and_records_outcome(self):
        self.prepare()
        self.observation(self.conn, 'weekly', NOW, 32, source='orca')
        self.observation(self.conn, '5h', NOW, 14)
        route = self.read_route()
        self.assertEqual(self.report(route, 'start', '--cached')[0], 0)
        self.clock = END

        def partial(conn, **kwargs):
            readings = self.observation(conn, '5h', END, 19)
            return CollectResult({'orca': 'timeout', 'agy-auth': 'ok'}, {}, ['fixture@example.com'], readings)

        with patch.object(cli_recommend, 'collect_quota', side_effect=partial):
            code, out, err = self.report(route, 'finish', '--status', 'completed')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('refresh_failed', json.loads(out)['warnings'])
        row = self.conn.execute('SELECT end_windows FROM outcomes').fetchone()[0]
        windows = {item['period']: item for item in json.loads(row)}
        self.assertIn('refresh_failed', windows['weekly']['flags'])
        self.assertNotIn('refresh_failed', windows['5h']['flags'])
        deltas = load_task_deltas(self.conn, ACCOUNT, 'gemini', OLD, END)
        self.assertEqual([(delta.period, delta.points) for delta in deltas], [('5h', 5)])

        other_route = self.read_route('rootorc')
        self.assertIsNone(other_route['primary'])
        no_windows = self.read_route()
        with self.conn:
            self.conn.execute('DELETE FROM quota_observations')
        with patch.object(cli_recommend, 'collect_quota', return_value=CollectResult({'orca': 'timeout'}, {}, [])):
            code, out, err = self.report(no_windows, 'start')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(set(json.loads(out)['warnings']), {'refresh_failed', 'quota_no_data'})

    def test_empty_route_has_reasons_and_is_persisted(self):
        route = self.read_route()
        self.assertIsNone(route['primary'])
        self.assertIsNone(route['posture'])
        self.assertTrue(route['excluded'])
        self.assertEqual(self.conn.execute('SELECT route_id FROM decisions').fetchone()[0], route['route_id'])
        bad, out, err = self.report(route, 'start', candidate='c-1')
        self.assertEqual((bad, out, err), (2, '', 'candidate_unknown\n'))

    def test_freshness_is_independent_of_latest_source_attempt(self):
        self.prepare()
        self.observation(self.conn, 'weekly', OLD, 72, started=NOW)
        with patch.object(cli_recommend, 'collect_quota', side_effect=AssertionError('unexpected refresh')):
            route = self.read_route()
        self.assertEqual(route['primary']['posture'], 'normal')
        self.assertIn('quota_stale', {reason['fact'] for reason in route['primary']['reasons']})
        self.assertIn('quota_stale', self.conn.execute('SELECT payload FROM decisions').fetchone()[0])

    def test_text_json_errors_and_db_only_show_placeholders(self):
        self.prepare()
        self.observation(self.conn, 'weekly', NOW, 25)
        with self.conn:
            self.conn.execute('INSERT INTO inventory_runs(agent, observed_at, ok, error, source) VALUES (?, ?, ?, ?, ?)',
                              ('antigravity', NOW, 0, SECRET, 'agy models'))
        snapshots = [json.dumps(self.read_route())]
        code, stdout, err = self.invoke('recommend', '--role', 'suborc', '--task', 'investigation')
        self.assertEqual((code, err), (0, ''))
        self.assertIn(ACCOUNT, stdout)
        self.assertIn('<worktree>', stdout)
        snapshots.append(stdout)
        for argv in [
            ('recommend', '--role', SECRET, '--task', 'investigation'),
            ('recommend', '--role', 'suborc', '--task', str(self.config)),
            ('report', '--route-id', str(self.config), '--candidate-id', SECRET, '--phase', 'start'),
        ]:
            code, out, err = self.invoke(*argv)
            self.assertEqual((code, out), (2, ''))
            snapshots.append(err)
        snapshots.extend(payload for (payload,) in self.conn.execute('SELECT payload FROM decisions'))
        for marker in (PROFILE, SOURCE_ID, SECRET, str(self.config), 'fixture private advice text'):
            self.assertTrue(all(marker not in output for output in snapshots))

    def test_report_exit_and_retry_contract(self):
        self.prepare()
        route = self.read_route()
        for phase, args in [('finish', ('--status', 'completed')), ('finish', ()), ('start', ('--status', 'failed',)),
                            ('start', ('--human-rating', 'positive'))]:
            self.assertEqual(self.report(route, phase, *args, '--cached')[0], 2)
        foreign = self.read_route('rootorc')
        self.assertEqual(self.report(foreign, 'start', '--cached', candidate=route['primary']['candidate_id'])[0], 2)
        first = self.report(route, 'start', '--cached')
        self.assertEqual(first[0], 0)
        self.clock = END
        self.assertEqual(first, self.report(route, 'start', '--cached'))
        first = self.report(route, 'finish', '--status', 'completed', '--cached')
        self.assertEqual(first[0], 0)
        self.assertEqual(first, self.report(route, 'finish', '--status', 'completed', '--cached'))
        self.assertEqual(self.report(route, 'finish', '--status', 'failed', '--cached')[0], 2)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_dispatch_records_the_selected_candidate_or_deviation(self):
        self.prepare()
        (self.config / 'accounts.toml').write_text(CONFIG + CONFIG.replace(ACCOUNT, '<alternate>')
                                                    .replace(PROFILE, 'Fixture_Alternate')
                                                    .replace(SOURCE_ID, 'fixture-other-source'), encoding='utf-8')
        for index, (options, selection) in enumerate((
            ((), 'c-1'), (('--candidate', 'c-2'), 'c-2'),
            (('--deviate', '--agent', 'codex', '--model', 'fixture-model', '--effort', 'high',
              '--reason', 'human_directive'), 'deviation:human_directive'),
        )):
            dispatch = f'ctx_fixture_{index}'
            state = 'outcome_unknown' if index == 1 else 'ready'
            replies = [dict(terminal={'handle': 'term_fixture'}),
                       dict(dispatchId=dispatch, taskId='task_fixture', runId='run_fixture', state=state)]

            def run_orca(argv, **kwargs):
                result = replies[0] if argv[1:3] == ['terminal', 'create'] else replies[1]
                return subprocess.CompletedProcess(argv, 0, json.dumps({'ok': True, 'result': result}), '')

            with (patch.dict(os.environ, {'ORCA_CLI_COMMAND': 'orca-fixture'}),
                  patch('shutil.which', return_value='/fixture/orca'), patch('subprocess.run', side_effect=run_orca)):
                code, out, err = self.invoke('dispatch', '--role', 'suborc', '--task', 'investigation',
                                             *options, '--', '--worktree', 'current', '--spec', 'Fixture task')
            self.assertEqual((code, err), (0, ''))
            self.assertRegex(out, rf'^dispatched {dispatch} route r-\w+ {selection}\n$')
            self.assertEqual(self.invoke('report', '--phase', 'finish', '--dispatch-id', dispatch,
                                         '--status', 'completed', '--cached')[0], 0)
        links = self.conn.execute('SELECT dispatch_id, reason FROM dispatch_links ORDER BY dispatch_id').fetchall()
        self.assertEqual([tuple(row) for row in links], [('ctx_fixture_0', None), ('ctx_fixture_1', None),
                                                        ('ctx_fixture_2', 'human_directive')])
        self.assert_dispatch_audit()

    def test_dispatch_reservations_spill_release_and_keep_unknown_launches(self):
        from opena2a.router.launch import LaunchError

        self.prepare()
        (self.config / 'accounts.toml').write_text(CONFIG + CONFIG.replace(ACCOUNT, '<alternate>')
                                                    .replace(PROFILE, 'Fixture_Alternate')
                                                    .replace(SOURCE_ID, 'fixture-other-source'), encoding='utf-8')
        self.observation(self.conn, 'weekly', NOW, used=94)
        self.enterContext(patch('opena2a.cli_dispatch._clock', return_value=(NOW, date(2030, 1, 1))))
        self.enterContext(patch.object(cli_recommend, 'health', return_value=(0, {})))
        dispatch = ('dispatch', '--role', 'suborc', '--task', 'investigation')
        worker = ('--', '--spec', 'Fixture task')
        scenarios = (LaunchError('launch_failed'), LaunchError('launch_outcome_unknown'))
        for error, expected_released in zip(scenarios, (True, False)):
            with patch('opena2a.cli_dispatch._start_worker', side_effect=error) as start:
                code, _, err = self.invoke(*dispatch, *worker)
            self.assertEqual((code, err.strip()), (2, error.code))
            self.assertEqual(start.call_args.args[1].account, ACCOUNT)
            row = self.conn.execute(
                'SELECT released_at FROM quota_reservations ORDER BY rowid DESC LIMIT 1',
            ).fetchone()
            self.assertEqual(row['released_at'] is not None, expected_released)
        with patch('opena2a.cli_dispatch._start_worker') as start:
            code, _, err = self.invoke(*dispatch, '--candidate', 'c-1', *worker)
        start.assert_not_called()
        self.assertEqual((code, err.strip()), (2, 'quota_pool_reserved'))

        with patch('opena2a.cli_dispatch._start_worker', return_value={
            'dispatchId': 'ctx_fixture_hold', 'taskId': 'task_fixture', 'state': 'ready',
        }) as start:
            code, _, err = self.invoke(*dispatch, *worker)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(start.call_args.args[1].account, '<alternate>')
        row = self.conn.execute('SELECT * FROM quota_reservations WHERE dispatch_id = ?', ('ctx_fixture_hold',)).fetchone()
        self.assertIsNotNone(row['route_id'])
        self.assertIsNone(row['released_at'])
        self.assertEqual(self.invoke('report', '--phase', 'finish', '--dispatch-id', 'ctx_fixture_hold',
                                     '--status', 'completed', '--cached')[0], 0)
        remaining = self.conn.execute(
            'SELECT account FROM quota_reservations WHERE released_at IS NULL',
        ).fetchall()
        self.assertEqual([row['account'] for row in remaining], [ACCOUNT])

    def test_dispatch_reserves_using_the_clock_after_recommendation(self):
        from opena2a import cli_dispatch

        self.prepare()
        stamps = iter((NOW, END))
        with (patch.object(cli_dispatch, '_clock', side_effect=lambda: (next(stamps), date(2030, 1, 1))),
              patch.object(cli_dispatch, '_start_worker', side_effect=cli_dispatch.LaunchError('launch_outcome_unknown'))):
            code, _, err = self.invoke('dispatch', '--role', 'suborc', '--task', 'investigation',
                                         '--', '--spec', 'Fixture task')
        self.assertEqual((code, err.strip()), (2, 'launch_outcome_unknown'))
        row = self.conn.execute('SELECT created_at, expires_at FROM quota_reservations').fetchone()
        self.assertEqual(tuple(row), (END, '2030-01-01T12:22:00Z'))

    def test_missing_worker_receipt_keeps_reservation_until_expiry(self):
        self.prepare()
        self.enterContext(patch('opena2a.cli_dispatch._clock', return_value=(NOW, date(2030, 1, 1))))
        with patch('opena2a.cli_dispatch.call_orca', return_value={}):
            code, _, err = self.invoke('dispatch', '--role', 'suborc', '--task', 'investigation',
                                         '--', '--spec', 'Fixture task')
        self.assertEqual((code, err.strip()), (2, 'launch_outcome_unknown'))
        row = self.conn.execute('SELECT released_at, expires_at FROM quota_reservations').fetchone()
        self.assertEqual(tuple(row), (None, '2030-01-01T12:15:00Z'))

    def test_warm_recommend_is_opt_in_and_only_displayed_in_full_output(self):
        self.prepare()
        args = ('recommend', '--role', 'suborc', '--task', 'investigation')
        with patch('opena2a.router.warm.find_warm_terminal', return_value=('term_warm', None)) as find:
            self.assertNotIn('warm_target', self.read_route()['primary'])
            self.assertEqual(self.invoke(*args, '--reuse-warm')[0], 0)
            find.assert_not_called()
            code, out, err = self.invoke(*args, '--reuse-warm', '--worktree', 'current', '--json')
            self.assertEqual((code, err), (0, ''))
            route = json.loads(out)
            self.assertEqual(route['primary']['warm_target'], 'term_warm')
            self.assertIn('telemetry', route['primary'])
            stored = self.conn.execute('SELECT payload FROM decisions WHERE route_id = ?', (route['route_id'],))
            self.assertNotIn('warm_target', json.loads(stored.fetchone()[0])['primary'])
            code, out, err = self.invoke(*args, '--reuse-warm', '--explain')
            self.assertEqual((code, err), (0, ''))
            self.assertIn('Warm terminal term_warm', out)
            self.assertIn('Shadow rank', out)

    def test_reservations_and_warm_context_leave_strategy_snapshots_and_version_identical(self):
        from opena2a.strategy import audit
        from opena2a import cli_dispatch

        self.prepare()
        before = audit(at=NOW)
        version = self.invoke('strategy', 'version')
        with (patch.object(cli_dispatch, '_clock', return_value=(NOW, date(2030, 1, 1))),
              patch.object(cli_dispatch, '_start_worker', side_effect=cli_dispatch.LaunchError('launch_outcome_unknown'))):
            code, _, error = self.invoke('dispatch', '--role', 'suborc', '--task', 'investigation',
                                         '--', '--spec', 'Fixture task')
        self.assertEqual((code, error.strip()), (2, 'launch_outcome_unknown'))
        with patch('opena2a.router.warm.find_warm_terminal', return_value=('term_warm', None)):
            code, out, err = self.invoke('recommend', '--role', 'suborc', '--task', 'investigation',
                                         '--reuse-warm', '--worktree', 'current', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['primary']['quota']['active_reservations'], 1)
        self.assertEqual(audit(at=NOW), before)
        self.assertNotIn('worktree_path', json.dumps(before))
        self.assertEqual(self.invoke('strategy', 'version'), version)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_warm_dispatch_omits_worktree_and_reconciles_primary_and_fallback(self):
        self.prepare()
        (self.config / 'accounts.toml').write_text(CONFIG + CONFIG.replace(ACCOUNT, '<alternate>')
                                                    .replace(PROFILE, 'Fixture_Alternate')
                                                    .replace(SOURCE_ID, 'fixture-other-source'), encoding='utf-8')
        self.enterContext(patch('opena2a.cli_dispatch._clock', return_value=(NOW, date(2030, 1, 1))))
        args = ('dispatch', '--role', 'suborc', '--task', 'investigation')
        worker = ('--', '--worktree', 'current', '--spec', 'Fixture task')
        for index, options in enumerate(((), ('--candidate', 'c-2'))):
            result = dict(dispatchId=f'ctx_fixture_{index}', taskId='task_fixture', runId='run_fixture', state='ready')
            with (patch('opena2a.router.warm.find_warm_terminal', return_value=('term_warm', None)) as find,
                  patch('opena2a.cli_dispatch.call_orca', return_value=result) as orca):
                code, out, err = self.invoke(*args, '--reuse-warm', *options, *worker)
            self.assertEqual((code, err), (0, ''))
            self.assertIn(f'ctx_fixture_{index}', out)
            self.assertEqual(find.call_args.kwargs['worktree_path'], 'current')
            argv = orca.call_args.args[0]
            self.assertEqual(argv[:5], ['orca', 'orchestration', 'worker-start', '--terminal', 'term_warm'])
            self.assertNotIn('--worktree', argv)
            self.assertNotIn('--agent', argv)
        with patch('opena2a.cli_dispatch.call_orca', return_value=dict(
            dispatchId='ctx_fixture_2', taskId='task_fixture', runId='run_fixture', state='ready',
        )):
            self.assertEqual(self.invoke(*args, '--deviate', '--agent', 'codex', '--model', 'fixture-model',
                                         '--effort', 'high', '--reason', 'human_directive', *worker)[0], 0)
        self.assert_dispatch_audit()

    def test_warm_probe_failure_keeps_cold_placement(self):
        self.prepare()
        self.enterContext(patch('opena2a.cli_dispatch._clock', return_value=(NOW, date(2030, 1, 1))))
        args = ('dispatch', '--role', 'suborc', '--task', 'investigation')
        result = dict(dispatchId='ctx_cold', taskId='task_fixture', runId='run_fixture', state='ready')
        with (patch('opena2a.router.warm.find_warm_terminal', return_value=(None, 'warm_terminal_busy')) as find,
              patch('opena2a.cli_dispatch.call_orca', return_value=result) as orca):
            code, _, err = self.invoke(*args, '--reuse-warm', '--', '--worktree', 'current', '--spec', 'Fixture task')
        self.assertEqual((code, err.strip()), (0, 'Warning warm_terminal_busy'))
        find.assert_called_once()
        argv = orca.call_args.args[0]
        self.assertIn('--worktree', argv)
        self.assertIn('--agent', argv)
        self.assertNotIn('--terminal', argv)

    def assert_dispatch_audit(self):
        workers = [dict(dispatchId=f'ctx_fixture_{index}', taskId=f'task_fixture_{index}', runId='run_fixture')
                   for index in range(4)]

        def orca(reader, *args, **kwargs):
            if args == ('status',):
                return {'runtime': {'state': 'ready', 'reachable': True, 'runtimeId': 'runtime_fixture'}}
            if args[1] == 'worker-list':
                return {'scope': {'source': 'flag', 'run': 'run_fixture'}, 'workers': workers,
                        'page': {'hasMore': False, 'nextCursor': None}}
            dispatch = args[3]
            worker = next(row for row in workers if row['dispatchId'] == dispatch)
            return {'dispatch': {'id': dispatch, 'runId': 'run_fixture', 'taskId': worker['taskId'],
                                 'dispatchedAt': NOW}}

        with patch('opena2a.daemon.orca.RuntimeReader.query', autospec=True, side_effect=orca):
            code, out, err = self.invoke('dispatch', 'audit', '--run', 'run_fixture', '--since', NOW, '--json')
        self.assertEqual((code, err), (0, ''))
        result = json.loads(out)
        self.assertEqual(result['counts'], {'primary': 1, 'fallback': 1, 'deviation': 1, 'unrecorded': 1})
        self.assertEqual(next(row['dispatch_id'] for row in result['details'] if row['category'] == 'unrecorded'),
                         'ctx_fixture_3')
        check = self.invoke('strategy', 'check', '--json')
        self.assertEqual(check[0], 0)
        report = json.loads(check[1])
        self.assertEqual(report['violations'], 0)
        dispatch_row = next(row for row in report['results'] if row['id'] == 'dispatch-recorded')
        self.assertEqual(dispatch_row['status'], 'warn')
        self.assertTrue(dispatch_row['advisory'])
        self.assertEqual(dispatch_row['unrecorded'], 1)
        workers.extend(dict(dispatchId=f'ctx_extra_{i}', runId='run_fixture', dispatchedAt=END) for i in range(12))
        with patch('opena2a.daemon.orca.RuntimeReader.query', autospec=True, side_effect=orca):
            code, out, err = self.invoke('dispatch', 'audit', '--run', 'run_fixture', '--since', END, '--json')
        self.assertEqual((code, err), (0, ''))
        result = json.loads(out)
        self.assertEqual(result['counts']['unrecorded'], 12)
        self.assertEqual(result['counts']['primary'], 0)
        self.assertEqual(len(result['details']), 10)

    def test_report_backfills_an_existing_start_by_exact_route_candidate(self):
        self.prepare()
        route = self.read_route()
        self.assertEqual(self.report(route, 'start', '--cached')[0], 0)
        binding = ('--dispatch-id', 'ctx_backfill', '--run', 'run_fixture', '--cached')
        for _ in range(2):
            self.assertEqual(self.report(route, 'start', *binding)[0], 0)
        self.assertEqual(self.report(route, 'start', '--dispatch-id', 'ctx_conflict', '--cached')[0], 2)
        row = self.conn.execute('SELECT dispatch_id, run_id, route_id, candidate_id FROM dispatch_links').fetchone()
        self.assertEqual(tuple(row), ('ctx_backfill', 'run_fixture', route['route_id'], 'c-1'))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM outcomes').fetchone()[0], 1)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_launch_script_only_emits_receipt_fields(self):
        self.prepare()
        _save_run(self.conn, 'agy-auth', NOW, ParseResult(), 'no_data')
        route = self.read_route()
        self.assertEqual(route['primary']['launch']['method'], 'agyw')
        self.assertTrue(LAUNCH_SCRIPT.is_file(), 'shared launch script is missing')
        entry = runpy.run_path(str(LAUNCH_SCRIPT))['main']
        argv = [
            '--route-id', route['route_id'], '--candidate-id', route['primary']['candidate_id'],
            '--account', ACCOUNT, '--worktree', 'path:/fixture path', '--spec-file', '/fixture private task',
        ]
        response = {'ok': True, 'result': {'terminal': {'handle': 'term_fixture', 'preview': PROFILE}}}
        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {'ORCA_CLI_COMMAND': 'orca-fixture', 'ORCA_TERMINAL_HANDLE': 'term_caller'}),
              patch('shutil.which', return_value='/fixture/orca'), contextlib.redirect_stdout(out),
              contextlib.redirect_stderr(err), patch('subprocess.run') as run):
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps(response), SECRET)
            self.assertEqual(entry(argv), 0)
            self.assertEqual(run.call_args.args[0][:3], ['/fixture/orca', 'terminal', 'create'])
            self.assertNotIn(PROFILE, repr(run.call_args.args[0]))
            self.assertEqual(json.loads(out.getvalue())['terminal'], 'term_fixture')
            response['result'] = {'dispatchId': 'ctx_fixture', 'taskId': 'task_fixture', 'state': 'ready', 'raw': SOURCE_ID}
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps(response), SECRET)
            self.assertEqual(entry([*argv, '--terminal', 'term_fixture']), 0)
            self.assertEqual(run.call_args.args[0][3:7],
                             ['--terminal', 'term_fixture', '--spec-file', '/fixture private task'])
            self.assertNotIn('--worktree', run.call_args.args[0])
            self.assertEqual(json.loads(out.getvalue().splitlines()[-1])['dispatch_id'], 'ctx_fixture')
            self.assertEqual(entry([*argv, '--terminal', 'term_fixture', '--account', '<other>']), 2)
            self.assertEqual(run.call_count, 2)
        for marker in (PROFILE, SOURCE_ID, SECRET, '/fixture private task'):
            self.assertNotIn(marker, out.getvalue() + err.getvalue())

    def test_launch_script_rejects_unverified_terminal_for_generic_route(self):
        self.prepare()
        route = self.read_route()
        self.assertEqual(route['primary']['launch']['method'], 'orca')
        entry = runpy.run_path(str(LAUNCH_SCRIPT))['main']
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              patch('opena2a.router.launch.resolve_orca', return_value='/fixture/orca'),
              patch('subprocess.run', return_value=subprocess.CompletedProcess(
                  [], 0, json.dumps({'ok': True, 'result': {
                      'dispatchId': 'ctx_fixture', 'taskId': 'task_fixture', 'state': 'ready',
                  }}), '',
              )) as run):
            code = entry(['--route-id', route['route_id'], '--candidate-id', route['primary']['candidate_id'],
                          '--account', ACCOUNT, '--worktree', 'current', '--spec-file', 'fixture',
                          '--terminal', 'term_unverified'])
        self.assertEqual((code, out.getvalue(), err.getvalue()), (2, '', 'launch_terminal_invalid\n'))
        run.assert_not_called()

    def test_text_agyw_launch_puts_command_on_its_own_line(self):
        self.prepare()
        _save_run(self.conn, 'agy-auth', NOW, ParseResult(), 'no_data')
        code, out, err = self.invoke('recommend', '--role', 'suborc', '--task', 'investigation', '--explain')
        self.assertEqual((code, err), (0, ''))
        steps = [line.strip() for line in out.splitlines()
                 if line.strip().startswith(('orca terminal', '--command', 'orca orchestration'))]
        self.assertEqual(steps, [
            "orca terminal create --worktree '<worktree>' --json \\",
            f'--command "opena2a agy-launch --account \'{ACCOUNT}\' --model gemini-4-neon-medium --effort medium"',
            "orca orchestration worker-start --terminal '<terminal>' --spec-file '<spec-file>'",
        ])

    @unittest.skipUnless(sys.platform == 'linux', 'Linux agyw integration')
    def test_pause_fences_a_previously_recommended_isolated_account(self):
        self.prepare()
        _save_run(self.conn, 'agy-auth', NOW, ParseResult(), 'no_data')
        route = self.read_route()
        (self.config / 'accounts.toml').write_text(CONFIG + '\npaused_until = "2099-12-31"\n', encoding='utf-8')
        entry = runpy.run_path(str(LAUNCH_SCRIPT))['main']
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              patch('subprocess.run') as run):
            code = entry(['--route-id', route['route_id'], '--candidate-id', route['primary']['candidate_id'],
                          '--account', ACCOUNT, '--worktree', 'current', '--spec-file', 'fixture'])
        self.assertEqual((code, out.getvalue(), err.getvalue()), (2, '', 'launch_account_paused\n'))
        run.assert_not_called()

    def test_launch_script_falls_back_to_repo_root(self):
        outside = Path(self.enterContext(tempfile.TemporaryDirectory()))
        skill = outside / 'opena2a'
        skill.symlink_to(LAUNCH_SCRIPT.parents[1], target_is_directory=True)
        proc = subprocess.run(
            [sys.executable, '-I', '-S', str(skill / 'scripts' / LAUNCH_SCRIPT.name), '--help'],
            cwd=outside, capture_output=True, text=True, check=False,
        )
        self.assertEqual((proc.returncode, proc.stderr), (0, ''))
        self.assertIn('--route-id', proc.stdout)

    def test_launch_script_reports_missing_package_without_traceback(self):
        outside = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = outside / 'skills' / 'opena2a' / 'scripts' / LAUNCH_SCRIPT.name
        script.parent.mkdir(parents=True)
        shutil.copyfile(LAUNCH_SCRIPT, script)
        proc = subprocess.run(
            [sys.executable, '-I', '-S', str(script), '--help'], cwd=outside,
            capture_output=True, text=True, check=False,
        )
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (2, '', 'launch_opena2a_missing\n'))

    def test_recommend_renders_unused_tasks_and_persists_new_route(self):
        from opena2a.quota.forecast import Forecast
        from opena2a.router import recommend as routing
        from opena2a.router.capacity import TaskDelta
        self.prepare()
        self.observation(self.conn, 'weekly', NOW, 20)
        with (patch.object(routing, 'forecast', return_value=Forecast('lasts_to_reset', unused_at_reset=18)),
              patch.object(routing, 'load_task_deltas', return_value=[TaskDelta('weekly', 6)] * 3),
              patch.object(cli_recommend, 'collect_quota', side_effect=AssertionError('external call'))):
            route = self.read_route()
            code, out, err = self.invoke('recommend', '--role', 'suborc', '--task', 'investigation', '--explain')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('about 3.0 tasks unused at reset', out)
        self.assertEqual(next(w for w in route['primary']['quota']['windows'] if w['period'] == 'weekly')
                         ['unused_tasks_at_reset'], 3)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 2)
        self.assertEqual(self.report(route, 'start', '--cached')[0], 0)

    def test_dispatch_audit_fleet_early_stops_and_prefers_fleet_over_single_run(self):
        from opena2a.router.dispatch_audit import latest_audit

        self.prepare()
        since = '2030-01-01T12:00:00Z'
        until = '2030-01-02T12:00:00Z'
        old = '2029-12-31T10:00:00Z'
        workers = [
            {'dispatchId': 'ctx_new_after', 'taskId': 'task_0', 'runId': 'run_fixture'},
            {'dispatchId': 'ctx_in_win', 'taskId': 'task_1', 'runId': 'run_fixture'},
            # Released before `since` -> causality skip without calling worker-show.
            {'dispatchId': 'ctx_rel_1', 'taskId': 'task_2', 'runId': 'run_fixture',
             'resource': {'releaseRequestedAt': '2029-12-31 11:00:00'}},
            {'dispatchId': 'ctx_rel_2', 'taskId': 'task_3', 'runId': 'run_fixture',
             'resource': {'releaseCompletedAt': '2029-12-31 10:00:00'}},
            # Retained old rows -> confirmed via worker-show; streak reaches 5 and stops before page 2.
            {'dispatchId': 'ctx_old_1', 'taskId': 'task_4', 'runId': 'run_fixture'},
            {'dispatchId': 'ctx_old_2', 'taskId': 'task_5', 'runId': 'run_fixture'},
            {'dispatchId': 'ctx_old_3', 'taskId': 'task_6', 'runId': 'run_fixture'},
            {'dispatchId': 'ctx_never_queried', 'taskId': 'task_7', 'runId': 'run_fixture'},
        ]
        stamps = {
            'ctx_new_after': ('2030-01-02T13:00:00Z', '2030-01-02T13:00:00Z'),
            'ctx_in_win': ('2030-01-01T15:00:00Z', '2030-01-01T15:00:00Z'),
            'ctx_old_1': (old, old),
            'ctx_old_2': (old, old),
            'ctx_old_3': (old, old),
        }
        shown = []
        pages_fetched = []

        def orca(reader, *args, **kwargs):
            if args == ('status',):
                return {'runtime': {'state': 'ready', 'reachable': True, 'runtimeId': 'runtime_fixture'}}
            if args[1] == 'worker-list':
                pages_fetched.append(args)
                if '--cursor' in args:
                    self.fail('should stop before fetching page 2')
                source = {'source': 'flag', 'run': 'run_fixture'} if '--run' in args else {'source': 'all'}
                return {'scope': source, 'workers': workers,
                        'page': {'hasMore': True, 'nextCursor': 'cursor_page_2'}}
            dispatch = args[3]
            if dispatch in ('ctx_rel_1', 'ctx_rel_2', 'ctx_never_queried'):
                self.fail(f'unexpected worker-show for {dispatch}')
            shown.append(dispatch)
            dispatched_at, created_at = stamps[dispatch]
            worker = next(row for row in workers if row['dispatchId'] == dispatch)
            return {'dispatch': {'id': dispatch, 'runId': 'run_fixture', 'taskId': worker['taskId'],
                                 'dispatchedAt': dispatched_at, 'createdAt': created_at}}

        with patch('opena2a.daemon.orca.RuntimeReader.query', autospec=True, side_effect=orca):
            code, out, err = self.invoke('dispatch', 'audit', '--fleet', '--since', since, '--until', until, '--json')
        self.assertEqual((code, err), (0, ''))
        fleet = json.loads(out)
        self.assertEqual(fleet['run'], None)
        self.assertEqual(fleet['since'], since)
        self.assertEqual(fleet['until'], until)
        self.assertEqual(fleet['counts'], {'primary': 0, 'fallback': 0, 'deviation': 0, 'unrecorded': 1})
        self.assertEqual(shown, ['ctx_new_after', 'ctx_in_win', 'ctx_old_1', 'ctx_old_2', 'ctx_old_3'])
        self.assertEqual(len(pages_fetched), 1)

        # A later ad-hoc single-run inspection must not hijack latest_audit() from the fleet audit.
        with patch('opena2a.daemon.orca.RuntimeReader.query', autospec=True, side_effect=orca):
            code, _, err = self.invoke('dispatch', 'audit', '--run', 'run_fixture', '--since', since, '--json')
        self.assertEqual((code, err), (0, ''))
        latest = latest_audit(self.conn)
        self.assertIsNone(latest['run'])
        self.assertEqual(latest['until'], until)

    def test_dispatch_audit_registered_runs_scope(self):
        from opena2a.daemon.orca import RegistryConfig, RuntimeReader
        from opena2a.router.dispatch_audit import reconcile

        self.prepare()
        seen_runs = []

        def orca(reader, *args, **kwargs):
            if args == ('status',):
                return {'runtime': {'state': 'ready', 'reachable': True, 'runtimeId': 'runtime_fixture'}}
            if args[1] == 'worker-list':
                run_id = args[args.index('--run') + 1]
                seen_runs.append(run_id)
                return {
                    'scope': {'source': 'flag', 'run': run_id},
                    'workers': [{'dispatchId': f'ctx_{run_id}', 'taskId': f'task_{run_id}',
                                 'runId': run_id, 'dispatchedAt': NOW}],
                    'page': {'hasMore': False, 'nextCursor': None},
                }
            self.fail(f'unexpected call: {args}')

        reader = RuntimeReader(RegistryConfig(None, 'local', None, b''), lambda *a, **k: '', b'', budget=60)
        with patch('opena2a.daemon.orca.RuntimeReader.query', autospec=True, side_effect=orca):
            result = reconcile(self.conn, reader, since=NOW, runs=('run_alpha', 'run_beta', 'run_alpha'))
        self.assertEqual(seen_runs, ['run_alpha', 'run_beta'])
        self.assertIsNone(result['run'])
        self.assertEqual(result['scope_kind'], 'registered_rootorcs')
        self.assertEqual(result['run_count'], 2)
        self.assertEqual(result['counts']['unrecorded'], 2)

    def test_dispatch_auto_launches_grok_worker_with_effort(self):
        (self.config / 'accounts.toml').write_text(
            '[[account]]\nid = "<grok-test>"\nagent = "grok"\nplan = "supergrokpro"\ngrok_account = "fixture-grok"\n',
            encoding='utf-8',
        )
        collect(
            self.conn,
            runner=lambda argv: 'You are logged in with grok.com.\n  * grok-4.7-build-fast (default)\n',
            agents=['grok'],
            now=NOW,
        )
        save_snapshot(self.conn, 5, [{
            'slug': 'grok-4-7-high', 'name': 'Fixture Grok 4.7 High',
            'evaluations': {'artificial_analysis_intelligence_index': 51.0},
            'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': 0.8}},
        }], NOW)
        _save_run(self.conn, 'grok-switch', NOW, ParseResult(active={'grok': '<grok-test>'}), None)
        _save_run(
            self.conn, 'orca', NOW,
            ParseResult(observations=[Observation('<grok-test>', 'grok', 'default', 'weekly', 12.0, RESET, NOW)]),
            None,
        )
        self.enterContext(patch('opena2a.cli_dispatch._clock', return_value=(NOW, date(2030, 1, 1))))
        receipt = {
            'dispatchId': 'ctx_grok_auto', 'taskId': 'task_grok_auto', 'runId': 'run_fixture',
            'state': 'ready', 'agent': 'grok', 'model': 'grok-4.7-build-fast', 'effort': 'high',
        }
        with (patch.dict(os.environ, {'ORCA_TERMINAL_HANDLE': ''}),
              patch('opena2a.cli_dispatch.call_orca', return_value=receipt) as orca):
            code, out, err = self.invoke(
                'dispatch', '--role', 'worker', '--task', 'implement',
                '--', '--worktree', 'current', '--spec', 'Fixture grok task',
            )
        self.assertEqual((code, err), (0, ''))
        self.assertIn('dispatched ctx_grok_auto', out)
        argv = orca.call_args.args[0]
        self.assertEqual(
            argv,
            ['orca', 'orchestration', 'worker-start', '--agent', 'grok', '--model', 'grok-4.7-build-fast',
             '--effort', 'high', '--worktree', 'current', '--spec', 'Fixture grok task', '--json'],
        )
