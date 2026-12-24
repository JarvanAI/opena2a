import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from opena2a.catalog.inventory import (
    CliModel,
    EFFORTS,
    InventoryError,
    collect,
    latest_inventory,
    parse_agy,
    parse_codex_cache,
    parse_cursor,
    parse_grok,
    parse_opencode,
    run_command,
    static_models,
    valid_model_id,
)
from opena2a.runner import CommandError, run_command as run_read_only_command
from opena2a.store import open_db

FIXTURES = Path(__file__).parent / 'fixtures' / 'cli'


class CatalogInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env_patch = patch.dict(
            os.environ,
            {
                'OPENA2A_DATA_DIR': str(self.root / 'data'),
                'OPENA2A_CONFIG_DIR': str(self.root / 'config'),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.conn = open_db()
        self.addCleanup(self.conn.close)

    def test_efforts_order(self):
        self.assertEqual(EFFORTS, ('low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent'))

    def test_parse_agy_effort_and_orchestrator(self):
        text = (FIXTURES / 'agy_models.txt').read_text(encoding='utf-8')
        models = parse_agy(text)
        self.assertIn(
            CliModel('antigravity', 'gemini-4-neon', 'high', 'gemini-4-neon-high'),
            models,
        )
        self.assertIn(
            CliModel('antigravity', 'gemini-pro-orchestrator-neon', None, 'gemini-pro-orchestrator-neon'),
            models,
        )
        self.assertIn(
            CliModel('antigravity', 'gemini-pro-orchestrator', None, 'gemini-pro-orchestrator'),
            models,
        )
        self.assertEqual(len(models), 5)

    def test_parse_grok_strips_default_marker(self):
        text = (FIXTURES / 'grok_models.txt').read_text(encoding='utf-8')
        models = parse_grok(text)
        names = {m.model for m in models}
        self.assertEqual(names, {'grok-4.7', 'grok-4.7-build-fast', 'grok-4.6'})
        self.assertTrue(all('(default)' not in m.model and '(default)' not in m.cli_model_id for m in models))
        efforts_for_47 = [m.effort for m in models if m.model == 'grok-4.7']
        self.assertEqual(efforts_for_47, ['low', 'medium', 'high', 'xhigh'])

    def test_parse_cursor_skips_header_and_auto(self):
        text = (FIXTURES / 'cursor_models.txt').read_text(encoding='utf-8')
        models = parse_cursor(text)
        self.assertEqual(
            models,
            [
                CliModel('cursor', 'grok-4.7-high', None, 'grok-4.7-high'),
                CliModel('cursor', 'composer-2.5', None, 'composer-2.5'),
            ],
        )

    def test_parse_cursor_and_grok_unified_grok_build_2_0_format(self):
        text = (
            'You are logged in with cursor.com.\n\n'
            'Default model: grok-4.7\n\n'
            'Available models:\n'
            '  - default\n'
            '  * grok-4.7 (default)\n'
            '  - composer-2.5\n'
            '  - claude-opus-5-6\n'
        )
        grok_models = parse_grok(text)
        self.assertNotIn('default', {m.model for m in grok_models})
        self.assertIn(CliModel('grok', 'grok-4.7', 'high', 'grok-4.7'), grok_models)

        cursor_models = parse_cursor(text)
        self.assertNotIn('default', {m.model for m in cursor_models})
        self.assertIn(CliModel('cursor', 'grok-4.7', None, 'grok-4.7'), cursor_models)
        self.assertIn(
            CliModel('cursor', 'grok-4.7-high', None, 'grok-4.7[reasoning_effort=high]'),
            cursor_models,
        )
        self.assertIn(CliModel('cursor', 'composer-2.5', None, 'composer-2.5'), cursor_models)
        self.assertIn(CliModel('cursor', 'claude-opus-5-6', None, 'claude-opus-5-6'), cursor_models)

    def test_parse_codex_ignores_hidden_and_identity(self):
        obj = json.loads((FIXTURES / 'codex_models_cache.json').read_text(encoding='utf-8'))
        models = parse_codex_cache(obj)
        self.assertEqual(
            models,
            [
                CliModel('codex', 'gpt-6.2-sol', 'low', 'gpt-6.2-sol'),
                CliModel('codex', 'gpt-6.2-sol', 'high', 'gpt-6.2-sol'),
            ],
        )
        serialized = repr(models)
        self.assertNotIn('gpt-reserve', serialized)
        self.assertNotIn('fake-account-secret-123', serialized)
        self.assertNotIn('fake-user@example.com', serialized)

    def test_parse_opencode_and_param_validation(self):
        text = (
            'google-ai-plan/gemini-4-neon\n'
            'google-ai-plan/gemini-4-carbon\n'
            'google-ai-plan/gemini-4-hydrogen\n'
            'opencode/big-pickle\n'
        )
        models = parse_opencode(text)
        self.assertIn(CliModel('opencode', 'gemini-4-neon', 'high', 'google-ai-plan/gemini-4-neon#high'), models)
        self.assertIn(CliModel('opencode', 'gemini-4-neon', 'xhigh', 'google-ai-plan/gemini-4-neon#xhigh'), models)
        self.assertIn(CliModel('opencode', 'gemini-4-carbon', 'high', 'google-ai-plan/gemini-4-carbon#high'), models)
        self.assertNotIn(CliModel('opencode', 'gemini-4-carbon', 'xhigh', 'google-ai-plan/gemini-4-carbon#xhigh'), models)
        self.assertIn(CliModel('opencode', 'opencode:big-pickle', None, 'opencode/big-pickle'), models)
        self.assertTrue(valid_model_id('google-ai-plan/gemini-4-neon#high', allow_params=True))
        self.assertFalse(valid_model_id('google-ai-plan/gemini-4-neon#high', allow_params=False))
        self.assertFalse(valid_model_id('../bad/model#high', allow_params=True))
        self.assertFalse(valid_model_id('google-ai-plan/gemini-4-neon;rm', allow_params=True))

    def test_static_models_claude_and_dsh(self):
        claude = static_models('claude')
        self.assertIn(CliModel('claude', 'opus', 'max', 'opus'), claude)
        self.assertIn(CliModel('claude', 'claude-opus-5-5', 'high', 'claude-opus-5-5'), claude)
        self.assertEqual(len(claude), 5 * 5)
        dsh = static_models('dsh')
        self.assertEqual({m.model for m in dsh}, {'deepseek-flash', 'deepseek-v4-pro'})

    def test_run_command_error_mapping_and_no_stdout_leak(self):
        with patch('opena2a.runner.subprocess.Popen', side_effect=FileNotFoundError):
            with self.assertRaises(InventoryError) as ctx:
                run_command(['missing-cli'])
            self.assertEqual(ctx.exception.code, 'not_installed')

        with (
            patch('opena2a.runner.subprocess.Popen') as popen,
            patch('opena2a.runner.os.killpg', create=True),
        ):
            process = popen.return_value.__enter__.return_value
            process.communicate.side_effect = [subprocess.TimeoutExpired(['slow'], 30), ('', '')]
            with self.assertRaises(InventoryError) as ctx:
                run_command(['slow'])
            self.assertEqual(ctx.exception.code, 'timeout')

        with self.assertRaises(InventoryError) as ctx:
            run_command([sys.executable, '-c', 'print("SECRET_STDOUT"); raise SystemExit(7)'])
        self.assertEqual(ctx.exception.code, 'exit_7')
        self.assertNotIn('SECRET_STDOUT', str(ctx.exception))

    @unittest.skipUnless(os.name == 'posix', 'POSIX process groups')
    def test_keyboard_interrupt_kills_process_group(self):
        interrupt = KeyboardInterrupt()
        with (
            patch('opena2a.runner.subprocess.Popen') as popen,
            patch('opena2a.runner.os.killpg') as killpg,
        ):
            process = popen.return_value.__enter__.return_value
            process.pid = 1234
            process.communicate.side_effect = interrupt

            with self.assertRaises(KeyboardInterrupt) as ctx:
                run_read_only_command(['slow'])

            killpg.assert_called_once_with(process.pid, signal.SIGKILL)
            self.assertIs(ctx.exception, interrupt)

    @unittest.skipUnless(os.name == 'posix', 'POSIX process groups')
    def test_timeout_kills_process_group(self):
        import fcntl

        script = """
import subprocess
import sys

child = '''
import fcntl
import sys
import time

with open(sys.argv[1], 'w') as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    handle.write('ready')
    handle.flush()
    time.sleep(5)
'''
subprocess.Popen([sys.executable, '-c', child, sys.argv[1]])
"""
        lock = self.root / 'child.lock'
        with self.assertRaises(CommandError) as ctx:
            run_read_only_command([sys.executable, '-c', script, str(lock)], timeout=1)
        self.assertEqual(ctx.exception.code, 'timeout')
        with lock.open() as handle:
            self.assertEqual(handle.read(), 'ready')
            for _ in range(20):
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(0.01)
                else:
                    return
            self.fail('descendant kept its file lock after timeout')

    def test_collect_isolates_failures(self):
        agy_out = (FIXTURES / 'agy_models.txt').read_text(encoding='utf-8')
        cursor_out = (FIXTURES / 'cursor_models.txt').read_text(encoding='utf-8')

        def fake_runner(argv):
            if argv[0] == 'agy':
                return agy_out
            if argv[0] == 'grok':
                raise InventoryError('not_installed')
            if argv[0] == 'cursor-agent':
                return cursor_out
            if argv[0] == 'opencode':
                return 'google-ai-plan/gemini-4-neon\n'
            raise AssertionError(f'Unexpected command: {argv}')

        results = collect(
            self.conn,
            runner=fake_runner,
            codex_cache_path=FIXTURES / 'codex_models_cache.json',
            now='2026-11-19T12:00:00Z',
        )
        self.assertEqual(results['grok'], 'not_installed')
        self.assertEqual(results['antigravity'], 'ok')
        self.assertEqual(results['cursor'], 'ok')
        self.assertEqual(results['codex'], 'ok')
        self.assertEqual(results['claude'], 'ok')
        self.assertEqual(results['dsh'], 'ok')
        self.assertEqual(results['opencode'], 'ok')

    def test_empty_output_keeps_previous(self):
        agy_out = (FIXTURES / 'agy_models.txt').read_text(encoding='utf-8')

        res1 = collect(
            self.conn,
            runner=lambda argv: agy_out,
            agents=['antigravity'],
            now='2026-11-19T10:00:00Z',
        )
        self.assertEqual(res1, {'antigravity': 'ok'})

        res2 = collect(
            self.conn,
            runner=lambda argv: 'Please log in to continue\n',
            agents=['antigravity'],
            now='2026-11-19T11:00:00Z',
        )
        self.assertEqual(res2, {'antigravity': 'empty'})

        inv = latest_inventory(self.conn)
        self.assertEqual(inv['antigravity']['observed_at'], '2026-11-19T10:00:00Z')
        self.assertEqual(len(inv['antigravity']['models']), 5)
        self.assertEqual(inv['antigravity']['last_error'], 'empty')
        self.assertEqual(inv['antigravity']['last_error_at'], '2026-11-19T11:00:00Z')

    def test_collect_rejects_unknown_agent_without_writing_db(self):
        with self.assertRaises(InventoryError) as ctx:
            collect(self.conn, agents=['agy'], now='2026-11-19T12:00:00Z')
        self.assertEqual(ctx.exception.code, 'unknown_agent')
        self.assertNotIn('agy', latest_inventory(self.conn))
        row_count = self.conn.execute('SELECT COUNT(*) FROM inventory_runs').fetchone()[0]
        self.assertEqual(row_count, 0)

    def test_run_command_replaces_non_utf8_bytes(self):
        out = run_command([
            sys.executable,
            '-c',
            'import sys; sys.stdout.buffer.write(b"ok\\xff\\n")',
        ])
        self.assertEqual(out, 'ok\ufffd\n')

    def test_collect_catches_unexpected_exception_as_parse_error(self):
        agy_out = (FIXTURES / 'agy_models.txt').read_text(encoding='utf-8')
        cursor_out = (FIXTURES / 'cursor_models.txt').read_text(encoding='utf-8')

        def fake_runner(argv):
            if argv[0] == 'agy':
                return agy_out
            if argv[0] == 'grok':
                raise ValueError('SECRET_STDOUT_LEAK')
            if argv[0] == 'cursor-agent':
                return cursor_out
            if argv[0] == 'opencode':
                return 'google-ai-plan/gemini-4-neon\n'
            raise AssertionError(f'Unexpected command: {argv}')

        results = collect(
            self.conn,
            runner=fake_runner,
            codex_cache_path=FIXTURES / 'codex_models_cache.json',
            now='2026-11-19T12:00:00Z',
        )
        self.assertEqual(results['grok'], 'parse_error')
        self.assertEqual(results['antigravity'], 'ok')
        self.assertEqual(results['cursor'], 'ok')
        self.assertEqual(results['codex'], 'ok')
        self.assertEqual(results['claude'], 'ok')
        self.assertEqual(results['dsh'], 'ok')
        self.assertEqual(results['opencode'], 'ok')
        inv = latest_inventory(self.conn)
        self.assertEqual(inv['grok']['last_error'], 'parse_error')
        errors = [r['error'] for r in self.conn.execute('SELECT error FROM inventory_runs').fetchall() if r['error']]
        self.assertTrue(all('SECRET_STDOUT_LEAK' not in e for e in errors))

    def test_codex_observed_at_uses_collection_time_not_cache_fetched_at(self):
        cache_path = self.root / 'codex_cache.json'
        cache_obj = json.loads((FIXTURES / 'codex_models_cache.json').read_text(encoding='utf-8'))
        cache_obj['fetched_at'] = '2026-10-01T00:00:00Z'
        cache_path.write_text(json.dumps(cache_obj), encoding='utf-8')

        results = collect(
            self.conn,
            agents=['codex'],
            codex_cache_path=cache_path,
            now='2026-11-19T12:00:00Z',
        )
        self.assertEqual(results, {'codex': 'ok'})
        inv = latest_inventory(self.conn)
        self.assertEqual(inv['codex']['observed_at'], '2026-11-19T12:00:00Z')


if __name__ == '__main__':
    unittest.main()
