from contextlib import closing, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.quota.accounts import load_accounts
from opena2a.quota.collect import collect_quota
from opena2a.store import open_db


class DeepSeekBalanceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / 'config'
        config.mkdir()
        (config / 'accounts.toml').write_text(
            '[[account]]\nid = "<demo-dsh>"\nagent = "dsh"\ntracked = false\n', encoding='utf-8'
        )
        dsh = root / '.dsh'
        dsh.mkdir()
        self.credentials = dsh / '.credentials.yaml'
        self.credentials.write_text('version: 1\nrefs:\n  DEEPSEEK_API_KEY: sk-demo-balance\n', encoding='utf-8')
        self.credentials.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(config), 'OPENA2A_DATA_DIR': str(root / 'data'),
        }))
        self.enterContext(patch('pathlib.Path.home', return_value=root))
        self.requests = []
        self.redirect = False
        self.truncated = False
        self.oversized = False
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.requests.append((self.path, self.headers.get('Authorization')))
                if test.redirect:
                    self.send_response(302)
                    self.send_header('Location', '/redirected')
                    self.end_headers()
                    return
                body = b'{"is_available":true,"balance_infos":[{"currency":"CNY","total_balance":"12.34","granted_balance":"1"}]}'
                if test.oversized:
                    body += b' ' * (64 * 1024)
                self.send_response(200)
                if test.truncated:
                    self.send_header('Content-Length', str(len(body) + 20))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), Handler))
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}/user/balance'

    def collect(self):
        with patch('opena2a.quota.deepseek.BALANCE_URL', self.url), closing(open_db()) as conn:
            result = collect_quota(conn, accounts=load_accounts(), sources=['deepseek'])
            self.assertEqual(conn.execute('SELECT count(*) FROM quota_observations').fetchone()[0], 0)
        return result

    def snapshot(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(['quota', 'show', '--cached', '--json', '--agent', 'dsh']), 0)
        return json.loads(output.getvalue())

    def test_collects_balance_in_existing_quota_snapshot(self):
        result = self.collect()
        self.assertEqual(result.statuses, {'deepseek': 'ok'})
        self.assertEqual(result.costs['deepseek'].network_calls, 1)
        self.assertEqual(self.requests, [('/user/balance', 'Bearer sk-demo-balance')])
        payload = self.snapshot()
        balance, = payload['balances']
        self.assertEqual(balance['account'], '<demo-dsh>')
        self.assertEqual(balance['currency'], 'CNY')
        self.assertEqual(balance['total_balance'], '12.34')
        self.assertTrue(balance['is_available'])
        self.assertNotIn('sk-demo-balance', json.dumps(payload))
        self.assertIsNone(payload['rows'][0]['used_percent'])

    @unittest.skipUnless(os.name == 'posix', 'POSIX file permissions')
    def test_rejects_wide_credentials_without_an_api_call(self):
        self.credentials.chmod(0o644)
        result = self.collect()
        self.assertEqual(result.statuses, {'deepseek': 'dsh_credential_unverified'})
        self.assertEqual(result.costs['deepseek'].network_calls, 0)
        self.assertEqual(self.requests, [])

    def test_does_not_forward_credential_on_a_redirect(self):
        self.redirect = True
        result = self.collect()
        self.assertEqual(result.statuses, {'deepseek': 'dsh_http_302'})
        self.assertEqual(self.requests, [('/user/balance', 'Bearer sk-demo-balance')])
        self.assertEqual(self.snapshot()['balances'], [])

    def test_truncated_content_length_is_a_network_failure(self):
        self.truncated = True
        result = self.collect()
        self.assertEqual(result.statuses, {'deepseek': 'dsh_network'})
        self.assertEqual(result.costs['deepseek'].network_calls, 1)
        self.assertEqual(self.snapshot()['balances'], [])

    def test_oversized_response_is_rejected_before_parsing(self):
        self.oversized = True
        result = self.collect()
        self.assertEqual(result.statuses, {'deepseek': 'dsh_invalid_response'})
        self.assertEqual(self.snapshot()['balances'], [])
