import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class SessionCliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, '-m', 'opena2a', *args],
            capture_output=True, text=True, timeout=15,
        )

    def test_session_help_lists_public_commands(self):
        result = self.run_cli('session', '--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Agent Session (AS)', result.stdout)
        for command in ('handoff', 'continue', 'distill', 'search', 'inspect', 'read', 'relocate'):
            self.assertRegex(result.stdout, rf'(?m)^\s+{command}\s+')
        self.assertNotIn('resume', result.stdout)

    def test_delegated_help_matches_compatibility_alias(self):
        for command in ('handoff', 'continue', 'distill', 'search'):
            with self.subTest(command=command):
                session = self.run_cli('session', command, '--help')
                alias = self.run_cli('handoff', command, '--help')
                self.assertEqual((session.returncode, session.stderr), (0, ''))
                self.assertEqual((alias.returncode, alias.stderr), (0, ''))
                self.assertIn(f'usage: opena2a session {command}', session.stdout)
                self.assertEqual(
                    session.stdout,
                    alias.stdout.replace(f'opena2a handoff {command}', f'opena2a session {command}'),
                )

    def test_search_matches_compatibility_alias(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            transcript = root / 'synthetic.jsonl'
            transcript.write_text(json.dumps({
                'step_index': 6, 'role': 'user', 'content': 'Synthetic checkpoint for session search',
            }) + '\n', encoding='utf-8')
            flags = ('--engine', 'embedded', '--path', str(transcript),
                     '--db', str(root / 'index.sqlite'), '--json')
            for query, expected_code in (('checkpoint', 0), ('ab', 2)):
                with self.subTest(query=query):
                    session = self.run_cli('session', 'search', query, *flags)
                    alias = self.run_cli('handoff', 'search', query, *flags)
                    self.assertEqual(session.returncode, expected_code, session.stderr)
                    self.assertEqual(
                        (session.returncode, session.stdout, session.stderr),
                        (alias.returncode, alias.stdout, alias.stderr),
                    )
                    if expected_code == 0:
                        payload = json.loads(session.stdout)
                        self.assertEqual(payload['total_hits'], 1)
                        self.assertEqual(payload['results'][0]['matched_turns'], [6])
