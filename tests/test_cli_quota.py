from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.quota.collect import SOURCES, collect_quota
from opena2a.runner import CommandError
from opena2a.store import open_db
from opena2a.timeutil import format_utc, utc_now

FIXTURES = Path(__file__).parent / 'fixtures' / 'quota'


class CliQuotaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / 'config'
        self.config.mkdir()
        home = self.root / 'codex'
        env = patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(self.config),
            'OPENA2A_DATA_DIR': str(self.root / 'data'),
            'CODEX_HOME': str(home),
        })
        env.start()
        self.addCleanup(env.stop)
        self.write_accounts(
            '[[account]]\nid = "<codex>"\nagent = "codex"\ncodex_profile = "realname-profile"\n'
            '[[account]]\nid = "<agy>"\nagent = "antigravity"\nagy_account = "realalias"\n'
        )

    def write_accounts(self, content):
        (self.config / 'accounts.toml').write_text(content, encoding='utf-8')

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(['quota', *args])
        return code, out.getvalue(), err.getvalue()

    def test_quota_does_not_start_server(self):
        with patch('opena2a.server.create_server', side_effect=AssertionError('server started')):
            code, out, _ = self.invoke('show', '--cached')
        self.assertEqual(code, 0)
        self.assertIn('account', out)

    def test_show_cached_runs_no_commands(self):
        with patch('opena2a.cli_quota.run_command', side_effect=AssertionError('command executed')):
            code, out, err = self.invoke('show', '--cached', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual([r['status'] for r in json.loads(out)['rows']], ['no_data', 'no_data'])

    def test_show_marks_paused_rows_until_local_date(self):
        self.write_accounts(
            '[[account]]\nid = "<agy-a>"\nagent = "antigravity"\npaused_until = "2030-01-02"\n'
            '[[account]]\nid = "<agy-b>"\nagent = "antigravity"\n'
        )
        before = datetime(2030, 1, 1, 23, 59).astimezone()
        at = format_utc(before - timedelta(minutes=181))
        with closing(open_db()) as conn, conn:
            run = conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, 1)',
                               ('agy-auth', at)).lastrowid
            conn.execute('INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                         (run, '<agy-a>', 'antigravity', 'gemini', 'weekly', 50, None, at))
        warning = 'account_paused:<agy-a>'
        with patch('opena2a.cli_quota.utc_now', return_value=utc_now(before)):
            code, out, err = self.invoke('show', '--cached', '--json')
            self.assertEqual((code, err), (0, ''))
            payload = json.loads(out)
            paused, other = payload['rows']
            self.assertEqual(paused['flags'], ['stale', 'paused'])
            self.assertEqual(other['flags'], [])
            self.assertEqual(payload['warnings'], [warning])
            code, out, err = self.invoke('show', '--cached')
            self.assertEqual((code, err), (0, f'warning: {warning}\n'))
            self.assertIn('stale,paused', out)

        resumed = datetime(2030, 1, 2).astimezone()
        with patch('opena2a.cli_quota.utc_now', return_value=utc_now(resumed)):
            code, out, err = self.invoke('show', '--cached', '--json')
        self.assertEqual((code, err), (0, ''))
        payload = json.loads(out)
        self.assertEqual(payload['rows'][0]['flags'], ['stale'])
        self.assertEqual(payload['warnings'], [])

    def test_invalid_paused_until_rejected(self):
        for value in ('"fixture@example.com"', '"2030-02-30"', '"20300102"', '"2030-W01-3"', '2030-01-02', '7'):
            with self.subTest(value=value):
                self.write_accounts(
                    '[[account]]\nid = "<agy-a>"\nagent = "antigravity"\n'
                    '[[account]]\nid = "<agy-b>"\nagent = "antigravity"\n'
                    f'paused_until = {value}\n'
                )
                for args in (('quota', 'show', '--cached'), ('recommend', '--role', 'suborc', '--task', 'design')):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = main(list(args))
                    self.assertEqual((code, out.getvalue(), err.getvalue()),
                                     (2, '', 'accounts_invalid_paused_until (account entry 2)\n'))

    def test_show_refreshes_when_stale(self):
        now = utc_now()
        with closing(open_db()) as conn, conn:
            conn.executemany(
                'INSERT INTO quota_runs(source, started_at, ok) VALUES (?, ?, 1)',
                ((source, format_utc(now - timedelta(minutes=181 if source == 'agy-auth' else 5)))
                 for source in SOURCES),
            )
        with (
            patch('opena2a.cli_quota.collect_quota', wraps=collect_quota) as collect,
            patch('opena2a.cli_quota.run_command', side_effect=CommandError('timeout')),
        ):
            code, out, err = self.invoke('show', '--json')
        collect.assert_called_once()
        self.assertIn('refreshing due quota sources', err)
        self.assertEqual(collect.call_args.kwargs['sources'], ['agy-auth'])
        self.assertEqual(code, 0)
        sources = json.loads(out)['sources']
        self.assertEqual(set(sources), set(SOURCES))
        self.assertEqual(sources['agy-auth']['error'], 'timeout')
        self.assertGreaterEqual(sources['agy-auth']['at'], format_utc(now))
        self.assertTrue(all(row['at'] < format_utc(now) for source, row in sources.items() if source != 'agy-auth'))

    def test_switch_completion_refreshes_only_the_agents_sources_and_throttles(self):
        self.write_accounts((self.config / 'accounts.toml').read_text(encoding='utf-8')
                            + '\n[[account]]\nid = "<grok>"\nagent = "grok"\ngrok_account = "fixture-grok"\n')
        for agent, account, sources in (
            ('codex', '<codex>', {'orca', 'codex-auth', 'codex-log'}),
            ('grok', '<grok>', {'grok-switch', 'orca'}),
            ('antigravity', '<agy>', {'agy-auth', 'orca'}),
        ):
            with self.subTest(agent=agent), patch('opena2a.cli_quota.collect_quota') as collect:
                args = ('switch-complete', '--agent', agent, '--account', account)
                self.assertEqual(self.invoke(*args), (0, 'refresh requested\n', ''))
                self.assertEqual(self.invoke(*args), (0, 'refresh already scheduled or throttled\n', ''))
                collect.assert_called_once()
                self.assertEqual(set(collect.call_args.kwargs['sources']), sources)

    def test_show_cached_prints_stored_warnings(self):
        self.write_accounts(
            '[[account]]\nid = "<grok-a>"\nagent = "grok"\ngrok_account = "fixture-a"\n'
            '[[account]]\nid = "<grok-b>"\nagent = "grok"\ngrok_account = "fixture-b"\n'
        )
        with patch('opena2a.cli_quota.run_command', return_value='{"activeAccountId":"fixture-b"}'):
            self.assertEqual(self.invoke('refresh', '--source', 'grok-switch')[0], 0)
        with patch('opena2a.cli_quota.run_command', return_value='{"activeAccountId":"fixture-a"}'):
            self.assertEqual(self.invoke('refresh', '--source', 'grok-switch')[0], 0)

        expected = 'grok_inactive_untracked:<grok-b>'
        with patch('opena2a.cli_quota.run_command', side_effect=AssertionError('command executed')):
            code, out, err = self.invoke('show', '--cached', '--json')
            text_code, _, text_err = self.invoke('show', '--cached')
        self.assertEqual((code, err, text_code), (0, '', 0))
        self.assertEqual(json.loads(out)['warnings'], [expected])
        self.assertIn(f'warning: {expected}\n', text_err)

    def test_show_text_prints_failed_sources(self):
        with patch('opena2a.cli_quota.run_command', side_effect=CommandError('timeout')):
            self.invoke('refresh', '--source', 'agy-auth')
        code, _, err = self.invoke('show', '--cached')
        self.assertEqual(code, 0)
        self.assertIn('warning: source_agy_auth_timeout\n', err)

    def test_forecast_uses_only_latest_source(self):
        now = utc_now()
        with closing(open_db()) as conn, conn:
            for source, minutes_ago, used in (
                ('orca', 45, 98), ('codex-auth', 30, 99),
                ('orca', 15, 98), ('codex-auth', 0, 99),
            ):
                at = format_utc(now - timedelta(minutes=minutes_ago))
                run = conn.execute(
                    'INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, 1)', (source, at),
                ).lastrowid
                conn.execute(
                    'INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                    (run, '<codex>', 'codex', 'default', '5h', used, format_utc(now + timedelta(hours=2)), at),
                )

        code, out, _ = self.invoke('show', '--cached', '--json', '--agent', 'codex')
        self.assertEqual(code, 0)
        row, = json.loads(out)['rows']
        self.assertEqual(row['source'], 'codex-auth')
        self.assertEqual((row['forecast']['status'], row['forecast']['sample_count']), ('idle', 2))

    def test_missing_accounts_exits_2(self):
        (self.config / 'accounts.toml').unlink()
        code, out, err = self.invoke('show', '--cached')
        self.assertEqual((code, out), (2, ''))
        self.assertIn('accounts_missing: copy opena2a/data/accounts.example.toml', err)

    def test_show_json_only_placeholders(self):
        text = (FIXTURES / 'agy-auth-usage.json').read_text(encoding='utf-8').replace('fixture-agy-a', 'realalias')

        def runner(argv, *, timeout):
            if argv[0] == 'agy-auth':
                return text
            raise CommandError('not_installed')

        with patch('opena2a.cli_quota.run_command', new=runner):
            code, out, err = self.invoke('show', '--json', '--agent', 'antigravity')
        self.assertEqual(code, 0)
        self.assertEqual({r['account'] for r in json.loads(out)['rows']}, {'<agy>'})
        for private in ('realname-profile', 'realalias', 'fixture-agy-id'):
            self.assertNotIn(private, out + err)

    def test_refresh_exit_codes(self):
        sample = (FIXTURES / 'grok-switch-list.json').read_text(encoding='utf-8')
        with patch('opena2a.cli_quota.run_command', return_value=sample):
            code, out, _ = self.invoke('refresh', '--source', 'grok-switch')
        self.assertEqual(code, 0)
        self.assertIn('grok-switch: ok (0 observations)', out)
        with patch('opena2a.cli_quota.run_command', side_effect=CommandError('timeout')):
            code, out, _ = self.invoke('refresh', '--source', 'grok-switch')
        self.assertEqual(code, 2)
        self.assertIn('grok-switch: timeout', out)

    def test_refresh_help_explains_orca_only_attribution(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(['quota', 'refresh', '--help'])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn('--source orca alone cannot attribute quotas for agents with multiple accounts',
                      ' '.join(out.getvalue().split()))

    def test_cache_table_footer(self):
        sample = (FIXTURES / 'agentsview-daily.json').read_text(encoding='utf-8')
        with patch('opena2a.cli_quota.run_command', return_value=sample):
            code, out, err = self.invoke('cache')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(out.splitlines()[0].split(), ['model', 'input', 'cache_read', 'cache_write', 'hit'])
        self.assertTrue(out.endswith('source: agentsview usage daily\n'))

    def test_cache_tool_failure_prints_code_only(self):
        with patch('opena2a.cli_quota.run_command', return_value='fixture sensitive text'):
            code, out, err = self.invoke('cache')
        self.assertEqual((code, out, err), (2, '', 'agentsview_bad_json\n'))
