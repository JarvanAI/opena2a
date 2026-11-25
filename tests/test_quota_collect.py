from dataclasses import replace
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from opena2a.quota import collect
from opena2a.quota.accounts import Account
from opena2a.runner import CommandError
from opena2a.store import open_db

FIXTURES = Path(__file__).parent / 'fixtures' / 'quota'
NOW = '2026-09-09T12:00:00Z'
CODEX = Account('<codex-a>', 'codex', 'plus', 'fixture-profile-a', None, True)
CODEX_B = replace(CODEX, id='<codex-b>', source_key='fixture-profile-b')
GROK = Account('<grok-a>', 'grok', None, 'fixture-grok-id', None, True)
GROK_B = replace(GROK, id='<grok-b>', source_key='fixture-grok-unused')
AGY = Account('<agy-a>', 'antigravity', 'pro', 'fixture-agy-a', None, True)
AGY_B = replace(AGY, id='<agy-b>', source_key='fixture-agy-b')


class CollectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.conn = open_db(root / 'test.sqlite')
        self.addCleanup(self.conn.close)
        self.home = root / 'codex'
        self.calls = []
        self.orca_patch = patch.object(collect, 'orca_command', return_value=['orca-test', 'account', 'list', '--json'])
        self.orca_patch.start()
        self.addCleanup(self.orca_patch.stop)

    def cache(self, account, at):
        path = self.home / 'accounts' / 'profiles' / account.source_key / 'usage.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        sample = (FIXTURES / 'codex-auth-usage.json').read_text(encoding='utf-8')
        path.write_text(sample.replace('2026-09-09T10:00:00+08:00', at), encoding='utf-8')
        (self.home / 'accounts' / 'current_profile').write_text(account.source_key, encoding='utf-8')

    def run_command(self, argv, *, timeout):
        self.assertEqual(timeout, 120)
        self.calls.append(argv)
        if argv[0] == 'agy-auth':
            raise CommandError('timeout')
        if argv[0] == 'codex-auth':
            return 'fixture output to discard'
        if argv[0] == 'grok-switch':
            self.assertEqual(argv, ['grok-switch', 'list', '--json', '--offline'])
            return '{"activeAccountId":"fixture-grok-id","quotas":{}}'
        return (FIXTURES / 'orca-account-list.json').read_text(encoding='utf-8')

    def run_collect(self, accounts, sources=None):
        return collect.collect_quota(
            self.conn, accounts=accounts, runner=self.run_command, now=NOW,
            sources=sources, codex_home=self.home,
        )

    def observe(self, source, at, used, reset=None, account=CODEX):
        with self.conn:
            run = self.conn.execute(
                'INSERT INTO quota_runs(source, started_at, ok) VALUES (?, ?, 1)', (source, NOW),
            ).lastrowid
            self.conn.execute(
                'INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (run, account.id, account.agent, 'default', 'weekly', used, reset, at),
            )
        return run

    def test_one_source_failure_does_not_stop_others(self):
        result = self.run_collect([GROK], ['agy-auth', 'orca', 'grok-switch'])
        self.assertEqual(result.statuses, {'agy-auth': 'timeout', 'grok-switch': 'ok', 'orca': 'ok'})
        self.assertEqual([call[0] for call in self.calls], ['agy-auth', 'grok-switch', 'orca-test'])
        rows = self.conn.execute('SELECT source, ok, error FROM quota_runs ORDER BY id').fetchall()
        self.assertEqual(list(map(tuple, rows)), [
            ('agy-auth', 0, 'timeout'), ('grok-switch', 1, None), ('orca', 1, None),
        ])

    def test_active_from_switch_tools_feeds_orca(self):
        self.cache(CODEX_B, '2026-09-09T11:55:00Z')
        self.run_collect([CODEX, CODEX_B], ['orca', 'codex-auth'])
        rows = self.conn.execute(
            "SELECT account FROM quota_observations JOIN quota_runs ON id = run_id WHERE source = 'orca'",
        ).fetchall()
        self.assertEqual([row[0] for row in rows], [CODEX_B.id])

    def test_active_snapshot_survives_no_data_and_ignores_orca_inference(self):
        accounts = [CODEX, CODEX_B, GROK]
        self.run_collect(accounts, ['orca'])
        self.observe('codex-log', NOW, 42, account=CODEX_B)
        self.assertTrue(hasattr(collect, 'latest_active'))
        self.assertIsNone(collect.latest_active(self.conn, accounts, NOW)['codex'].account)

        current = self.home / 'accounts' / 'current_profile'
        current.parent.mkdir(parents=True)
        current.write_text(CODEX.source_key, encoding='utf-8')
        result = self.run_collect(accounts, ['codex-auth', 'grok-switch'])
        self.assertEqual(result.statuses['codex-auth'], 'no_data')
        newer_quota = self.observe('codex-auth', NOW, 19, account=CODEX_B)
        # The newer quota belongs to a separate, older attempt with no activation.
        with self.conn:
            self.conn.execute("UPDATE quota_runs SET started_at = '2026-09-09T11:58:00Z' WHERE id = ?", (newer_quota,))
        route = collect.latest_active(self.conn, accounts, NOW)
        self.assertEqual((route['codex'].account, route['codex'].status), (CODEX.id, 'known'))
        self.assertEqual((route['grok'].account, route['grok'].status), (GROK.id, 'known'))
        self.assertNotIn(CODEX.source_key, repr(list(self.conn.iterdump())))

    def test_active_snapshot_latest_attempt_wins(self):
        accounts = [AGY, AGY_B]

        def run(entries):
            def runner(*args, **kwargs):
                if entries is None:
                    raise CommandError('timeout')
                return json.dumps({'schema_version': 1, 'data': {'accounts': entries}})

            collect.collect_quota(self.conn, accounts=accounts, runner=runner, now=NOW, sources=['agy-auth'])

        active = {'id': AGY.source_key, 'active': True}
        run([active])
        self.assertTrue(hasattr(collect, 'latest_active'))
        known = collect.latest_active(self.conn, accounts, NOW)['antigravity']
        self.assertEqual((known.account, known.observed_at, known.status), (AGY.id, NOW, 'known'))
        stale = collect.latest_active(self.conn, accounts, '2026-09-09T12:11:00Z')['antigravity']
        self.assertEqual((stale.account, stale.status), (AGY.id, 'stale'))
        self.assertEqual(collect.latest_active(self.conn, [AGY_B], NOW)['antigravity'].status, 'unknown')
        self.assertEqual(collect.latest_active(self.conn, [replace(AGY, tracked=False)], NOW)['antigravity'].status, 'unknown')
        for entries in ([], None, [active, {'id': AGY_B.source_key, 'active': True}],
                        [active, {'id': 'fixture-unknown', 'active': True}]):
            run(entries)
            unknown = collect.latest_active(self.conn, accounts, NOW)['antigravity']
            self.assertEqual((unknown.account, unknown.status), (None, 'unknown'))

    def test_grok_offline_active_feeds_orca_and_inactive_warns(self):
        result = self.run_collect([GROK, GROK_B], ['orca', 'grok-switch'])
        self.assertEqual(
            [warning for warning in result.warnings if warning.startswith('grok_inactive_untracked')],
            ['grok_inactive_untracked:<grok-b>'],
        )
        self.assertEqual(result.statuses['grok-switch'], 'ok')
        rows = {row.account: row for row in collect.latest_quota(self.conn, [GROK, GROK_B], NOW)}
        self.assertEqual(rows[GROK.id].source, 'orca')
        self.assertEqual(rows[GROK_B.id].status, 'no_data')

    def test_grok_offline_collection_uses_only_active_metadata(self):
        def runner(argv, *, timeout):
            self.assertEqual(argv, ['grok-switch', 'list', '--json', '--offline'])
            return (FIXTURES / 'grok-switch-list.json').read_text(encoding='utf-8')

        result = collect.collect_quota(
            self.conn, accounts=[GROK], runner=runner, now=NOW,
            sources=['grok-switch'], codex_home=self.home,
        )
        self.assertEqual(result.statuses, {'grok-switch': 'ok'})
        self.assertEqual(result.counts, {'grok-switch': 0})

    def test_latest_prefers_newest_then_source_priority(self):
        self.observe('orca', '2026-09-09T11:56:00Z', 30)
        self.observe('codex-log', '2026-09-09T11:57:00Z', 40)
        self.observe('codex-auth', '2026-09-09T11:57:00Z', 50)
        row, = collect.latest_quota(self.conn, [CODEX], NOW)
        self.assertEqual((row.used_percent, row.source), (40, 'codex-log'))

    def test_stale_and_reset_passed_flags(self):
        self.observe('orca', '2026-09-09T11:40:00Z', 30, '2026-09-09T11:50:00Z')
        row, = collect.latest_quota(self.conn, [CODEX], NOW)
        self.assertEqual(row.age_minutes, 20)
        self.assertEqual(row.flags, ('stale', 'reset_passed'))

    def test_untracked_and_no_data_rows(self):
        self.observe('orca', '2026-09-09T11:55:00Z', 30)
        rows = collect.latest_quota(self.conn, [replace(CODEX, tracked=False), CODEX_B], NOW)
        self.assertEqual([row.status for row in rows], ['untracked', 'no_data'])
        self.assertTrue(all(row.used_percent is None for row in rows))

    def record_runs(self, sources, started_at, *, ok=True):
        with self.conn:
            self.conn.executemany(
                'INSERT INTO quota_runs(source, started_at, ok, error) VALUES (?, ?, ?, ?)',
                ((source, started_at, ok, None if ok else 'timeout') for source in sources),
            )

    def test_needs_refresh_ignores_accounts_without_observations(self):
        self.record_runs(collect.SOURCES, '2026-09-09T11:55:00Z')
        row, = collect.latest_quota(self.conn, [CODEX], NOW)
        self.assertEqual(row.status, 'no_data')
        self.assertFalse(collect.needs_refresh(self.conn, now=NOW))

    def test_needs_refresh_when_one_source_is_stale(self):
        self.record_runs(collect.SOURCES, '2026-09-09T11:49:00Z')
        self.record_runs(['orca'], '2026-09-09T11:55:00Z')
        self.assertTrue(collect.needs_refresh(self.conn, now=NOW))
        self.record_runs(collect.SOURCES, '2026-09-09T11:50:00Z')
        self.assertFalse(collect.needs_refresh(self.conn, now=NOW))

    def test_needs_refresh_counts_failed_runs_as_attempted(self):
        self.record_runs(collect.SOURCES, '2026-09-09T11:55:00Z', ok=False)
        self.assertFalse(collect.needs_refresh(self.conn, now=NOW))

    def test_orca_command_never_bare_orca_on_linux(self):
        self.orca_patch.stop()
        with (
            patch.dict('os.environ', {}, clear=True),
            patch('sys.platform', 'linux'),
            patch('shutil.which', side_effect=lambda name: '/bin/orca' if name == 'orca' else None),
        ):
            self.assertIsNone(collect.orca_command())

    def test_codex_refresh_only_when_cache_old(self):
        self.cache(CODEX, '2026-09-09T11:55:00Z')
        self.run_collect([CODEX], ['codex-auth'])
        self.assertEqual(self.calls, [])
        self.cache(CODEX, '2026-09-09T11:40:00Z')
        self.run_collect([CODEX], ['codex-auth'])
        self.assertEqual(self.calls, [['codex-auth', 'refresh-usage', '--all']])

    def test_codex_log_plan_mismatch_skipped(self):
        self.cache(CODEX, '2026-09-09T11:55:00Z')
        sessions = self.home / 'sessions'
        sessions.mkdir()
        session = sessions / 'synthetic.jsonl'
        shutil.copyfile(FIXTURES / 'codex-session-old.jsonl', session)
        timestamp = datetime.fromisoformat(NOW).timestamp()
        os.utime(session, (timestamp, timestamp))
        result = self.run_collect([CODEX], ['codex-auth', 'codex-log'])
        self.assertIn('codex_log_plan_mismatch', result.warnings)
        self.assertEqual(result.counts['codex-log'], 0)

    def test_latest_credits_selects_most_recent(self):
        self.cache(CODEX, '2026-09-09T11:55:00Z')
        self.run_collect([CODEX], ['orca', 'codex-auth'])
        credits, = collect.latest_credits(self.conn)
        self.assertEqual((credits.account, credits.available, credits.expiries), (CODEX.id, 2, ()))

    def test_reset_credits_prefer_priority_and_recent_expiries(self):
        expiries = ('2026-09-19T11:50:00Z',)

        def record(source, at, available, expiries=()):
            with self.conn:
                run = self.conn.execute(
                    'INSERT INTO quota_runs(source, started_at, ok) VALUES (?, ?, 1)', (source, at),
                ).lastrowid
                self.conn.execute(
                    'INSERT INTO reset_credits VALUES (?, ?, ?, ?, ?)',
                    (run, CODEX.id, at, available, json.dumps(expiries)),
                )

        record('orca', '2026-09-09T11:50:00Z', 3, expiries)
        record('codex-auth', '2026-09-09T11:50:00Z', 2)
        item, = collect.latest_credits(self.conn)
        self.assertEqual((item.available, item.expiries), (3, expiries))
        record('codex-auth', '2026-09-09T12:00:00Z', 1)
        item, = collect.latest_credits(self.conn)
        self.assertEqual((item.available, item.expiries), (1, expiries))
        record('codex-auth', '2026-09-09T12:01:00Z', 4)
        item, = collect.latest_credits(self.conn)
        self.assertEqual((item.available, item.expiries), (4, ()))
        item, = collect.latest_credits(self.conn, max_age_minutes=11)
        self.assertEqual((item.available, item.expiries), (4, expiries))
