import contextlib
from datetime import date, datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.catalog.aa import save_snapshot
from opena2a.catalog.inventory import collect, latest_inventory
from opena2a.store import open_db

FIXTURES = Path(__file__).parent / 'fixtures'


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class CliModelsTests(unittest.TestCase):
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

    def _run_main(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_models_list_does_not_start_server(self):
        with patch('opena2a.__main__.create_server', side_effect=AssertionError('server started')):
            code, stdout, _ = self._run_main(['models', 'list', '--json'])
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertIn('rows', payload)
        self.assertIn('warnings', payload)

    def test_list_json_has_attribution(self):
        code, stdout, _ = self._run_main(['models', 'list', '--json'])
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(
            payload['attribution'],
            'Artificial Analysis (https://artificialanalysis.ai)',
        )
        self.assertIn('aa_snapshot', payload)

    def test_text_footer_has_attribution(self):
        conn = open_db()
        save_snapshot(
            conn,
            5,
            [
                {
                    'slug': 'synth-neon-high',
                    'name': 'Synth Neon (High)',
                    'evaluations': {'artificial_analysis_intelligence_index': 58.0},
                    'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': 1.5}},
                }
            ],
            '2026-11-19T10:00:00Z',
        )
        collect(
            conn,
            runner=lambda argv: 'gemini-4-neon-high\tGemini 4 Neon (High)\n',
            agents=['antigravity'],
            now='2026-11-19T10:00:00Z',
        )
        conn.close()

        fake_map = [
            {
                'agent': 'antigravity',
                'model': 'gemini-4-neon',
                'effort': 'high',
                'aa_slug': 'synth-neon-high',
                'pool': 'gemini',
            }
        ]
        with patch('opena2a.cli_models.load_mapping', return_value=fake_map):
            code, stdout, _ = self._run_main(['models', 'list'])
        self.assertEqual(code, 0)
        lines = [line for line in stdout.splitlines() if line.strip()]
        self.assertIn('gemini-4-neon', stdout)
        self.assertEqual(
            lines[-1],
            'Intelligence and price data: Artificial Analysis (https://artificialanalysis.ai), snapshot 2026-11-19T10:00:00Z',
        )

    def test_refresh_without_key_exits_2_without_traceback(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('AA_API_KEY', None)
            code, _, stderr = self._run_main(['models', 'refresh-aa'])
        self.assertEqual(code, 2)
        self.assertIn('aa_no_key', stderr)
        self.assertNotIn('Traceback', stderr)

    def test_refresh_aa_and_inventory_commands(self):
        page1 = (FIXTURES / 'aa_page1.json').read_bytes()
        page2 = (FIXTURES / 'aa_page2.json').read_bytes()

        def fake_opener(req, timeout=30):
            if req.full_url.endswith('?page=1'):
                return _FakeResponse(page1)
            return _FakeResponse(page2)

        with patch.dict(os.environ, {'AA_API_KEY': 'fake-key'}), \
             patch('opena2a.cli_models.urllib.request.urlopen', side_effect=fake_opener):
            code, stdout, stderr = self._run_main(['models', 'refresh-aa'])
        self.assertEqual(code, 0, stderr)
        self.assertIn(
            'saved 4 models (II v5) from Artificial Analysis (https://artificialanalysis.ai)',
            stdout,
        )

        with patch(
            'opena2a.cli_models.run_command',
            return_value='gemini-4-neon-high\tGemini 4 Neon (High)\n',
        ):
            code, stdout, _ = self._run_main(['models', 'inventory', '--agent', 'antigravity'])
        self.assertEqual(code, 0)
        self.assertIn('antigravity: ok (1 models)', stdout)

    def test_omitted_aa_slug_has_no_missing_slug_warning(self):
        conn = open_db()
        save_snapshot(
            conn,
            5,
            [
                {
                    'slug': 'synth-neon-high',
                    'name': 'Synth Neon (High)',
                    'evaluations': {'artificial_analysis_intelligence_index': 58.0},
                }
            ],
            '2026-11-19T10:00:00Z',
        )
        collect(
            conn,
            runner=lambda argv: (
                'gemini-pro-orchestrator\tOrchestrator (Carbon)\n'
                'gemini-4-neon-high\tGemini 4 Neon (High)\n'
            ),
            agents=['antigravity'],
            now='2026-11-19T10:00:00Z',
        )
        conn.close()

        fake_map = [
            {
                'agent': 'antigravity',
                'model': 'gemini-pro-orchestrator',
                'pool': 'gemini',
            },
            {
                'agent': 'antigravity',
                'model': 'gemini-4-neon',
                'effort': 'high',
                'aa_slug': 'missing-from-aa',
                'pool': 'gemini',
            },
        ]
        with patch('opena2a.cli_models.load_mapping', return_value=fake_map):
            code, stdout, stderr = self._run_main(['models', 'list', '--json'])
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        by_model = {r['model']: r for r in payload['rows']}
        self.assertEqual(by_model['gemini-pro-orchestrator']['tier'], 'unknown')
        self.assertIsNone(by_model['gemini-pro-orchestrator']['aa_slug'])
        self.assertEqual(by_model['gemini-4-neon']['tier'], 'unknown')
        self.assertIn('aa_slug_missing:missing-from-aa', payload['warnings'])
        self.assertEqual(
            [w for w in payload['warnings'] if w.startswith('aa_slug_missing:')],
            ['aa_slug_missing:missing-from-aa'],
        )
        self.assertIn('warning: aa_slug_missing:missing-from-aa', stderr)

    def test_legacy_demo_still_parses(self):
        class FakeServer:
            server_port = 8765
            served = False
            closed = False

            def serve_forever(self):
                self.served = True

            def server_close(self):
                self.closed = True

        server = FakeServer()
        with patch('opena2a.__main__.create_server', return_value=server) as create, \
             patch('opena2a.__main__.webbrowser.open') as browser, \
             patch('sys.stdout', new_callable=io.StringIO):
            code = main(['--demo', '--no-open'])
        self.assertEqual(code, 0)
        create.assert_called_once()
        browser.assert_not_called()
        self.assertTrue(server.served)
        self.assertTrue(server.closed)

    def test_inventory_rejects_unknown_agent_without_db_entry(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                main(['models', 'inventory', '--agent', 'agy'])
        self.assertEqual(ctx.exception.code, 2)
        conn = open_db()
        self.addCleanup(conn.close)
        self.assertNotIn('agy', latest_inventory(conn))

    def test_list_rejects_unknown_agent_and_tier(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx1:
                main(['models', 'list', '--agent', 'agy'])
        self.assertEqual(ctx1.exception.code, 2)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx2:
                main(['models', 'list', '--tier', 'bogus'])
        self.assertEqual(ctx2.exception.code, 2)

        code, _, _ = self._run_main(['models', 'list', '--tier', 'unknown', '--json'])
        self.assertEqual(code, 0)

    def test_list_uses_utc_today(self):
        captured = {}
        real_build = __import__('opena2a.cli_models', fromlist=['build_catalog']).build_catalog

        def spy_build(*args, **kwargs):
            captured['today'] = kwargs.get('today')
            return real_build(*args, **kwargs)

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                self.assertEqual(tz, timezone.utc)
                return datetime(2026, 11, 18, 23, 30, tzinfo=timezone.utc)

        with patch('opena2a.cli_models.datetime', FakeDateTime), \
             patch('opena2a.cli_models.build_catalog', side_effect=spy_build):
            code, _, _ = self._run_main(['models', 'list', '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(captured['today'], date(2026, 11, 18))

    def test_refresh_aa_page2_failure_leaves_snapshots_unchanged(self):
        conn = open_db()
        save_snapshot(
            conn,
            5,
            [
                {
                    'slug': 'existing-model',
                    'name': 'Existing',
                    'evaluations': {'artificial_analysis_intelligence_index': 55.0},
                }
            ],
            '2026-11-18T00:00:00Z',
        )
        conn.close()

        page1 = (FIXTURES / 'aa_page1.json').read_bytes()

        def failing_page2(req, timeout=30):
            if req.full_url.endswith('?page=1'):
                return _FakeResponse(page1)
            raise OSError('connection reset on page 2')

        with patch.dict(os.environ, {'AA_API_KEY': 'fake-key'}), \
             patch('opena2a.cli_models.urllib.request.urlopen', side_effect=failing_page2):
            code, _, stderr = self._run_main(['models', 'refresh-aa'])
        self.assertEqual(code, 2)
        self.assertIn('aa_network', stderr)

        conn2 = open_db()
        self.addCleanup(conn2.close)
        count = conn2.execute('SELECT COUNT(*) FROM aa_snapshots').fetchone()[0]
        self.assertEqual(count, 1)

    def test_list_label_error_exits_2_without_traceback(self):
        self.config.mkdir(parents=True, exist_ok=True)
        bad_labels = self.config / 'labels.toml'
        bad_labels.write_text('schema_version = 2\n', encoding='utf-8')

        code, _, stderr = self._run_main(['models', 'list'])
        self.assertEqual(code, 2)
        self.assertIn('label_schema_version', stderr)
        self.assertIn(str(bad_labels), stderr)
        self.assertNotIn('Traceback', stderr)

    def test_list_mapping_error_exits_2_without_traceback(self):
        bad_data = self.root / 'bad_data'
        (bad_data / 'rules').mkdir(parents=True, exist_ok=True)
        (bad_data / 'rules' / 'tiers.toml').write_text(
            (Path(__file__).resolve().parents[1] / 'opena2a' / 'data' / 'rules' / 'tiers.toml').read_text(encoding='utf-8'),
            encoding='utf-8',
        )
        (bad_data / 'labels.toml').write_text('schema_version = 1\n', encoding='utf-8')
        (bad_data / 'aa-map.toml').write_text(
            'schema_version = 1\n[[entries]]\nagent = "agy"\nmodel = "m"\npool = "gemini"\n',
            encoding='utf-8',
        )

        with patch('opena2a.cli_models.DATA_DIR', bad_data):
            code, _, stderr = self._run_main(['models', 'list'])
        self.assertEqual(code, 2)
        self.assertIn('mapping_agent', stderr)
        self.assertIn('index=0', stderr)
        self.assertNotIn('Traceback', stderr)

    def test_unexpected_exception_in_each_subcommand_exits_2_without_traceback(self):
        with patch.dict(os.environ, {'AA_API_KEY': 'fake-key'}), \
             patch('opena2a.cli_models.fetch_models', side_effect=RuntimeError('boom')):
            code, _, stderr = self._run_main(['models', 'refresh-aa'])
        self.assertEqual(code, 2)
        self.assertEqual(stderr.strip(), 'aa_failed')
        self.assertNotIn('Traceback', stderr)

        with patch('opena2a.cli_models.collect', side_effect=RuntimeError('boom')):
            code, _, stderr = self._run_main(['models', 'inventory'])
        self.assertEqual(code, 2)
        self.assertEqual(stderr.strip(), 'store_failed')
        self.assertNotIn('Traceback', stderr)

        with patch('opena2a.cli_models.build_catalog', side_effect=RuntimeError('boom')):
            code, _, stderr = self._run_main(['models', 'list'])
        self.assertEqual(code, 2)
        self.assertEqual(stderr.strip(), 'catalog_failed')
        self.assertNotIn('Traceback', stderr)


if __name__ == '__main__':
    unittest.main()
