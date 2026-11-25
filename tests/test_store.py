import contextlib
import io
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch

from opena2a.paths import config_dir, data_dir, db_path, read_secret
import opena2a.store as store_mod
from opena2a.store import BackupError, MIGRATIONS, StoreError, copy_database, open_db


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / 'data'
        self.config = self.root / 'config'
        env_patch = patch.dict(
            os.environ,
            {
                'OPENA2A_DATA_DIR': str(self.data),
                'OPENA2A_CONFIG_DIR': str(self.config),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_creates_private_files(self):
        self.assertEqual(data_dir(), self.data)
        self.assertEqual(config_dir(), self.config)
        self.assertEqual(db_path(), self.data / 'opena2a.sqlite')
        conn = open_db()
        self.addCleanup(conn.close)
        if os.name == 'posix':
            dir_mode = stat.S_IMODE(self.data.stat().st_mode)
            file_mode = stat.S_IMODE(db_path().stat().st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)
        journal = conn.execute('PRAGMA journal_mode').fetchone()[0]
        fk = conn.execute('PRAGMA foreign_keys').fetchone()[0]
        self.assertEqual(journal.lower(), 'wal')
        self.assertEqual(fk, 1)

    def test_migrations_idempotent(self):
        conn1 = open_db()
        conn1.close()
        conn2 = open_db()
        self.addCleanup(conn2.close)
        version = conn2.execute('PRAGMA user_version').fetchone()[0]
        self.assertEqual(version, len(MIGRATIONS))
        tables = {
            row['name']
            for row in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertTrue({
            'aa_snapshots',
            'aa_models',
            'aa_requests',
            'inventory_runs',
            'inventory_models',
            'label_history',
        }.issubset(tables))

    def test_newer_schema_refused(self):
        conn = open_db()
        conn.execute('PRAGMA user_version = 99')
        conn.commit()
        conn.close()
        with self.assertRaises(StoreError) as ctx:
            open_db()
        self.assertEqual(ctx.exception.code, 'schema_newer')

    def test_copy_refuses_existing_target(self):
        conn = open_db()
        conn.close()
        target = self.root / 'backup.sqlite'
        target.write_text('existing', encoding='utf-8')
        with self.assertRaises(BackupError) as ctx:
            copy_database(db_path(), target)
        self.assertEqual(ctx.exception.code, 'target_exists')

    def test_copy_database_succeeds_and_checks_errors(self):
        conn = open_db()
        conn.execute(
            'INSERT INTO aa_requests (at, status) VALUES (?, ?)',
            ('2026-11-19T00:00:00Z', 200),
        )
        conn.commit()
        conn.close()

        target = self.root / 'copied.sqlite'
        copy_database(db_path(), target)
        copied = sqlite3.connect(target)
        self.addCleanup(copied.close)
        rows = copied.execute('SELECT at, status FROM aa_requests').fetchall()
        self.assertEqual(rows, [('2026-11-19T00:00:00Z', 200)])

        with self.assertRaises(BackupError) as ctx:
            copy_database(db_path(), db_path())
        self.assertEqual(ctx.exception.code, 'same_file')

        with self.assertRaises(BackupError) as ctx:
            copy_database(self.root / 'missing.sqlite', self.root / 'out.sqlite')
        self.assertEqual(ctx.exception.code, 'not_found')

    def test_read_secret(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('AA_API_KEY', None)
            self.assertIsNone(read_secret('AA_API_KEY'))

            self.config.mkdir(parents=True, exist_ok=True)
            (self.config / 'secrets.env').write_text(
                '# c\n\nAA_API_KEY="x"\nOTHER=\'y\'\n',
                encoding='utf-8',
            )
            self.assertEqual(read_secret('AA_API_KEY'), 'x')
            self.assertEqual(read_secret('OTHER'), 'y')
            self.assertIsNone(read_secret('MISSING'))

            with patch.dict(os.environ, {'AA_API_KEY': 'from-env'}):
                self.assertEqual(read_secret('AA_API_KEY'), 'from-env')

    @unittest.skipUnless(os.name == 'posix', 'POSIX file permissions')
    def test_open_db_warns_on_wide_existing_data_dir_without_chmod(self):
        self.data.mkdir(parents=True, exist_ok=True)
        os.chmod(self.data, 0o755)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            conn = open_db()
        self.addCleanup(conn.close)
        self.assertIn('warning:', stderr.getvalue().lower())
        self.assertIn('0o700', stderr.getvalue())
        self.assertNotIn(str(self.data), stderr.getvalue())
        self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), 0o755)

    def test_copy_database_creates_partial_with_0600_before_backup(self):
        conn = open_db()
        conn.close()
        target = self.root / 'safe_copy.sqlite'
        seen_modes = []
        real_backup = store_mod._sqlite_backup

        def spy_backup(src, dst):
            self.assertTrue(dst.exists())
            seen_modes.append(stat.S_IMODE(dst.stat().st_mode))
            return real_backup(src, dst)

        with patch('opena2a.store._sqlite_backup', side_effect=spy_backup):
            copy_database(db_path(), target)

        if os.name == 'posix':
            self.assertEqual(seen_modes, [0o600])
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        else:
            self.assertEqual(len(seen_modes), 1)
            self.assertTrue(target.is_file())
        self.assertIn('0600', copy_database.__doc__ or '')

    def test_read_secret_supports_export_and_inline_comments(self):
        with patch.dict(os.environ, {}, clear=False):
            for key in ('K_EXPORT', 'K_INLINE', 'K_QUOTED_HASH', 'K_SINGLE_HASH', 'K_EMPTY'):
                os.environ.pop(key, None)
            self.config.mkdir(parents=True, exist_ok=True)
            (self.config / 'secrets.env').write_text(
                '\n'.join([
                    'export K_EXPORT=val1 # trailing comment',
                    'K_INLINE=val2 # another comment',
                    'export K_QUOTED_HASH="val#3" # keep hash inside quotes',
                    "K_SINGLE_HASH='val#4' # single quotes too",
                    'K_EMPTY= # only comment',
                ]) + '\n',
                encoding='utf-8',
            )
            self.assertEqual(read_secret('K_EXPORT'), 'val1')
            self.assertEqual(read_secret('K_INLINE'), 'val2')
            self.assertEqual(read_secret('K_QUOTED_HASH'), 'val#3')
            self.assertEqual(read_secret('K_SINGLE_HASH'), 'val#4')
            self.assertIsNone(read_secret('K_EMPTY'))

    def test_migration_2_creates_tables(self):
        with patch.object(store_mod, 'MIGRATIONS', MIGRATIONS[:2]):
            conn = open_db()
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 2)
        tables = {row['name'] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({'quota_runs', 'quota_observations', 'reset_credits', 'cache_stats'}.issubset(tables))

    def test_v1_db_upgrades_and_keeps_data(self):
        with patch.object(store_mod, 'MIGRATIONS', MIGRATIONS[:1]):
            conn = open_db()
            conn.execute(
                'INSERT INTO aa_snapshots (fetched_at, ii_version, model_count) VALUES (?, ?, ?)',
                ('2026-11-19T00:00:00Z', 5, 1),
            )
            conn.commit()
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 1)
            conn.close()
        conn = open_db()
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], len(MIGRATIONS))
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM aa_snapshots').fetchone()[0], 1)
        conn.execute("INSERT INTO quota_runs (source, started_at, ok) VALUES ('orca', '2026-11-20T00:00:00Z', 1)")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO quota_observations VALUES (1, '<a>', 'codex', 'default', 'daily', 1.0, NULL, 'x')"
            )

    def test_migration_3_adds_warnings_and_keeps_data(self):
        with patch.object(store_mod, 'MIGRATIONS', MIGRATIONS[:2]):
            with contextlib.closing(open_db()) as conn, conn:
                run = conn.execute(
                    "INSERT INTO quota_runs (source, started_at, ok) VALUES ('orca', '2026-09-09T12:00:00Z', 1)",
                ).lastrowid
                conn.execute(
                    "INSERT INTO quota_observations VALUES (?, '<a>', 'codex', 'default', 'weekly', 40, NULL, 'x')",
                    (run,),
                )
        with patch.object(store_mod, 'MIGRATIONS', MIGRATIONS[:3]):
            conn = open_db()
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 3)
        row = conn.execute(
            'SELECT source, warnings, account, used_percent FROM quota_runs JOIN quota_observations ON id = run_id',
        ).fetchone()
        self.assertEqual(tuple(row), ('orca', '[]', '<a>', 40))

    def test_migration_4_adds_routing_tables_and_keeps_p2_data(self):
        with patch.object(store_mod, 'MIGRATIONS', MIGRATIONS[:3]):
            with contextlib.closing(open_db()) as conn, conn:
                run = conn.execute(
                    'INSERT INTO quota_runs(source, started_at, ok, warnings) VALUES (?, ?, ?, ?)',
                    ('codex-auth', '2026-09-09T12:00:00Z', 1, '["window_unknown"]'),
                ).lastrowid
                conn.execute('INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)', (
                    run, '<codex-a>', 'codex', 'default', 'weekly', 23, None, '2026-09-09T12:00:00Z',
                ))
        with contextlib.closing(open_db()) as conn:
            self.assertGreaterEqual(conn.execute('PRAGMA user_version').fetchone()[0], 4)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({'quota_active_accounts', 'decisions', 'outcomes'} <= tables)
            self.assertEqual(conn.execute('SELECT count(*) FROM quota_active_accounts').fetchone()[0], 0)
            row = conn.execute('SELECT warnings, used_percent FROM quota_runs JOIN quota_observations ON id = run_id')
            self.assertEqual(tuple(row.fetchone()), ('["window_unknown"]', 23))

    def test_migration_5_collapses_identical_rows_and_preserves_v4_routes(self):
        now = '2031-01-01T12:00:00Z'
        with patch.object(store_mod, 'MIGRATIONS', MIGRATIONS[:4]):
            with contextlib.closing(open_db()) as conn, conn:
                for _ in range(2):
                    run = conn.execute(
                        "INSERT INTO quota_runs(source, started_at, ok) VALUES ('orca', ?, 1)", (now,),
                    ).lastrowid
                    conn.execute(
                        "INSERT INTO quota_observations VALUES (?, '<test>', 'codex', 'default', '5h', 20, NULL, ?)",
                        (run, now),
                    )
                conn.execute("INSERT INTO decisions VALUES ('fixture-route', ?, 'worker', 'code', 1, '{}')", (now,))
                conn.execute(
                    "INSERT INTO outcomes VALUES ('fixture-route', 'worker', 'candidate', '<test>', 'default', "
                    "?, NULL, 'started', NULL, '[]', '[]')", (now,),
                )
        with contextlib.closing(open_db()) as conn:
            self.assertEqual([tuple(row) for row in conn.execute('SELECT run_id FROM quota_observations')], [(2,)])
            self.assertEqual(conn.execute('SELECT count(*) FROM quota_runs').fetchone()[0], 2)
            self.assertEqual(conn.execute('SELECT count(*) FROM decisions NATURAL JOIN outcomes').fetchone()[0], 1)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_migration_6_appends_daemon_events_and_deliveries(self):
        with patch.object(store_mod, 'MIGRATIONS', MIGRATIONS[:5]):
            with contextlib.closing(open_db()) as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 5)
        with contextlib.closing(open_db()) as conn:
            self.assertGreaterEqual(conn.execute('PRAGMA user_version').fetchone()[0], 6)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({'daemon_events', 'daemon_deliveries', 'daemon_session_health'} <= tables)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_p5_migration_preserves_in_flight_p4_receipts(self):
        with patch.object(store_mod, 'MIGRATIONS', MIGRATIONS[:6]):
            with contextlib.closing(open_db()) as conn, conn:
                conn.execute("""
                    INSERT INTO daemon_events(id, fingerprint, code, severity, scope, scope_key,
                        evidence, first_at, last_at)
                    VALUES ('evt_fixture', 'fingerprint', 'quota_limit', 'rootorc', 'account',
                        'key', 'fresh_quota', 'now', 'now')
                """)
                conn.execute("""
                    INSERT INTO daemon_deliveries(event_id, recipient_key, receipt_id, mail_status)
                    VALUES ('evt_fixture', 'recipient', 'receipt_fixture', 'accepted')
                """)
        with contextlib.closing(open_db()) as conn:
            self.assertGreater(conn.execute('PRAGMA user_version').fetchone()[0], 6)
            row = conn.execute('SELECT stage, receipt_id, mail_status FROM daemon_deliveries').fetchone()
            self.assertEqual(tuple(row), ('alert', 'receipt_fixture', 'accepted'))
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])


if __name__ == '__main__':
    unittest.main()
