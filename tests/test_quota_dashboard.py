from contextlib import closing, redirect_stdout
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
from opena2a.timeutil import format_utc


class QuotaDashboardTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / 'config'
        config.mkdir()
        (config / 'accounts.toml').write_text(
            '[[account]]\nid = "<demo-codex>"\nagent = "codex"\ncodex_profile = "demo-local-profile"\n'
            '[[account]]\nid = "<demo-grok>"\nagent = "grok"\ngrok_account = "demo-local-profile"\n'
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
        self.assertTrue(hasattr(server, 'create_quota_server'), 'quota HTTP server is missing')
        httpd = self.enterContext(server.create_quota_server(port=0, serve_host='quota.example.ts.net'))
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

        for path in ('/', '/quota.css', '/quota.js'):
            self.assertEqual(request(path)[0], 200)
        self.assertIn(b'lang="zh-CN"', request('/')[2])
        self.assertEqual(request('/api/quota', 'POST')[0], 405)
        self.assertEqual(request('/api/quota', headers={'Host': 'foreign.example'})[0], 421)
        for host in ('localhost', 'quota.example.ts.net'):
            self.assertEqual(request('/api/quota', headers={'Host': f'{host}:{httpd.server_port}'})[0], 200)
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
        self.assertEqual(web['warnings'], cli['warnings'])

    def test_compact_terminal_table_includes_remaining_and_unavailable(self):
        rendered = io.StringIO()
        with redirect_stdout(rendered):
            self.assertEqual(main(['quota', 'show', '--cached', '--compact']), 0)
        heading, codex, grok = rendered.getvalue().splitlines()
        self.assertIn('left', heading)
        self.assertIn('75%', codex)
        self.assertIn('grok_inactive_untracked', grok)
