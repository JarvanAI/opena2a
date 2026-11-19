import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch

from opena2a.paths import config_dir, data_dir, db_path, read_secret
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


if __name__ == '__main__':
    unittest.main()
