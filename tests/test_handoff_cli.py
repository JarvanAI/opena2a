from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from opena2a.__main__ import main


class HandoffCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict('os.environ', {'OPENA2A_DATA_DIR': str(self.root / 'data')}))
        self.log = self.root / 'claude-fixture.jsonl'
        records = [
            {'type': 'user', 'uuid': 'fixture-anchor', 'message': {'content': 'Synthetic checkpoint'}},
            {'type': 'assistant', 'uuid': 'fixture-tool', 'message': {'content': [
                {'type': 'tool_use', 'name': 'fixture', 'input': {'hidden': 'synthetic internal'}}]}},
            {'type': 'assistant', 'uuid': 'fixture-answer', 'message': {'content': 'Synthetic public result'}},
        ]
        self.log.write_text(''.join(json.dumps(item) + '\n' for item in records))

    def invoke(self, entry, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = entry(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_handoff_legacy_commands_match(self):
        from opena2a.handoff import cli

        for name, compat, args in (
            ('handoff', cli.handoff_main, ['--summary', 'Synthetic summary']),
            ('continue', cli.continue_main, ['--from', 'claude', '--file', str(self.log)]),
            ('distill', cli.distill_main, ['--from', 'claude', '--file', str(self.log)]),
            ('search', cli.search_main, ['needle', '--engine', 'embedded', '--path', str(self.log), '--json']),
        ):
            with self.subTest(command=name):
                old = self.invoke(compat, *args)
                new = self.invoke(main, 'handoff', name, *args)
                self.assertEqual((old[0], new[0], old[2], new[2]), (0, 0, '', ''))
                if name == 'handoff':
                    self.assertEqual(json.loads(old[1])['summary'], json.loads(new[1])['summary'])
                elif name == 'distill':
                    self.assertEqual(old[1].splitlines()[1:], new[1].splitlines()[1:])
                else:
                    self.assertEqual(old[1], new[1])
        self.assertEqual(self.invoke(cli.continue_main), self.invoke(main, 'handoff', 'continue'))

    def test_continue_public_dialogue_and_checkpoint(self):
        from opena2a.handoff.engine import DistillationEngine

        engine = DistillationEngine()
        result = engine.read_dialogue(self.log, provider='claude', after='fixture-anchor')
        self.assertEqual([turn.content for turn in result.cleaned_turns], ['Synthetic public result'])
        with self.assertRaisesRegex(ValueError, 'handoff_anchor_unverified'):
            engine.read_dialogue(self.log, provider='claude', after='fixture-absent')

    def test_search_fallback_keeps_private_index(self):
        from opena2a.handoff.search.router import search_sessions

        with patch('opena2a.handoff.search.router.AgentsViewAdapter.available', return_value=False):
            found = search_sessions('Synthetic checkpoint', paths=[self.log])
        self.assertEqual(found.total_hits, 1)
        self.assertEqual(found.engine, 'embedded_fts5')
        index = self.root / 'data' / 'handoff' / 'index.sqlite'
        self.assertEqual(index.stat().st_mode & 0o777, 0o600)
        explicit = self.root / 'explicit.sqlite'
        search_sessions('Synthetic checkpoint', paths=[self.log], db_path=explicit, engine='embedded')
        self.assertTrue(explicit.exists())

    def test_continue_filters_cursor_internal_blocks_and_codex_system(self):
        cursor = self.root / 'cursor-export.json'
        cursor.write_text(json.dumps([{'role': 'assistant', 'content': [
            {'type': 'reasoning', 'text': 'private reasoning'},
            {'type': 'tool_result', 'content': 'private output'},
            {'type': 'text', 'text': 'public reply'},
        ]}]))
        codex = self.root / 'rollout-fixture.jsonl'
        rows = [{'type': 'response_item', 'payload': {'type': 'message', 'role': role,
                 'content': [{'type': 'output_text', 'text': message}]}}
                for role, message in [('system', 'private system'), ('assistant', 'public reply')]]
        codex.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        for provider, path in [('cursor', cursor), ('codex', codex)]:
            code, out, err = self.invoke(main, 'handoff', 'continue', '--from', provider, '--file', str(path))
            self.assertEqual((code, err), (0, ''))
            self.assertIn('public reply', out)
            self.assertNotIn('private', out)

    def test_continue_reports_corruption_and_recovers_cursor_prompt_history(self):
        malformed = self.root / 'corrupted.jsonl'
        malformed.write_text('{invalid\n')
        cursor = self.root / 'store.db'
        cursor.write_text('invalid sqlite')
        for provider, path in [('claude', malformed), ('cursor', cursor)]:
            code, out, err = self.invoke(main, 'handoff', 'continue', '--from', provider, '--file', str(path))
            self.assertEqual((code, out), (2, ''))
            self.assertIn('corrupted_', err)
        (self.root / 'prompt_history.json').write_text(json.dumps(['Synthetic prompt']))
        self.assertIn('Synthetic prompt', self.invoke(main, 'handoff', 'continue',
                      '--from', 'cursor', '--file', str(cursor))[1])
