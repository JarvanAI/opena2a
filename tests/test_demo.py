import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import patch

from cli_fixture import python_cli
from test_directory import CLI

REPO = Path(__file__).resolve().parents[1]


class DemoPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_preview_metadata_declares_version_license_and_snapshot(self):
        text = (REPO / 'pyproject.toml').read_text(encoding='utf-8')
        self.assertIn('version = "0.2.0a1"', text)
        metadata = tomllib.loads(text)['project']
        self.assertEqual(metadata['license'], 'MIT AND Apache-2.0')
        self.assertEqual(metadata['license-files'], ['LICENSE', 'LICENSE.agent-handoff', 'LICENSE.cospan'])
        self.assertIn('readme = "README.md"', text)
        self.assertIn('name = "JarvanAI"', text)
        self.assertIn('https://github.com/JarvanAI/opena2a', text)
        self.assertIn('demo_snapshot.json', text)

    def test_missing_mode_names_demo_and_config(self):
        result = subprocess.run([sys.executable, '-m', 'opena2a'], cwd=REPO, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--demo', result.stderr)
        self.assertIn('--config', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_top_level_help_lists_subcommands(self):
        result = subprocess.run(
            [sys.executable, '-m', 'opena2a', '--help'], cwd=REPO, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('rootorc', result.stdout)
        self.assertIn('dispatch', result.stdout)

    def test_demo_and_config_are_mutually_exclusive(self):
        env, root = self._trap_env()
        result = subprocess.run(
            [sys.executable, '-m', 'opena2a', '--demo', '--config', str(root / 'config.json'), '--no-open'],
            cwd=root, env=env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not allowed with argument', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertFalse((root / 'ao-was-launched').exists())

    def test_demo_process_serves_snapshot_without_config_or_ao(self):
        env, root = self._trap_env()
        port = self._free_port()
        proc = subprocess.Popen(
            [sys.executable, '-m', 'opena2a', '--demo', '--no-open', '--host', '127.0.0.1', '--port', str(port)],
            cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        payload = None
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and proc.poll() is None:
                payload = self._read_json(port)
                if payload is not None:
                    again = self._read_json(port)
                    self.assertEqual(again, payload)
                    break
                time.sleep(0.05)
        finally:
            stdout, stderr = self._finish(proc)
        self.assertIsNotNone(payload, f'demo did not serve a snapshot\nstdout:{stdout}\nstderr:{stderr}')
        self.assertTrue(payload.get('demo') is True)
        self.assertFalse((root / 'ao-was-launched').exists(), stderr)
        self.assertNotIn('config_invalid', stderr)
        self.assertNotIn('Traceback', stderr)

    def test_demo_cli_passes_snapshot_and_does_not_load_config(self):
        from opena2a.__main__ import main

        class FakeServer:
            server_port = 8765

            def serve_forever(self):
                pass

            def server_close(self):
                pass

        with patch('opena2a.directory.load_config', side_effect=AssertionError('config read')), \
             patch('opena2a.directory.subprocess.Popen', side_effect=AssertionError('ao launched')), \
             patch('webbrowser.open') as browser, \
             patch('opena2a.server.create_server', return_value=FakeServer()) as create:
            try:
                code = main(['--demo', '--no-open'])
            except SystemExit as error:
                self.fail(f'demo mode is rejected: {error}')
        self.assertEqual(code, 0)
        browser.assert_not_called()
        self.assertIsNone(create.call_args.args[0])
        self.assertEqual(create.call_args.args[1], 8765)
        self.assertEqual(create.call_args.kwargs['host'], '127.0.0.1')
        snapshot = create.call_args.kwargs.get('snapshot')
        self.assertIsInstance(snapshot, dict)
        self.assertTrue(snapshot.get('demo') is True)

    def test_bundled_snapshot_has_three_projects_and_shared_full_tasks(self):
        snapshot = self._snapshot()
        self.assertEqual(snapshot['schema_version'], 1)
        self.assertTrue(snapshot['demo'] is True)
        self.assertEqual(self._snapshot(), snapshot)
        agents = snapshot['agents']
        self.assertGreaterEqual(len(agents), 12)
        self.assertLessEqual(len(agents), 16)
        self.assertEqual(snapshot['classification']['status'], 'ok')
        self.assertTrue(snapshot['sources'])
        self.assertTrue(all(source['status'] == 'ok' for source in snapshot['sources']))
        keys = [tuple(agent['key']) for agent in agents]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(len(key) == 3 and all(isinstance(part, str) and part.strip() for part in key) for key in keys))
        names = [agent['name'] for agent in agents]
        self.assertEqual(names, [key[2] for key in keys])
        self.assertTrue(all(re.fullmatch(r'[a-z]+-[a-z]+', name) for name in names))
        projects = set()
        tasks = {}
        for agent in agents:
            self.assertIn(agent['host_status'], {'local', 'unknown'})
            self.assertNotIn('online', agent)
            for field in ('project', 'workspace', 'branch', 'model', 'effort', 'session_id', 'orca_session_id'):
                self.assertTrue(isinstance(agent[field], str) and agent[field], field)
            self.assertIn(agent['binding_state'], ('live', 'stale', 'unavailable'))
            self.assertTrue({'source_task', 'orca_binding', 'tab_title'}.isdisjoint(agent))
            self.assertTrue(agent['worktree_path'].startswith('/synthetic/'))
            self.assertTrue(agent['memberships'])
            for membership in agent['memberships']:
                projects.add(membership['project']['id'])
                task_key = tuple(membership['task']['key'])
                run_key = tuple(membership['run']['key'])
                self.assertEqual(len(task_key), 4)
                self.assertEqual(task_key[:3], run_key)
                self.assertTrue(all(isinstance(part, str) and part for part in task_key))
                self.assertTrue(membership['worktree_path'].startswith('/synthetic/'))
                self.assertTrue(membership['origin_ref'].startswith('synthetic:'))
                tasks.setdefault(task_key, set()).add(tuple(agent['key']))
        self.assertEqual(len(projects), 3)
        shared = [group for group in tasks.values() if len(group) >= 2]
        self.assertGreaterEqual(len(shared), 3)
        self.assertGreaterEqual(snapshot['counts']['host_unknown'], 1)
        self.assertEqual(snapshot['counts']['local_registered'], sum(agent['host_status'] == 'local' for agent in agents))
        self.assertEqual(snapshot['counts']['remote_excluded'], 0)
        raw = json.dumps(snapshot)
        for banned in ('/home/', '/Users/', '"online"', 'dag'):
            self.assertNotIn(banned, raw)

    def test_demo_http_does_not_read_directory_or_launch_ao(self):
        snapshot = self._snapshot()
        from opena2a.server import create_server
        with patch('opena2a.server.read_directory', side_effect=AssertionError('directory read')), \
             patch('opena2a.directory.subprocess.Popen', side_effect=AssertionError('ao launched')):
            try:
                server = create_server(None, port=0, snapshot=snapshot)
            except TypeError as error:
                self.fail(f'create_server does not accept a static snapshot: {error}')
        self.addCleanup(server.server_close)
        self.assertEqual(server.server_address[0], '127.0.0.1')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(timeout=2)))
        status, headers, body = self._request(server.server_port, 'GET', '/api/directory')
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'].split(';')[0], 'application/json')
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(json.loads(body), snapshot)
        self.assertEqual(self._request(server.server_port, 'GET', '/api/directory')[2], body)
        self.assertEqual(self._request(server.server_port, 'POST', '/api/directory')[0], 405)

    def test_page_declares_hidden_bilingual_demo_banner(self):
        html = (REPO / 'opena2a' / 'web' / 'index.html').read_text(encoding='utf-8')
        banner = re.search(r'<p id="demo-banner"[^>]*>.*?</p>', html, re.S)
        self.assertIsNotNone(banner, 'demo banner is missing')
        tag = banner.group(0)
        self.assertIn('hidden', tag.split('>', 1)[0])
        self.assertIn('Synthetic demo data.', tag)
        self.assertIn('not messages, online status, or a run DAG', tag)
        self.assertIn('合成演示数据。', tag)
        self.assertIn('不表示消息、在线状态或运行 DAG', tag)
        self.assertIn('data-view="list" aria-pressed="true"', html)
        self.assertRegex(html, r'id="graph-view"[^>]*hidden')

    def test_real_directory_snapshot_has_no_demo_flag(self):
        db = self.root / 'db.json'
        db.write_text(json.dumps({'data': {'view': 'current-diagnostic', 'agents': [{
            'authority_id': 'auth', 'profile_id': 'profile', 'agent_name': 'worker', 'brand': 'brand',
            'role': None, 'description': None, 'task_ref': None, 'task_title': None,
            'last_observed_at': '2026-09-30T00:00:00Z',
            'binding_diagnostics': {'worktreePath': '/work/worker', 'executionHostId': 'here'}}]}}), encoding='utf-8')
        config = {'schema_version': 1, 'ao_cli': python_cli(CLI, directory=self.root),
                  'current_host_id': 'machine', 'sources': [
            {'authority_id': 'auth', 'profile_id': 'profile', 'db': str(db), 'host_map': {'here': 'machine'}, 'local_only': False}],
            'bindings_file': None}
        from opena2a.directory import read_directory
        result = read_directory(config)
        self.assertNotIn('demo', result)
        self.assertEqual(result['schema_version'], 1)
        self.assertEqual(result['counts']['local_registered'], 1)

    def _snapshot(self):
        from opena2a import server
        loader = getattr(server, 'load_demo_snapshot', None)
        if loader is None:
            self.fail('load_demo_snapshot is missing')
        return loader()

    def _trap_env(self):
        root = self.root / 'trap'
        root.mkdir()
        (root / 'config.json').write_text('{', encoding='utf-8')
        marker = root / 'ao-was-launched'
        if os.name == 'nt':
            script = root / 'ao.py'
            script.write_text(f'from pathlib import Path\nPath({str(marker)!r}).touch()\nraise SystemExit(99)\n',
                              encoding='utf-8')
            python_cli(script, directory=root)
        else:
            script = root / 'ao'
            script.write_text(f'#!/bin/sh\necho launched > "{marker}"\nexit 99\n', encoding='utf-8')
            script.chmod(0o755)
        env = os.environ.copy()
        env['PYTHONPATH'] = str(REPO)
        env['PATH'] = f'{root}{os.pathsep}/usr/bin{os.pathsep}/bin'
        return env, root

    def _free_port(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            return sock.getsockname()[1]

    def _read_json(self, port):
        try:
            status, _, body = self._request(port, 'GET', '/api/directory')
        except (OSError, http.client.HTTPException):
            return None
        if status != 200:
            return None
        return json.loads(body)

    def _request(self, port, method, path):
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=0.5)
        try:
            connection.request(method, path)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def _finish(self, proc):
        if proc.poll() is None:
            proc.terminate()
        try:
            return proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.communicate(timeout=3)


if __name__ == '__main__':
    unittest.main()
