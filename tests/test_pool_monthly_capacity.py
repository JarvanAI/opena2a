from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.quota.collect import QuotaRow
from opena2a.quota.monthly_capacity import monthly_pool_capacity
from opena2a.router.records import record_finish, record_start
from opena2a.store import open_db
from opena2a.strategy_view import strategy_view
from opena2a.timeutil import format_utc, utc_now

NOW = '2030-03-10T12:00:00Z'
ACCOUNT = '<codex-test>'
RENDER_REVIEW = Path(__file__).resolve().parents[1] / 'skills/strategy-review/scripts/render_review.py'


class MonthlyCapacityTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = root / 'config'
        self.config.mkdir()
        self.data = root / 'data'
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(self.config), 'OPENA2A_DATA_DIR': str(self.data),
        }))
        self.conn = self.enterContext(closing(open_db()))

    def outcome(self, month, day, points, *, model='gpt-6.2-sol', effort='high', status='completed',
                start_hour=8, period='weekly', stale=False):
        start = utc_now(f'2030-{month:02d}-{day:02d}T{start_hour:02d}:00:00Z')
        finished = start + timedelta(minutes=5)
        reset = format_utc(start.replace(hour=22))
        route = f'route-{month}-{day}-{start_hour}-{model}-{effort}-{period}'
        choice = {
            'candidate_id': 'selected', 'agent': 'codex', 'account': ACCOUNT, 'model': model,
            'effort': effort, 'quota': {'pool': 'default'}, 'worker': None,
        }
        with self.conn:
            self.conn.execute(
                'INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?)',
                (route, format_utc(start), 'worker', 'implement', 1,
                 json.dumps({'primary': choice, 'fallbacks': []})),
            )
        before = QuotaRow(ACCOUNT, 'codex', 'default', period, 25, reset, format_utc(start), 'orca', 0,
                          ('stale',) if stale else (), 'ok')
        after = QuotaRow(ACCOUNT, 'codex', 'default', period, 25 + points, reset,
                         format_utc(finished), 'orca', 0, (), 'ok')
        record_start(self.conn, route, 'selected', format_utc(start), [before])
        record_finish(self.conn, route, 'selected', format_utc(finished), [after], status)

    def observation(self, at, used, *, source='orca', account=ACCOUNT, agent='codex',
                    period='weekly', reset=None, ok=True):
        with self.conn:
            run = self.conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, ?)',
                                    (source, at, ok)).lastrowid
            self.conn.execute('INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                              (run, account, agent, 'default', period, used, reset, at))
        return run

    def rows(self, **options):
        return monthly_pool_capacity(self.conn, now=NOW, **options)

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out), redirect_stderr(err),
            patch('opena2a.cli_quota.utc_now', return_value=utc_now(NOW)),
            patch('opena2a.strategy._clock', return_value=(NOW, utc_now(NOW).date())),
        ):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_monthly_vendor_cut_uses_median_and_prior_observed_month(self):
        for day, jan, mar in ((2, 1, 3), (3, 2, 4), (4, 5, 7)):
            self.outcome(1, day, jan)
            self.outcome(3, day, mar)
        self.observation('2030-03-02T12:00:00Z', 65)
        self.observation('2030-03-03T12:00:00Z', 80)
        self.observation('2030-03-03T13:00:00Z', 99, ok=False)
        self.observation('2030-03-11T12:00:00Z', 100)
        rows = {row['month']: row for row in self.rows(months=3)}
        self.assertEqual(set(rows), {'2030-01', '2030-03'})
        self.assertEqual(rows['2030-01']['estimated_tasks_per_window'], 50.0)
        self.assertEqual(rows['2030-01']['drift'], 'insufficient')
        self.assertEqual(rows['2030-03'], {
            'month': '2030-03', 'agent': 'codex', 'account': ACCOUNT, 'pool': 'default',
            'model': 'gpt-6.2-sol', 'effort': 'high', 'period': 'weekly',
            'sample_count': 3, 'median_points_per_task': 4, 'estimated_tasks_per_window': 25.0,
            'window_observation_count': 2, 'max_used_percent': 80.0,
            'previous_month_tasks_per_window': 50.0, 'capacity_change_percent': -50.0, 'drift': 'shrunk',
        })
        self.assertEqual(self.rows(months=1), [rows['2030-03']])

    def test_effort_model_and_period_are_independent_and_sparse_drift_is_insufficient(self):
        for month, points in ((2, 2), (3, 4)):
            self.outcome(month, 2, points)
        self.outcome(3, 3, 5, effort='medium')
        self.outcome(3, 4, 8, model='gpt-6.2-astra')
        self.outcome(3, 5, 2, period='5h')
        rows = {(row['model'], row['effort'], row['period']): row for row in self.rows(months=3)
                if row['month'] == '2030-03'}
        self.assertEqual({key: row['estimated_tasks_per_window'] for key, row in rows.items()}, {
            ('gpt-6.2-sol', 'high', 'weekly'): 25.0,
            ('gpt-6.2-sol', 'medium', 'weekly'): 20.0,
            ('gpt-6.2-astra', 'high', 'weekly'): 12.5,
            ('gpt-6.2-sol', 'high', '5h'): 50.0,
        })
        self.assertEqual({row['drift'] for row in rows.values()}, {'insufficient'})
        self.assertEqual(rows['gpt-6.2-sol', 'high', 'weekly']['previous_month_tasks_per_window'], 50.0)

    def test_expansion_and_threshold_are_classified_with_three_samples(self):
        for month, expanded, stable in ((2, 8, 4), (3, 4, 5)):
            for day in (2, 3, 4):
                self.outcome(month, day, expanded)
                self.outcome(month, day, stable, effort='medium', start_hour=10)
        self.assertEqual({row['effort']: (row['capacity_change_percent'], row['drift'])
                          for row in self.rows(months=1)}, {
            'high': (100.0, 'expanded'), 'medium': (-20.0, 'stable'),
        })

    def test_empty_and_pool_only_rows_exclude_private_accounts_and_unusable_deltas(self):
        self.assertEqual(self.rows(), [])
        self.observation('2030-03-05T12:00:00Z', 40)
        self.observation('2030-03-05T12:00:00Z', 75, account='private' + '@example.com')
        self.outcome(3, 2, 1, status='failed')
        self.outcome(3, 3, 1, stale=True)
        self.outcome(3, 4, 1, model='gpt-6.2-astra')
        self.outcome(3, 4, 1)
        row, = self.rows()
        self.assertEqual((row['account'], row['model'], row['effort'], row['drift']),
                         (ACCOUNT, None, None, 'insufficient'))
        self.assertEqual((row['sample_count'], row['median_points_per_task'], row['estimated_tasks_per_window']),
                         (0, None, None))
        self.assertEqual((row['window_observation_count'], row['max_used_percent']), (1, 40.0))
        render = runpy.run_path(str(RENDER_REVIEW))['render']
        text = render({'routes': [], 'quota_context': {'forecasts': [], 'monthly_capacity': [row]}})
        self.assertIn('容量样本不足', text)
        self.assertIn('40.0%', text)

    def test_cli_filters_json_and_table_without_account_configuration(self):
        self.outcome(3, 2, 4)
        self.outcome(3, 3, 4, model='gpt-6.2-astra')
        code, out, err = self.invoke('quota', 'capacity', '--months', '1', '--account', ACCOUNT,
                                     '--model', 'gpt-6.2-sol', '--json')
        self.assertEqual((code, err), (0, ''))
        row, = json.loads(out)['rows']
        self.assertEqual((row['account'], row['model'], row['estimated_tasks_per_window']),
                         (ACCOUNT, 'gpt-6.2-sol', 25.0))
        code, out, err = self.invoke('quota', 'capacity', '--model', 'gpt-6.2-astra')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(out.splitlines()[0].split(), [
            'MONTH', 'ACCOUNT', 'POOL', 'MODEL', 'EFFORT', 'PERIOD',
            'SAMPLES', 'PTS/TASK', 'EST.TASKS', 'MOM_CHANGE',
        ])
        self.assertIn('gpt-6.2-astra', out)
        self.assertNotIn('gpt-6.2-sol', out)

    def test_strategy_snapshot_diff_and_human_review_read_quota_context_from_legacy_baseline(self):
        (self.config / 'accounts.toml').write_text(
            '[[account]]\nid = "<codex-test>"\nagent = "codex"\nplan = "plus"\n'
            '[[account]]\nid = "<claude-test>"\nagent = "claude"\nplan = "pro"\n',
            encoding='utf-8',
        )
        expectations = self.config / 'strategy-expectations.toml'
        expectations.write_text(
            'version = 1\n[[expectation]]\nid = "fixture-pro-model"\nkind = "exclude"\nrole = "rootorc"\n'
            'task = "design"\nmodel = "claude/fable"\nplan = "pro"\norigin = "Human 2030-01-01"\n'
            'summary = "Fixture rule"\n',
            encoding='utf-8',
        )
        expectations.chmod(0o600)
        before = self.snapshot('legacy')
        folder = before.parent
        legacy = json.loads(before.read_text(encoding='utf-8'))
        legacy.pop('quota_context', None)
        lifecycle = legacy.pop('rule_lifecycle')
        before.write_text(json.dumps(legacy), encoding='utf-8')
        self.assertIsNone(strategy_view(folder).get('quota_context'))
        self.assertEqual(self.invoke('strategy', 'confirm', '--snapshot', before.name), (0, before.name + '\n', ''))
        code, out, err = self.invoke('strategy', 'check', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out), {**legacy['expectations'], 'rule_lifecycle': lifecycle})
        for month, points in ((2, 2), (3, 4)):
            for day in (2, 3, 4):
                self.outcome(month, day, points)
        reset = '2030-03-10T14:00:00Z'
        self.observation('2030-03-10T11:30:00Z', 80, source='codex-auth', period='5h', reset=reset)
        run = self.observation(NOW, 90, source='codex-auth', period='5h', reset=reset)
        with self.conn:
            self.conn.execute('INSERT INTO reset_credits VALUES (?, ?, ?, ?, ?)',
                              (run, ACCOUNT, NOW, 2, json.dumps([reset, '2030-03-09T14:00:00Z'])))
        self.observation(NOW, 20, account='<claude-test>', agent='claude', reset='2030-03-12T14:00:00Z')

        after = self.snapshot('current')
        current = json.loads(after.read_text(encoding='utf-8'))
        self.assertIn('quota_context', current)
        context = current['quota_context']
        forecasts = {row['account']: row for row in context['forecasts']}
        self.assertEqual(forecasts[ACCOUNT]['forecast_status'], 'exhausts_before_reset')
        self.assertEqual(forecasts[ACCOUNT]['rate_per_hour'], 20.0)
        self.assertEqual(forecasts[ACCOUNT]['exhausts_at'], '2030-03-10T12:30:00Z')
        self.assertEqual(forecasts[ACCOUNT]['used_percent'], 90)
        self.assertEqual(forecasts[ACCOUNT]['resets_at'], reset)
        self.assertEqual(forecasts[ACCOUNT]['valid_reset_credits'], 1)
        self.assertEqual(forecasts['<claude-test>']['forecast_status'], 'lasts_to_reset')
        self.assertGreater(forecasts['<claude-test>']['unused_at_reset'], 0)
        alert, = context['shrink_alerts']
        self.assertEqual(alert['capacity_change_percent'], -50.0)
        self.assertIn(alert, context['monthly_capacity'])
        self.assertEqual(strategy_view(folder)['quota_context'], context)
        code, out, err = self.invoke('strategy', 'diff', '--json')
        self.assertEqual((code, err), (0, ''))
        comparison = json.loads(out)
        self.assertEqual(comparison['quota_context'], {'before': None, 'after': context})
        self.assertEqual(comparison['baseline'], 'confirmed')
        code, out, err = self.invoke('strategy', 'diff')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('exhausts_before_reset', out)
        self.assertIn('20.0 pts/hour', out)
        self.assertIn('unused at reset', out)
        self.assertIn('-50.0%', out)

        report = runpy.run_path(str(RENDER_REVIEW))['render'](current, comparison)
        self.assertIn('exhausts_before_reset', report)
        self.assertIn('-50.0%', report)

    def snapshot(self, label):
        code, out, err = self.invoke('strategy', 'snapshot', '--label', label)
        self.assertEqual((code, err), (0, ''))
        return self.data / 'strategy' / out.strip()
