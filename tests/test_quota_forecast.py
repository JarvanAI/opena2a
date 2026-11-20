import tempfile
from pathlib import Path
import unittest

from opena2a.quota.forecast import forecast, load_quota_rules, load_samples
from opena2a.store import open_db


def at(hour, minute=0):
    return f'2026-09-09T{hour:02d}:{minute:02d}:00Z'


class ForecastTests(unittest.TestCase):
    def setUp(self):
        self.rules = load_quota_rules()

    def test_exhausts_before_reset(self):
        result = forecast([(at(10), 40), (at(11), 52)], at(18), at(11), self.rules)
        self.assertEqual((result.status, result.rate_per_hour, result.exhausts_at),
                         ('exhausts_before_reset', 12.0, at(15)))

    def test_lasts_to_reset_unused(self):
        result = forecast([(at(10), 40), (at(11), 46)], at(16), at(11), self.rules)
        self.assertEqual((result.status, result.unused_at_reset), ('lasts_to_reset', 24.0))

    def test_cuts_at_reset_drop(self):
        samples = [(at(8), 90), (at(9), 95), (at(10), 3), (at(11), 6)]
        result = forecast(samples, None, at(11), self.rules)
        self.assertEqual((result.status, result.rate_per_hour, result.sample_count), ('exhausts', 3.0, 2))

    def test_insufficient_single_sample(self):
        result = forecast([(at(11), 12)], None, at(11), self.rules)
        self.assertEqual((result.status, result.sample_count), ('insufficient', 1))

    def test_insufficient_short_span(self):
        result = forecast([(at(10, 50), 10), (at(11), 20)], None, at(11), self.rules)
        self.assertEqual((result.status, result.basis_minutes), ('insufficient', 10.0))

    def test_idle_flat(self):
        result = forecast([(at(10), 20), (at(11), 20)], None, at(11), self.rules)
        self.assertEqual(result.status, 'idle')
        self.assertEqual(result.rate_per_hour, 0.0)

    def test_exhausted_at_100(self):
        result = forecast([(at(11), 100)], at(10), at(11), self.rules)
        self.assertEqual(result.status, 'exhausted')

    def test_ignores_samples_older_than_lookback(self):
        result = forecast([(at(7), 20), (at(9), 25), (at(11), 45)], None, at(11), self.rules)
        self.assertEqual((result.rate_per_hour, result.sample_count), (10.0, 2))

    def test_reset_passed(self):
        result = forecast([(at(11), 20)], at(11), at(11), self.rules)
        self.assertEqual(result.status, 'reset_passed')

    def test_load_samples_dedups_same_time(self):
        with tempfile.TemporaryDirectory() as directory:
            conn = open_db(Path(directory) / 'sample.sqlite')
            try:
                with conn:
                    for source, at_time, used in (
                        ('orca', at(11), 55), ('orca', at(8), 10),
                        ('codex-auth', at(11), 70), ('codex-auth', at(10), 30),
                    ):
                        run = conn.execute(
                            'INSERT INTO quota_runs(source, started_at, ok) VALUES (?, ?, 1)', (source, at_time),
                        ).lastrowid
                        conn.execute(
                            'INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                            (run, '<codex>', 'codex', 'default', 'weekly', used, None, at_time),
                        )
                result = load_samples(conn, '<codex>', 'default', 'weekly', at(9))
            finally:
                conn.close()
        self.assertEqual(result, [(at(10), 30), (at(11), 55)])
