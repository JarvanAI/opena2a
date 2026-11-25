from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.quota.accounts import load_accounts
from opena2a.quota.retention import prune_quota_history
from opena2a.store import open_db


class CliAccountsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, OPENA2A_CONFIG_DIR=str(self.root), OPENA2A_DATA_DIR=str(self.root)))
        self.config = self.root / 'accounts.toml'

    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main(['accounts', 'show', *args])
        return code, output.getvalue(), errors.getvalue()

    def test_accounts_show_projects_next_reset_when_source_fails(self):
        self.config.write_text('[[account]]\nid = "<fixture-codex>"\nagent = "codex"\n', encoding='utf-8')
        with closing(open_db()) as conn, conn:
            for period, observed, reset, used in (
                ('5h', '2031-04-30T23:00:00Z', '2031-05-01T00:00:00Z', 60),
                ('weekly', '2031-04-14T23:00:00Z', '2031-04-15T00:00:00Z', 23),
                ('monthly', '2031-02-26T23:00:00Z', '2031-02-27T00:00:00Z', 55),
                ('monthly', '2031-03-27T22:00:00Z', '2031-03-28T00:00:00Z', 41),
                ('monthly', '2031-03-27T23:00:00Z', '2031-03-28T00:00:00Z', 42),
                ('monthly', '2031-04-12T23:00:00Z', None, 31),
            ):
                run = conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, 1)',
                                   ('orca', observed)).lastrowid
                conn.execute('INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                             (run, '<fixture-codex>', 'codex', 'default', period, used, reset, observed))
            conn.execute('INSERT INTO quota_runs (source, started_at, ok, error) VALUES (?, ?, 0, ?)',
                         ('orca', '2031-05-01T11:00:00Z', 'timeout'))

        with closing(open_db()) as conn:
            prune_quota_history(conn, accounts=load_accounts(), now='2031-05-01T12:00:00Z')
        with patch('opena2a.timeutil.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2031, 5, 1, 12, tzinfo=timezone.utc)
            code, output, errors = self.invoke('--json')
            text_code, display, text_errors = self.invoke()
        self.assertEqual((code, errors, text_code, text_errors), (0, '', 0, ''))
        account, = json.loads(output)['accounts']
        windows = {window['period']: window for window in account['windows']}
        self.assertEqual({period: window['next_reset_at'] for period, window in windows.items()}, {
            '5h': '2031-05-01T15:00:00Z', 'weekly': '2031-05-06T00:00:00Z', 'monthly': '2031-05-25T00:00:00Z',
        })
        self.assertEqual({window['next_reset_source'] for window in windows.values()}, {'projected'})
        self.assertEqual(windows['monthly']['last_recorded_reset_at'], '2031-03-28T00:00:00Z')
        self.assertEqual(windows['monthly']['used_percent'], 31)
        self.assertRegex(display, r'2031-05-\d\d \d\d:\d\d [+-]\d\d:\d\d \(projected\)')

    def test_accounts_show_has_no_private_fields(self):
        source_value, profile_value = 'fixture-source-value', 'FixtureProfileABC'
        self.config.write_text(
            '[[account]]\nid = "<fixture-codex>"\nagent = "codex"\nplan = "plus"\n'
            f'codex_profile = "{source_value}"\nexpires = 2099-05-01\nrenews_on = 2099-04-30\n'
            '[[account]]\nid = "<fixture-agy>"\nagent = "antigravity"\nplan = "pro"\n'
            f'agy_account = "{source_value}"\nagyw_profile = "{profile_value}"\n'
            'paused_until = "2099-05-01"\nreserved_pools = ["gemini"]\n', encoding='utf-8'
        )
        with closing(open_db()) as conn, conn:
            run = conn.execute('INSERT INTO quota_runs (source, started_at, ok, warnings) VALUES (?, ?, 1, ?)',
                               ('codex-auth', '2099-04-28T12:00:00Z', json.dumps([profile_value]))).lastrowid
            conn.execute('INSERT INTO quota_active_accounts VALUES (?, ?, ?)', (run, 'codex', '<fixture-codex>'))
            conn.execute('INSERT INTO reset_credits VALUES (?, ?, ?, ?, ?)',
                         (run, '<fixture-codex>', '2099-04-28T12:00:00Z', 2, '["2099-05-01T00:00:00Z"]'))

        code, output, errors = self.invoke('--json')
        text_code, display, text_errors = self.invoke()
        self.assertEqual((code, errors, text_code, text_errors), (0, '', 0, ''))
        for private in (source_value, profile_value, 'source_key', 'codex_profile', 'agy_account',
                        'agyw_profile', 'reserved_pools'):
            self.assertTrue(private not in output and private not in display)
        codex, agy = json.loads(output)['accounts']
        self.assertEqual(codex['id'], '<fixture-codex>')
        self.assertEqual(codex['plan'], 'plus')
        self.assertIs(codex['active'], True)
        self.assertEqual(codex['expires'], '2099-05-01')
        self.assertEqual(codex['renews_on'], '2099-04-30')
        self.assertEqual(codex['reset_credits']['available'], 2)
        self.assertEqual(codex['reset_credits']['expiries'], ['2099-05-01T00:00:00Z'])
        self.assertEqual(agy['status'], 'paused')
        self.assertEqual(agy['paused_until'], '2099-05-01')
        self.assertIsNone(agy['active'])
        self.assertIsNone(agy['renews_on'])

    @unittest.skipUnless(hasattr(time, 'tzset'), 'requires process-local timezone configuration')
    def test_accounts_show_uses_local_text_times_and_keeps_json_utc(self):
        self.config.write_text('[[account]]\nid = "<fixture-codex>"\nagent = "codex"\n', encoding='utf-8')
        observed, reset, expires = '2031-05-01T11:58:00Z', '2031-05-01T18:00:00Z', '2031-05-02T16:00:00Z'
        with closing(open_db()) as conn, conn:
            run = conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, 1)',
                               ('orca', observed)).lastrowid
            conn.execute('INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                         (run, '<fixture-codex>', 'codex', 'default', '5h', 40, reset, observed))
            conn.execute('INSERT INTO reset_credits VALUES (?, ?, ?, ?, ?)',
                         (run, '<fixture-codex>', observed, 1, json.dumps([expires])))

        self.addCleanup(time.tzset)
        self.enterContext(patch.dict(os.environ, TZ='UTC-8'))
        time.tzset()
        with patch('opena2a.timeutil.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2031, 5, 1, 12, tzinfo=timezone.utc)
            text_code, display, text_errors = self.invoke()
            json_code, output, json_errors = self.invoke('--json')
        self.assertEqual((text_code, text_errors, json_code, json_errors), (0, '', 0, ''))
        for stamp in ('2031-05-01 19:58 +08:00', '2031-05-02 02:00 +08:00', '2031-05-03 00:00 +08:00'):
            self.assertIn(stamp, display)
        account, = json.loads(output)['accounts']
        window, = account['windows']
        self.assertEqual((window['observed_at'], window['last_recorded_reset_at'], window['next_reset_at']),
                         (observed, reset, reset))
        self.assertEqual(account['reset_credits']['expiries'], [expires])
