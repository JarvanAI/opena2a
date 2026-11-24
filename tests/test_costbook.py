from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.catalog.aa import save_snapshot
from opena2a.catalog.costbook import RateCard, Subscription, TaskUsage, calculate_costs, effective_cost_report
from opena2a.quota.collect import QuotaRow
from opena2a.router.records import record_finish, record_start
from opena2a.store import open_db
from opena2a.timeutil import format_utc, utc_now

NOW = utc_now('2030-03-10T12:00:00Z')
PLUS = '<codex-test>'
OTHER = '<codex-second>'


class CostFormulaTests(unittest.TestCase):
    def test_legacy_formulas(self):
        rates = RateCard(8, 2, 4, 20)
        usage = TaskUsage(100_000, 200_000, 50_000, 20_000, extra_cost=0.2)
        subscription = Subscription(monthly_price=40, quota_multiplier=2, baseline_tasks=50,
                                    baseline_api_budget=80, utilization=0.5, weight=0.8)
        costs = calculate_costs(rates=rates, usage=usage, subscription=subscription,
                                attributed_cash=60, successful_tasks=12)
        self.assertEqual(costs['M0'], {
            'monthly_price': 40, 'usd_per_million_tokens': {
                'uncached_input': 8, 'cache_read': 2, 'cache_write': 4, 'billed_output': 20,
            },
        })
        for method, expected in {'M1': 20, 'M2': 0.8, 'M3': 1, 'M4': 2, 'M5': 2.5, 'M6': 1.25, 'M7': 5}.items():
            with self.subTest(method=method):
                self.assertAlmostEqual(costs[method], expected)
        measured = calculate_costs(subscription=subscription, measured_tasks=10)
        self.assertEqual((measured['M2'], measured['M3']), (4, 5))

    def test_missing_inputs_and_explicit_zero_price(self):
        costs = calculate_costs(subscription=Subscription(monthly_price=0, quota_multiplier=2),
                                rates=RateCard(uncached_input=0), usage=TaskUsage(100),
                                attributed_cash=0, successful_tasks=1)
        self.assertEqual((costs['M1'], costs['M4'], costs['M5'], costs['M7']), (0, 0, 0, 0))
        self.assertIsNone(costs['M2'])
        self.assertIsNone(costs['M6'])
        no_capacity = calculate_costs(subscription=Subscription(monthly_price=0, quota_multiplier=2,
                                                                baseline_api_budget=50, utilization=0),
                                      measured_tasks=0, benchmark_cost=2, attributed_cash=10,
                                      successful_tasks=0)
        self.assertIsNone(no_capacity['M2'])
        self.assertIsNone(no_capacity['M6'])
        self.assertIsNone(no_capacity['M7'])
        self.assertIsNone(calculate_costs(rates=RateCard(uncached_input=1), usage=TaskUsage(100, cache_read=1))['M4'])


class CostReportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = root / 'config'
        self.config.mkdir()
        self.prices = self.config / 'purchase-prices.toml'
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(self.config), 'OPENA2A_DATA_DIR': str(root / 'data'),
        }))
        self.enterContext(patch('opena2a.catalog.costbook.utc_now', return_value=NOW))
        self.conn = self.enterContext(closing(open_db()))

    def facts(self, *, api_cost=2):
        save_snapshot(self.conn, 5, [{
            'slug': 'gpt-6-2-sol-high', 'name': 'Synthetic Sol 試用',
            'evaluations': {'artificial_analysis_intelligence_index': 50},
            'pricing': {'price_1m_input_tokens': 10, 'price_1m_output_tokens': 20},
            'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': api_cost}},
        }], '2030-03-01T00:00:00Z')

    def outcome(self, month, day, *, account=PLUS, points=5, model='gpt-6.2-sol', status='completed',
                rating=None, periods=('weekly',)):
        start = utc_now(f'2030-{month:02d}-{day:02d}T08:00:00Z')
        finished = start + timedelta(minutes=5)
        route = f'route-{account}-{month}-{day}'
        choice = {'candidate_id': 'selected', 'agent': 'codex', 'account': account, 'model': model,
                  'effort': 'high', 'quota': {'pool': 'default'}, 'worker': None}
        with self.conn:
            self.conn.execute('INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?)', (
                route, format_utc(start), 'worker', 'implement', 1,
                json.dumps({'primary': choice, 'fallbacks': []}),
            ))
        reset = format_utc(start.replace(hour=22))

        def readings(at, used):
            return [QuotaRow(account, 'codex', 'default', period, used, reset, format_utc(at),
                             'orca', 0, (), 'ok') for period in periods]

        record_start(self.conn, route, 'selected', format_utc(start), readings(start, 25))
        record_finish(self.conn, route, 'selected', format_utc(finished), readings(finished, 25 + points), status, rating)

    def report(self, **options):
        return effective_cost_report(self.conn, **options)

    def test_unconfigured_reports_api_and_observations(self):
        self.facts()
        self.outcome(3, 2)
        row, = self.report()['rows']
        self.assertFalse(self.prices.exists())
        self.assertEqual(row['successful_tasks'], 1)
        self.assertEqual(row['costs']['M0']['usd_per_million_tokens']['billed_output'], 20)
        self.assertEqual(row['costs']['M4'], 2)
        self.assertTrue(all(row['costs'][method] is None for method in ('M1', 'M2', 'M6', 'M7')))

    def test_multi_account_costs_and_attribution_compare_to_api(self):
        self.facts()
        self.prices.write_text('''
[task_usage]
uncached_input = 200000
billed_output = 50000

[accounts."<codex-test>"]
monthly_price = 20
[accounts."<codex-test>".pools.default]
quota_multiplier = 2
baseline_api_budget = 40
utilization = 0.5

[accounts."<codex-second>"]
monthly_price = 40
''', encoding='utf-8')
        self.outcome(3, 2, periods=('5h', 'weekly'))
        self.outcome(3, 3, status='failed')
        self.outcome(3, 4, model='gpt-6.2-astra', rating='negative')
        self.outcome(2, 2)
        self.outcome(1, 2)  # Outside the selected months.
        self.outcome(3, 2, account=OTHER, points=10)
        rows = {(row['account'], row['model']): row for row in self.report(months=2)['rows']}
        plus = rows[PLUS, 'gpt-6.2-sol']
        other = rows[OTHER, 'gpt-6.2-sol']
        self.assertEqual(plus['capacity']['period'], 'weekly')
        self.assertAlmostEqual(plus['costs']['M2'], 20 / (20 * 31 / 7 * 0.5))
        self.assertEqual((plus['costs']['M1'], plus['costs']['M4'], plus['costs']['M6']), (10, 3, 1.5))
        self.assertEqual((plus['attempt_count'], plus['successful_tasks']), (3, 2))
        self.assertAlmostEqual(plus['costs']['M7'], (20 + 20 * 2 / 3) / 2)
        self.assertEqual(other['costs']['M7'], 40)
        self.assertEqual(plus['savings_vs_api']['M6'], 0.5)
        self.assertEqual(plus['cost_per_million_tokens']['M6'], 6)
        rejected = rows[PLUS, 'gpt-6.2-astra']
        self.assertEqual(rejected['successful_tasks'], 0)
        self.assertIsNone(rejected['costs']['M7'])
        self.assertAlmostEqual(rejected['attributed_cash'] + plus['attributed_cash'], 40)

    def test_zero_api_price_and_non_usd_price(self):
        self.facts(api_cost=0)
        self.outcome(3, 2)
        self.prices.write_text('[accounts."<codex-test>"]\nmonthly_price = 0\n', encoding='utf-8')
        row, = self.report()['rows']
        self.assertEqual((row['costs']['M2'], row['costs']['M4'], row['costs']['M7']), (0, 0, 0))
        self.assertIsNone(row['savings_vs_api']['M7'])
        self.facts()
        self.prices.write_text('''
[accounts."<codex-test>"]
monthly_price = 5
currency = "TWD"
[accounts."<codex-test>".pools.default]
quota_multiplier = 1
baseline_api_budget = 10
utilization = 1
''', encoding='utf-8')
        row, = self.report()['rows']
        self.assertEqual((row['currency'], row['costs']['M6'], row['costs']['M7']), ('TWD', 1, 5))
        self.assertIsNone(row['savings_vs_api']['M6'])
        self.assertIsNone(row['savings_vs_api']['M7'])

    def test_cli_uses_explicit_path_and_outputs_report(self):
        self.facts()
        self.outcome(3, 2, model='gpt-6.2-sol')
        cli_prices = self.config / 'synthetic.toml'
        cli_prices.write_text('[accounts."<codex-test>"]\nmonthly_price = 7\n', encoding='utf-8')
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(['models', 'cost', '--months', '1', '--prices', str(cli_prices), '--json'])
        self.assertEqual((code, stderr.getvalue()), (0, ''))
        self.assertIn('Synthetic Sol 試用', stdout.getvalue())
        output = json.loads(stdout.getvalue())
        self.assertEqual(output['months'], 1)
        self.assertIn('Artificial Analysis', output['attribution'])
        self.assertEqual(output['rows'][0]['costs']['M0']['monthly_price'], 7)
        table = io.StringIO()
        with redirect_stdout(table):
            self.assertEqual(main(['models', 'cost', '--prices', str(cli_prices)]), 0)
        self.assertIn('M7/success', table.getvalue())
        self.assertIn(PLUS, table.getvalue())


if __name__ == '__main__':
    unittest.main()
