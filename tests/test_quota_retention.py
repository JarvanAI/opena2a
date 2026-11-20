from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from opena2a.quota.accounts import Account
from opena2a.quota.collect import _save_run, latest_active, latest_credits, latest_quota
from opena2a.quota.model import Observation, ParseResult, ResetCredits
from opena2a.store import open_db

ACCOUNT = Account('<fixture>', 'codex', None, 'fixture-profile', None, True)
NOW = '2031-03-01T12:00:00Z'
OLD = '2030-11-01T12:00:00Z'
OLD_LATEST = '2030-12-01T12:00:00Z'
RECENT = '2031-03-01T11:30:00Z'
RESET = '2031-03-07T12:00:00Z'


def observation(at, used, period='weekly'):
    return Observation(ACCOUNT.id, ACCOUNT.agent, 'default', period, used, RESET, at)


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'db.sqlite'
        self.conn = self.enterContext(closing(open_db(self.path)))

    def test_concurrent_replays_keep_one_observation_and_both_runs(self):
        barrier = Barrier(2)

        def replay():
            with closing(open_db(self.path)) as conn:
                barrier.wait(3)
                _save_run(conn, 'codex-auth', NOW, ParseResult([observation(RECENT, 12)]), None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(replay) for _ in range(2)]
            for attempt in attempts:
                attempt.result(timeout=5)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_observations').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_runs').fetchone()[0], 2)
        _save_run(self.conn, 'codex-auth', NOW, ParseResult([observation(NOW, 12)]), None)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_observations').fetchone()[0], 2)

    def seed(self):
        _save_run(self.conn, 'codex-auth', OLD, ParseResult([observation(OLD, 12)]), None)
        _save_run(self.conn, 'codex-auth', OLD_LATEST, ParseResult(
            [observation(OLD_LATEST, 16)], active={'codex': ACCOUNT.id},
        ), None)
        _save_run(self.conn, 'codex-auth', RECENT, ParseResult(
            [observation(RECENT, 30, '5h'), observation(NOW, 33, '5h')],
        ), None)
        _save_run(self.conn, 'orca', OLD_LATEST, ParseResult(
            credits=[ResetCredits(ACCOUNT.id, OLD_LATEST, 1, (RESET,))],
        ), None)
        _save_run(self.conn, 'orca', NOW, ParseResult(), 'timeout')

    def test_pruning_preserves_latest_stale_and_forecast_evidence(self):
        from opena2a.quota.retention import prune_quota_history
        self.seed()
        before = latest_quota(self.conn, [ACCOUNT], NOW)
        before_active = latest_active(self.conn, [ACCOUNT], NOW)
        before_credits = latest_credits(self.conn)
        skipped = prune_quota_history(self.conn, accounts=[], now=NOW)
        self.assertEqual(skipped.observations, 0)
        result = prune_quota_history(self.conn, accounts=[ACCOUNT], now=NOW)
        self.assertEqual((result.observations, result.runs), (1, 1))
        self.assertEqual(latest_quota(self.conn, [ACCOUNT], NOW), before)
        self.assertEqual(latest_active(self.conn, [ACCOUNT], NOW), before_active)
        self.assertEqual(latest_credits(self.conn), before_credits)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_active_accounts').fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM quota_observations WHERE period='5h'").fetchone()[0], 2)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM quota_runs WHERE error='timeout'").fetchone()[0], 1)

    def test_pruning_and_report_can_share_wal_database(self):
        from opena2a.quota.retention import prune_quota_history
        self.seed()
        self.conn.execute('BEGIN')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_observations').fetchone()[0], 4)
        with closing(open_db(self.path)) as prune_conn:
            result = prune_quota_history(prune_conn, accounts=[ACCOUNT], now=NOW)
            self.assertEqual(result.observations, 1)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_observations').fetchone()[0], 4)
        self.conn.commit()
        with self.conn:
            self.conn.execute("INSERT INTO decisions VALUES ('fixture-route', ?, 'worker', 'code', 1, '{}')", (NOW,))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_observations').fetchone()[0], 3)
        self.assertEqual(self.conn.execute('PRAGMA foreign_key_check').fetchall(), [])
