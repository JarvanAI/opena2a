import tempfile
from contextlib import closing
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
        result = forecast([(at(10), 40), (at(11), 52)], at(18), at(11), self.rules, period=None)
        self.assertEqual((result.status, result.rate_per_hour, result.exhausts_at),
                         ('exhausts_before_reset', 12.0, at(15)))

    def test_lasts_to_reset_unused(self):
        result = forecast([(at(10), 40), (at(11), 46)], at(16), at(11), self.rules, period=None)
        self.assertEqual((result.status, result.unused_at_reset), ('lasts_to_reset', 24.0))

    def test_cuts_at_reset_drop(self):
        samples = [(at(8), 90), (at(9), 95), (at(10), 3), (at(11), 6)]
        result = forecast(samples, None, at(11), self.rules, period=None)
        self.assertEqual((result.status, result.rate_per_hour, result.sample_count), ('exhausts', 3.0, 2))

    def test_insufficient_single_sample(self):
        result = forecast([(at(11), 12)], None, at(11), self.rules, period=None)
        self.assertEqual((result.status, result.sample_count), ('insufficient', 1))

    def test_insufficient_short_span(self):
        result = forecast([(at(10, 50), 10), (at(11), 20)], None, at(11), self.rules, period=None)
        self.assertEqual((result.status, result.basis_minutes), ('insufficient', 10.0))

    def test_idle_flat(self):
        result = forecast([(at(10), 20), (at(11), 20)], None, at(11), self.rules, period=None)
        self.assertEqual(result.status, 'idle')
        self.assertEqual(result.rate_per_hour, 0.0)

    def test_exhausted_at_100(self):
        result = forecast([(at(11), 100)], at(12), at(11), self.rules, period=None)
        self.assertEqual(result.status, 'exhausted')

    def test_ignores_samples_older_than_lookback(self):
        result = forecast([(at(7), 20), (at(9), 25), (at(11), 45)], None, at(11), self.rules, period=None)
        self.assertEqual((result.rate_per_hour, result.sample_count), (10.0, 2))

    def test_reset_passed(self):
        result = forecast([(at(11), 20)], at(11), at(11), self.rules, period=None)
        self.assertEqual(result.status, 'reset_passed')

    def test_reset_passed_wins_over_exhausted(self):
        result = forecast([(at(11), 100)], at(10), at(11), self.rules, period=None)
        self.assertEqual(result.status, 'reset_passed')

    def test_recent_flat_wins_over_window_average(self):
        samples = [(at(0), 0), (at(1), 50), (at(8), 50), (at(9, 30), 50), (at(11), 50)]
        reset = '2026-09-16T00:00:00Z'
        result = forecast(samples, reset, at(11), self.rules, period='weekly')
        self.assertEqual(result.status, 'idle')
        self.assertEqual((result.rate_per_hour, result.basis_minutes, result.sample_count), (0.0, 180, 3))

    def test_recent_growth_uses_window_average(self):
        samples = [(at(0), 0), (at(1), 50), (at(8), 50), (at(9, 30), 50), (at(11), 51)]
        reset = '2026-09-16T00:00:00Z'
        result = forecast(samples, reset, at(11), self.rules, period='weekly')
        self.assertEqual(result.status, 'exhausts_before_reset')
        self.assertAlmostEqual(result.rate_per_hour, 51 / 11)
        self.assertEqual(result.basis_minutes, 11 * 60)

    def test_weekly_uses_window_average(self):
        samples = [(at(10, 45), 30), (at(11), 31)]
        reset = '2026-09-12T11:00:00Z'
        for period, elapsed_hours in (('weekly', 96), ('monthly', 648)):
            with self.subTest(period=period):
                result = forecast(samples, reset, at(11), self.rules, period=period)
                self.assertEqual(result.status, 'lasts_to_reset')
                self.assertAlmostEqual(result.rate_per_hour, 31 / elapsed_hours)
                self.assertEqual(result.basis_minutes, elapsed_hours * 60)

    def test_window_average_checks_elapsed_time_and_small_usage(self):
        reset = '2026-09-16T05:30:00Z'
        self.assertEqual(
            forecast([(at(11, 29), 10)], reset, at(11, 29), self.rules, period='weekly').status,
            'insufficient',
        )
        for used, status in ((0, 'idle'), (1, 'insufficient'), (2, 'lasts_to_reset')):
            with self.subTest(used=used):
                result = forecast([(at(11, 30), used)], reset, at(11, 30), self.rules, period='weekly')
                self.assertEqual(result.status, status)
                self.assertEqual(result.basis_minutes, 360)

    def test_one_point_step_is_insufficient(self):
        result = forecast([(at(10, 45), 90), (at(11), 91)], at(18), at(11), self.rules)
        self.assertEqual(result.status, 'insufficient')
        self.assertIsNone(result.rate_per_hour)

    def test_does_not_cut_at_drop_with_reset_time(self):
        samples = [(at(8), 10), (at(9), 9.5), (at(10), 8), (at(11), 10.5)]
        result = forecast(samples, at(12), at(11), self.rules)
        self.assertEqual((result.basis_minutes, result.status), (180, 'insufficient'))

    def test_load_samples_dedups_same_time(self):
        with tempfile.TemporaryDirectory() as directory:
            conn = open_db(Path(directory) / 'sample.sqlite')
            try:
                with conn:
                    for source, at_time, used in (
                        ('orca', at(11), 55), ('orca', at(8), 10), ('orca', at(10), 30),
                        ('codex-auth', at(11), 70), ('orca', at(11), 56),
                    ):
                        run = conn.execute(
                            'INSERT INTO quota_runs(source, started_at, ok) VALUES (?, ?, 1)', (source, at_time),
                        ).lastrowid
                        conn.execute(
                            'INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                            (run, '<codex>', 'codex', 'default', 'weekly', used, None, at_time),
                        )
                result = load_samples(conn, '<codex>', 'default', 'weekly', at(9), source='orca')
            finally:
                conn.close()
        self.assertEqual(result, [(at(10), 30), (at(11), 56)])

    def test_samples_from_previous_window_are_ignored(self):
        with tempfile.TemporaryDirectory() as directory, closing(open_db(Path(directory) / 'sample.sqlite')) as conn:
            with conn:
                run = conn.execute(
                    "INSERT INTO quota_runs(source, started_at, ok) VALUES ('orca', ?, 1)", (at(11),),
                ).lastrowid
                conn.executemany(
                    "INSERT INTO quota_observations VALUES (?, '<codex>', 'codex', 'default', '5h', ?, ?, ?)",
                    (
                        (run, 0.5, at(10), at(9)),
                        (run, 0, at(14, 55), at(10)),
                        (run, 1, at(15, 5), at(10, 30)),
                        (run, 1, at(15, 6), at(10, 45)),
                        (run, 2, at(15), at(11)),
                        (run, 2, None, at(11, 5)),
                    ),
                )
            result = load_samples(conn, '<codex>', 'default', '5h', at(9), source='orca', resets_at=at(15))
        self.assertEqual(result, [(at(10), 0), (at(10, 30), 1), (at(11), 2)])


class DaemonQuotaIntervalTests(unittest.TestCase):
    def test_inactive_interval_only_changes_daemon_scheduling(self):
        from opena2a.quota.forecast import load_quota_rules
        rules = load_quota_rules()
        self.assertEqual(rules.inactive_poll_minutes, 360)
        self.assertEqual(rules.age_minutes('agy-auth'), 180)
        self.assertEqual(rules.age_minutes('orca'), 30)
