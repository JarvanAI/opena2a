from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from opena2a.quota.cache_stats import collect_cache_stats, hit_rate, parse_daily, summarize
from opena2a.store import open_db

FIXTURE = Path(__file__).parent / 'fixtures' / 'quota' / 'agentsview-daily.json'


class CacheStatsTests(unittest.TestCase):
    def test_hit_rate_formula(self):
        self.assertEqual(hit_rate(10, 85, 5), 0.85)

    def test_zero_denominator_none(self):
        self.assertIsNone(hit_rate(0, 0, 0))

    def test_parse_ignores_projects_and_machines(self):
        rows = parse_daily(json.loads(FIXTURE.read_text(encoding='utf-8')))
        self.assertEqual(len(rows), 3)
        self.assertNotIn('secret-project', repr(rows))
        self.assertNotIn('secret-machine', repr(rows))

    def test_upsert_same_day_replaces(self):
        sample = FIXTURE.read_text(encoding='utf-8')
        calls = []
        now = '2026-09-10T12:00:00Z'
        since = datetime.fromisoformat(now).astimezone().date() - timedelta(days=1)

        def runner(argv, *, timeout):
            calls.append((argv, timeout))
            return sample if len(calls) == 1 else sample.replace('"inputTokens": 10', '"inputTokens": 15')

        with tempfile.TemporaryDirectory() as tmp:
            conn = open_db(Path(tmp) / 'test.sqlite')
            try:
                collect_cache_stats(conn, runner=runner, days=2, now=now)
                collect_cache_stats(conn, runner=runner, days=2, now=now)
                rows = conn.execute('SELECT input_tokens FROM cache_stats ORDER BY date, model').fetchall()
            finally:
                conn.close()
        self.assertEqual([row[0] for row in rows], [15, 20, 4])
        self.assertEqual(calls[0], (
            ['agentsview', 'usage', 'daily', '--json', '--breakdown', '--since', since.isoformat(), '--no-sync'],
            120,
        ))

    def test_summarize_sorted_by_input(self):
        summary = summarize(parse_daily(json.loads(FIXTURE.read_text(encoding='utf-8'))))
        self.assertEqual([row['model'] for row in summary], ['fixture-alpha', 'fixture-beta'])
        self.assertEqual(summary[0], {
            'model': 'fixture-alpha', 'input_tokens': 14, 'cache_read_tokens': 130,
            'cache_write_tokens': 6, 'hit_rate': 130 / 150,
        })
