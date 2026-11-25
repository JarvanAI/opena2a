from contextlib import closing, redirect_stdout
from datetime import timedelta
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a import server
from opena2a.store import open_db
from opena2a.timeutil import format_utc, utc_now


class QuotaDashboardTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / 'config'
        config.mkdir()
        (config / 'accounts.toml').write_text(
            '[[account]]\nid = "<demo-codex>"\nagent = "codex"\ncodex_profile = "demo-local-profile"\n'
            '[[account]]\nid = "<demo-grok>"\nagent = "grok"\ngrok_account = "demo-local-profile"\n', encoding='utf-8'
        )
        (config / 'account-labels.toml').write_text(
            '[labels]\n"<demo-codex>" = "fixture@example.com"\n"<unconfigured>" = "fixture-hidden"\n',
            encoding='utf-8',
        )
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(config), 'OPENA2A_DATA_DIR': str(root / 'data'),
        }))
        self.at = format_utc()
        with closing(open_db()) as conn, conn:
            run = conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, 1)',
                               ('codex-auth', self.at)).lastrowid
            conn.execute('INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                         (run, '<demo-codex>', 'codex', 'default', 'weekly', 25, None, self.at))
            conn.execute('INSERT INTO quota_runs (source, started_at, ok, warnings) VALUES (?, ?, 1, ?)',
                         ('grok-switch', self.at, '["grok_inactive_untracked:<demo-grok>"]'))

    def test_web_and_agent_get_same_read_only_snapshot(self):
        at = utc_now(self.at)
        history = [
            (format_utc(at - timedelta(minutes=2 * (70 - i))), 10 + i / 10)
            for i in range(70)
        ] + [(self.at, 25)]
        with closing(open_db()) as conn, conn:
            for source, observations in (
                ('codex-auth', [(format_utc(at - timedelta(hours=4)), 5), *history[:-1]]),
                ('orca', [(format_utc(at - timedelta(minutes=1)), 95)]),
            ):
                run = conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, 1)',
                                   (source, observations[-1][0])).lastrowid
                conn.executemany('INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)', (
                    (run, '<demo-codex>', 'codex', 'default', 'weekly', used, None, observed)
                    for observed, used in observations
                ))

        self.enterContext(patch('opena2a.server.read_directory', return_value={'schema_version': 1, 'agents': []}))
        httpd = self.enterContext(server.create_server({}, port=0, serve_host='web.example.ts.net'))
        worker = threading.Thread(target=httpd.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(httpd.shutdown)
        client = HTTPConnection('127.0.0.1', httpd.server_port, timeout=4)
        self.addCleanup(client.close)

        def request(path, method='GET', headers=None):
            client.request(method, path, headers=headers or {})
            response = client.getresponse()
            return response.status, response.getheaders(), response.read()

        for path in ('/', '/quota', '/quota.css', '/quota.js', '/api/directory', '/api/quota'):
            with self.subTest(path=path):
                status, headers, _ = request(path)
                self.assertEqual(status, 200)
                self.assertIn(('X-Content-Type-Options', 'nosniff'), headers)
                self.assertIn(('Content-Security-Policy', "default-src 'self'"), headers)
                for host in ('localhost', 'web.example.ts.net'):
                    self.assertEqual(request(path, headers={'Host': f'{host}:{httpd.server_port}'})[0], 200)
                status, headers, _ = request(path, headers={'Host': 'foreign.example'})
                self.assertEqual(status, 421)
                self.assertIn(('X-Content-Type-Options', 'nosniff'), headers)
                self.assertIn(('Content-Security-Policy', "default-src 'self'"), headers)
        for path in ('/api/directory', '/api/quota'):
            for method in ('POST', 'HEAD', 'PUT', 'OPTIONS'):
                status, headers, _ = request(path, method)
                self.assertEqual(status, 405)
                self.assertIn(('Allow', 'GET'), headers)
        for path, current in (('/', b'/'), ('/quota', b'/quota')):
            html = request(path)[2]
            self.assertIn(b'lang="zh-CN"', html)
            self.assertIn(b'href="/"', html)
            self.assertIn(b'href="/quota"', html)
            self.assertIn(b'href="' + current + b'" aria-current="page"', html)
        self.assertEqual(json.loads(request('/api/directory')[2]), {'schema_version': 1, 'agents': []})
        with patch('opena2a.cli_quota.run_command', side_effect=AssertionError('collected during a read')):
            status, headers, body = request('/api/quota')
            self.assertEqual(status, 200)
            self.assertIn(('Cache-Control', 'no-store'), headers)
            self.assertIn(('X-Content-Type-Options', 'nosniff'), headers)
            self.assertIn(('Content-Security-Policy', "default-src 'self'"), headers)
            self.assertNotIn(b'demo-local-profile', body)
            rendered = io.StringIO()
            with redirect_stdout(rendered):
                self.assertEqual(main(['quota', 'show', '--json', '--cached']), 0)
        web = json.loads(body)
        cli = json.loads(rendered.getvalue())
        for snapshot in (web, cli):
            self.assertEqual(snapshot['rows'][0]['remaining_percent'], 75)
            self.assertEqual(snapshot['rows'][0]['observed_at'], self.at)
            self.assertEqual(snapshot['rows'][1]['reason'], 'grok_inactive_untracked')
        quota, unavailable = web['rows']
        self.assertEqual(set(quota['forecast']), {
            'status', 'exhausts_at', 'rate_per_hour', 'sample_count', 'basis_minutes', 'unused_at_reset',
        })
        self.assertEqual(quota['forecast']['status'], 'exhausts')
        self.assertEqual(quota['forecast']['sample_count'], len(history))
        self.assertEqual(quota['history'], [list(point) for point in history[-60:]])
        self.assertEqual(unavailable['history'], [])
        self.assertNotIn('history', cli['rows'][0])
        self.assertEqual(web['warnings'], cli['warnings'])
        self.assertEqual(web['account_labels'], {'<demo-codex>': 'fixture@example.com'})
        self.assertNotIn('account_labels', cli)
        self.assertNotIn('fixture-hidden', body.decode())

    def test_compact_terminal_table_includes_remaining_and_unavailable(self):
        rendered = io.StringIO()
        with redirect_stdout(rendered):
            self.assertEqual(main(['quota', 'show', '--cached', '--compact']), 0)
        heading, codex, grok = rendered.getvalue().splitlines()
        self.assertIn('left', heading)
        self.assertIn('75%', codex)
        self.assertIn('grok_inactive_untracked', grok)

    def test_compact_terminal_table_shows_forecast(self):
        at = utc_now(self.at)
        reset = format_utc(at + timedelta(hours=2))
        with closing(open_db()) as conn, conn:
            for observed, used in ((at - timedelta(hours=1), 60), (at, 90)):
                timestamp = format_utc(observed)
                run = conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, 1)',
                                   ('codex-auth', timestamp)).lastrowid
                conn.execute('INSERT INTO quota_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                             (run, '<demo-codex>', 'codex', 'default', '5h', used, reset, timestamp))

        rendered = io.StringIO()
        with redirect_stdout(rendered):
            self.assertEqual(main(['quota', 'show', '--cached', '--compact']), 0)
        heading, short, *_ = rendered.getvalue().splitlines()
        expected = (at + timedelta(minutes=20)).astimezone().strftime('%m-%d %H:%M')
        self.assertIn('exhaustion', heading)
        self.assertIn(f'out ~{expected}', short)
