import http.client
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from opena2a.directory import read_directory
from opena2a.__main__ import main
from opena2a.server import create_server
from test_directory import PUBLIC_AGENT_KEYS, PUBLIC_METADATA, native_directory, seed_native

CLI = str(Path(__file__).parent / 'fixtures' / 'fake_ao.py')


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.web = self.root / 'web'
        self.web.mkdir()
        for name, content in (
            ('index.html', '<h1>Agent OS</h1>'),
            ('style.css', 'body{}'),
            ('app.js', 'console.log(1)'),
            ('graph-model.js', '/* graph-model */'),
            ('graph-view.js', '/* graph-view */'),
        ):
            (self.web / name).write_text(content, encoding='utf-8')
        self.db = self.root / 'db.json'
        self.write_db({'view': 'current-diagnostic', 'agents': [self.agent()]})
        self.config = {'schema_version': 1, 'ao_cli': CLI, 'current_host_id': 'machine', 'sources': [
            {'authority_id': 'auth', 'profile_id': 'profile', 'db': str(self.db), 'host_map': {'here': 'machine'}, 'local_only': False}], 'bindings_file': None}

    def agent(self):
        return {'authority_id': 'auth', 'profile_id': 'profile', 'agent_name': 'worker', 'brand': 'brand',
                'role': None, 'description': 'visible', 'task_ref': None, 'task_title': None,
                'last_observed_at': '2026-09-30T00:00:00Z', 'preview': 'PRIVATE AO FIELD',
                'binding_diagnostics': {'worktreePath': '/work/worker', 'executionHostId': 'here', 'providerSessionId': 'PRIVATE SESSION'}}

    def write_db(self, value=None, mode=None):
        self.db.write_text(json.dumps({'mode': mode, 'data': value}), encoding='utf-8')

    def start(self, **kwargs):
        resource_patch = patch('opena2a.server.WEB_ROOT', self.web)
        resource_patch.start()
        self.addCleanup(resource_patch.stop)
        server = create_server(self.config, port=0, **kwargs)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(timeout=2)))
        return server

    def request(self, server, method, path):
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
        try:
            connection.request(method, path)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_numeric_bind_serves_without_hostname_resolution(self):
        for host in ('127.0.0.1', '0.0.0.0'):
            for snapshot in (None, {'schema_version': 1, 'demo': True, 'sources': [], 'agents': []}):
                with self.subTest(host=host, demo=snapshot is not None):
                    with patch('socket.getfqdn', side_effect=AssertionError('DNS unavailable')):
                        try:
                            server = self.start(host=host, snapshot=snapshot)
                        except AssertionError:
                            self.fail('An explicit numeric bind must not depend on hostname resolution.')
                        self.assertEqual(server.server_name, host)
                        self.assertGreater(server.server_port, 0)
                        status, _, body = self.request(server, 'GET', '/api/directory')
                        self.assertEqual(status, 200)
                        payload = json.loads(body)
                        self.assertEqual(payload['schema_version'], 1)
                        self.assertEqual(payload.get('demo', False), snapshot is not None)

    def test_fixed_routes_and_method_rejection_over_loopback(self):
        server = self.start()
        self.assertEqual(server.server_address[0], '127.0.0.1')
        for path, mime, marker in (
            ('/', 'text/html', b'Agent OS'),
            ('/style.css', 'text/css', b'body{}'),
            ('/app.js', 'text/javascript', b'console.log'),
            ('/graph-model.js', 'text/javascript', b'/* graph-model */'),
            ('/graph-view.js', 'text/javascript', b'/* graph-view */'),
        ):
            status, headers, body = self.request(server, 'GET', path)
            self.assertEqual(status, 200)
            self.assertEqual(headers['Content-Type'].split(';')[0], mime)
            self.assertIn(marker, body)
        for path in ('/missing', '/../db.json', '/db.json', '/api/directory/extra'):
            self.assertEqual(self.request(server, 'GET', path)[0], 404)
        for method in ('POST', 'HEAD', 'PUT', 'DELETE', 'PROPFIND'):
            self.assertEqual(self.request(server, method, '/api/directory')[0], 405)

    def test_api_is_full_projection_and_query_cannot_change_source(self):
        server = self.start()
        status, headers, body = self.request(server, 'GET', '/api/directory?ao_cli=PRIVATE&db=/tmp/private&project=none')
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'].split(';')[0], 'application/json')
        self.assertEqual(headers['Cache-Control'], 'no-store')
        result = json.loads(body)
        self.assertEqual(result['counts']['local_registered'], 1)
        self.assertEqual(result['agents'][0]['key'], ['auth', 'profile', 'worker'])
        self.assertNotIn('PRIVATE', body.decode())
        self.assertEqual(len(result['agents']), 1)

    def test_api_serves_only_public_v2_fields_on_fresh_and_stale_responses(self):
        db = self.root / 'native.sqlite3'
        seed_native(db)
        self.config = native_directory(self.config, db)
        clock = [100.0]
        with patch('opena2a.server.time.monotonic', side_effect=lambda: clock[0]), \
             patch('opena2a.directory.subprocess.Popen', side_effect=AssertionError('subprocess')):
            server = self.start()
            for state in ('ok', 'stale'):
                with self.subTest(state=state):
                    status, _, body = self.request(server, 'GET', '/api/directory')
                    self.assertEqual(status, 200)
                    payload = json.loads(body)
                    self.assertEqual(payload['sources'][0]['status'], state)
                    self.assertEqual(len(payload['agents']), 1)
                    agent = payload['agents'][0]
                    self.assertEqual(set(agent), PUBLIC_AGENT_KEYS)
                    self.assertEqual({key: agent[key] for key in PUBLIC_METADATA}, PUBLIC_METADATA)
                    for private in ('orca_binding', 'tab_title', 'orca_session_id', 'terminalHandle',
                                    'tabId', 'leafId', 'runtimeId', 'aliases', 'binding_diagnostics',
                                    'source_task', 'PRIVATE', 'fixture-session'):
                        self.assertNotIn(private.encode(), body)
                    if state == 'ok':
                        db.unlink()
                        clock[0] += 6

    def test_explicit_lan_binding_serves_the_same_read_only_directory(self):
        server = self.start(host='0.0.0.0')
        self.assertEqual(server.server_address[0], '0.0.0.0')
        self.assertEqual(self.request(server, 'GET', '/')[0], 200)
        self.assertEqual(self.request(server, 'GET', '/api/directory')[0], 200)
        self.assertEqual(self.request(server, 'POST', '/api/directory')[0], 405)

    def test_lan_cli_opens_a_connectable_local_url(self):
        path = self.root / 'config.json'
        path.write_text(json.dumps(self.config), encoding='utf-8')
        class FakeServer:
            server_port = 29004

            def serve_forever(self):
                pass

            def server_close(self):
                pass

        with patch('opena2a.__main__.create_server', return_value=FakeServer()) as create, patch('opena2a.__main__.webbrowser.open') as browser, patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(main(['--config', str(path), '--host', '0.0.0.0', '--port', '29004',
                                   '--serve-host', 'web.example']), 0)
        create.assert_called_once_with(self.config, 29004, host='0.0.0.0', snapshot=None, serve_host='web.example')
        browser.assert_called_once_with('http://127.0.0.1:29004/')
        self.assertIn('0.0.0.0:29004', output.getvalue())

    def test_invalid_bind_address_is_rejected_before_server_creation(self):
        with patch('opena2a.__main__.create_server') as create, patch('sys.stderr', new_callable=io.StringIO) as output:
            with self.assertRaises(SystemExit) as error:
                main(['--config', 'unused.json', '--host', 'not-an-address'])
        self.assertEqual(error.exception.code, 2)
        create.assert_not_called()
        self.assertIn('IPv4', output.getvalue())

    def test_api_transports_json_escaped_surrogate_text(self):
        agent = self.agent()
        agent['description'] = 'worker\udcff'
        self.write_db({'view': 'current-diagnostic', 'agents': [agent]})
        server = self.start()
        status, _, body = self.request(server, 'GET', '/api/directory')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['agents'][0]['description'], 'worker\udcff')
        self.assertIn(b'worker\\udcff', body)

    def test_unexpected_reader_error_stays_private_and_server_recovers(self):
        server = self.start()
        with patch('opena2a.server.read_directory', side_effect=RuntimeError('PRIVATE STDERR')):
            status, _, body = self.request(server, 'GET', '/api/directory')
        self.assertEqual(status, 500)
        self.assertNotIn(b'PRIVATE', body)
        self.assertEqual(self.request(server, 'GET', '/api/directory')[0], 200)

    def test_cache_coalesces_concurrent_requests_and_refreshes_after_five_seconds(self):
        calls = []
        clock = [100.0]
        def reading(config, previous=None):
            calls.append(previous)
            time.sleep(0.1)
            return read_directory(config, previous)
        with patch('opena2a.server.read_directory', side_effect=reading), patch('opena2a.server.time.monotonic', side_effect=lambda: clock[0]):
            server = self.start()
            results = []
            threads = [threading.Thread(target=lambda: results.append(self.request(server, 'GET', '/api/directory'))) for _ in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)
            self.assertEqual(len(results), 6)
            self.assertEqual(len(calls), 1)
            self.assertTrue(all(json.loads(result[2])['counts']['local_registered'] == 1 for result in results))
            clock[0] = 104.99
            self.request(server, 'GET', '/api/directory')
            self.assertEqual(len(calls), 1)
            clock[0] = 105.01
            self.write_db(mode='error')
            status, _, body = self.request(server, 'GET', '/api/directory')
            self.assertEqual(status, 200)
            stale = json.loads(body)
            self.assertEqual(len(calls), 2)
            self.assertIsNotNone(calls[1])
            self.assertEqual(stale['sources'][0]['status'], 'stale')
            self.assertEqual(stale['counts']['local_registered'], 1)
            self.assertNotIn('SECRET STDERR', body.decode())

    def test_demo_quota_does_not_read_local_data(self):
        server = self.start(snapshot={'schema_version': 1, 'demo': True, 'agents': []})
        with patch('opena2a.store.open_db_readonly', side_effect=AssertionError('read live quota')):
            status, _, body = self.request(server, 'GET', '/api/quota')
        self.assertEqual(status, 200)
        quota = json.loads(body)
        self.assertTrue(quota['demo'])
        self.assertEqual(quota['rows'], [])
        self.assertEqual(quota['balances'], [])

    def test_invalid_config_exits_without_traceback_or_private_path(self):
        path = self.root / 'private-config.json'
        path.write_text('{invalid', encoding='utf-8')
        result = subprocess.run([sys.executable, '-m', 'opena2a', '--config', str(path), '--no-open'], capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('config_invalid', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertNotIn(str(path), result.stderr)

    def test_missing_config_shows_usage_and_port_conflict_is_actionable(self):
        missing = subprocess.run([sys.executable, '-m', 'opena2a'], capture_output=True, text=True, timeout=5)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('--config', missing.stderr)
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            path = self.root / 'config.json'
            path.write_text(json.dumps(self.config), encoding='utf-8')
            conflict = subprocess.run([sys.executable, '-m', 'opena2a', '--config', str(path), '--port', str(occupied.getsockname()[1]), '--no-open'], capture_output=True, text=True, timeout=5)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn('port', conflict.stderr.lower())
        self.assertNotIn('Traceback', conflict.stderr)

    def test_browser_open_failure_does_not_prevent_serving(self):
        path = self.root / 'config.json'
        path.write_text(json.dumps(self.config), encoding='utf-8')
        class FakeServer:
            server_port = 8765
            served = False
            closed = False

            def serve_forever(self):
                self.served = True

            def server_close(self):
                self.closed = True

        server = FakeServer()
        with patch('opena2a.__main__.create_server', return_value=server), patch('opena2a.__main__.webbrowser.open', side_effect=RuntimeError('PRIVATE BROWSER ERROR')), patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(main(['--config', str(path)]), 0)
        self.assertTrue(server.served)
        self.assertTrue(server.closed)


if __name__ == '__main__':
    unittest.main()
