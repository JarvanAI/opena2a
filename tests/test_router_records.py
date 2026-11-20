from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from opena2a.quota.collect import QuotaRow
from opena2a.store import open_db

from opena2a.router import records


BASE = datetime(2030, 1, 1, tzinfo=timezone.utc)


def at(minute):
    return (BASE + timedelta(minutes=minute)).strftime('%Y-%m-%dT%H:%M:%SZ')


def reading(account, pool, minute, used, *, period='weekly', source='orca', reset=500, flags=()):
    return QuotaRow(
        account, 'codex', pool, period, used, at(reset) if reset is not None else None,
        at(minute), source, 0.0, flags, 'ok',
    )


class FixtureDecision:
    def __init__(self, route_id):
        self.route_id = route_id

    def to_payload(self):
        return {
            'route_id': self.route_id, 'role': 'suborc', 'task_kind': 'design',
            'posture': 'normal', 'facts_as_of': None, 'excluded': [], 'warnings': [],
            'primary': {'candidate_id': 'c-1', 'account': '<one>', 'quota': {'pool': 'default'}, 'worker': None},
            'fallbacks': [{
                'candidate_id': 'c-2', 'account': '<two>', 'quota': {'pool': 'default'},
                'worker': {'candidate_id': 'c-3', 'account': '<one>', 'quota': {'pool': 'other'}},
            }],
        }


class RouteRecordsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.conn = self.enterContext(closing(open_db(Path(temp.name) / 'test.sqlite')))
        self.decision('r-one')

    def decision(self, route):
        records.save_decision(self.conn, FixtureDecision(route), at(0), 1)

    def outcomes(self):
        return self.conn.execute('SELECT * FROM outcomes ORDER BY target_role').fetchall()

    def test_report_fallback_and_paired_worker_have_independent_readings(self):
        start = [
            reading('<one>', 'default', 0, 20), reading('<two>', 'default', 0, 30),
            reading('<one>', 'other', 0, 40),
        ]
        end = [
            reading('<one>', 'default', 5, 22), reading('<two>', 'default', 5, 35),
            reading('<one>', 'other', 5, 48),
        ]
        for candidate in ('c-2', 'c-3'):
            records.record_start(self.conn, 'r-one', candidate, at(0), start)
            records.record_finish(self.conn, 'r-one', candidate, at(6), end, 'completed', 'positive')
        sub, worker = self.outcomes()
        self.assertEqual((sub['account'], sub['pool']), ('<two>', 'default'))
        self.assertEqual((worker['account'], worker['pool']), ('<one>', 'other'))
        self.assertEqual([delta.points for delta in records.load_task_deltas(
            self.conn, '<two>', 'default', at(-50), at(10),
        )], [5])
        self.assertEqual([delta.points for delta in records.load_task_deltas(
            self.conn, '<one>', 'other', at(-50), at(10),
        )], [8])

    def test_report_retries_keep_original_samples_and_reject_conflicts(self):
        original = records.record_start(self.conn, 'r-one', 'c-1', at(0), [reading('<one>', 'default', 0, 10)])
        retry = records.record_start(self.conn, 'r-one', 'c-1', at(5), [])
        self.assertEqual(original, retry)
        expected_conflicts = [
            ('candidate_conflict', records.record_start, ('r-one', 'c-2', at(5), [])),
            ('start_missing', records.record_finish, ('r-one', 'c-3', at(5), [], 'completed')),
            ('time_order', records.record_finish, ('r-one', 'c-1', at(-1), [], 'completed')),
        ]
        for code, function, args in expected_conflicts:
            with self.assertRaises(records.ReportError) as error:
                function(self.conn, *args)
            self.assertEqual(str(error.exception), code)
        original = records.record_finish(
            self.conn, 'r-one', 'c-1', at(5), [reading('<one>', 'default', 5, 15)], 'completed',
        )
        self.assertEqual(original, records.record_finish(self.conn, 'r-one', 'c-1', at(9), [], 'completed'))
        with self.assertRaisesRegex(records.ReportError, '^finish_conflict$'):
            records.record_finish(self.conn, 'r-one', 'c-1', at(9), [], 'failed')
        self.assertEqual(self.outcomes()[0]['finished_at'], at(5))

    def test_report_write_lock_returns_fixed_error(self):
        db = Path(self.conn.execute('PRAGMA database_list').fetchone()['file'])
        with closing(open_db(db)) as other:
            other.execute('BEGIN IMMEDIATE')
            self.conn.execute('PRAGMA busy_timeout = 1')
            with self.assertRaisesRegex(records.ReportError, '^report_busy$'):
                records.record_start(self.conn, 'r-one', 'c-1', at(0), [])

    def test_task_delta_skips_uncertain_windows(self):
        bad_pairs = [
            ({'flags': ('stale',)}, {}, 5, 15, 'completed'),
            ({}, {}, 0, 15, 'completed'),
            ({}, {'source': 'codex-log'}, 5, 15, 'completed'),
            ({}, {'reset': 515}, 5, 15, 'completed'),
            ({}, {'reset': None}, 5, 15, 'completed'),
            ({}, {'reset': 3}, 5, 15, 'completed'),
            ({}, {}, 5, 9, 'completed'),
            ({}, {}, 5, 15, 'failed'),
        ]
        for idx, (start_args, end_args, elapsed, used, status) in enumerate(bad_pairs, start=1):
            route = f'r-{idx}'
            self.decision(route)
            start = idx * 20
            records.record_start(self.conn, route, 'c-1', at(start), [
                reading('<one>', 'default', start, 10, **start_args),
            ])
            records.record_finish(self.conn, route, 'c-1', at(start + 6), [
                reading('<one>', 'default', start + elapsed, used, **end_args),
            ], status)
        self.assertEqual(records.load_task_deltas(self.conn, '<one>', 'default', at(-50), at(220)), [])
        self.assertEqual(len(self.outcomes()), len(bad_pairs))

    def test_refresh_failure_keeps_outcome_but_skips_affected_window(self):
        start = [
            reading('<one>', 'default', 0, 10, flags=('refresh_failed',)),
            reading('<one>', 'default', 0, 20, period='5h'),
        ]
        end = [
            reading('<one>', 'default', 5, 15),
            reading('<one>', 'default', 5, 24, period='5h'),
        ]
        records.record_start(self.conn, 'r-one', 'c-1', at(0), start)
        records.record_finish(self.conn, 'r-one', 'c-1', at(5), end, 'completed')
        self.assertIn('refresh_failed', self.outcomes()[0]['start_windows'])
        deltas = records.load_task_deltas(self.conn, '<one>', 'default', at(-50), at(6))
        self.assertEqual([(d.period, d.points, d.status) for d in deltas], [('5h', 4, 'shared_pool_unattributed')])

    def test_later_report_invalidates_overlapping_sample(self):
        records.record_start(self.conn, 'r-one', 'c-1', at(0), [reading('<one>', 'default', 0, 10)])
        records.record_finish(
            self.conn, 'r-one', 'c-1', at(6), [reading('<one>', 'default', 5, 15)], 'completed',
        )
        self.decision('r-two')
        records.record_start(self.conn, 'r-two', 'c-2', at(3), [])
        records.record_start(self.conn, 'r-two', 'c-3', at(3), [])
        self.assertEqual(len(records.load_task_deltas(self.conn, '<one>', 'default', at(-50), at(6))), 1)
        self.decision('r-three')
        records.record_start(self.conn, 'r-three', 'c-1', at(8), [reading('<one>', 'default', 4, 14)])
        self.assertEqual(records.load_task_deltas(self.conn, '<one>', 'default', at(-50), at(9)), [])

    def test_open_start_older_than_limit_stops_blocking_samples(self):
        records.record_start(self.conn, 'r-one', 'c-1', at(0), [])
        day = 24 * 60
        for i in range(3):
            route = f'r-sample-{i}'
            started = day - 50 + 10 * i
            self.decision(route)
            records.record_start(self.conn, route, 'c-1', at(started), [
                reading('<one>', 'default', started, 10, reset=day + 500),
            ])
            records.record_finish(self.conn, route, 'c-1', at(started + 5), [
                reading('<one>', 'default', started + 5, 15, reset=day + 500),
            ], 'completed')
        self.assertEqual(records.load_task_deltas(self.conn, '<one>', 'default', at(-50), at(day)), [])
        self.assertEqual([delta.points for delta in records.load_task_deltas(
            self.conn, '<one>', 'default', at(-50), at(day + 1),
        )], [5, 5, 5])

    def test_long_sample_checks_overlaps_before_lookback(self):
        records.record_start(self.conn, 'r-one', 'c-1', at(-100), [reading('<one>', 'default', -100, 10)])
        records.record_finish(self.conn, 'r-one', 'c-1', at(10), [reading('<one>', 'default', 9, 15)], 'completed')
        self.decision('r-conflict')
        records.record_start(self.conn, 'r-conflict', 'c-1', at(-90), [])
        records.record_finish(self.conn, 'r-conflict', 'c-1', at(-80), [], 'failed')
        self.assertEqual(records.load_task_deltas(self.conn, '<one>', 'default', at(0), at(12)), [])
