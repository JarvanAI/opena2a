from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import os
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
        self.log.write_text(''.join(json.dumps(item) + '\n' for item in records), encoding='utf-8')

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
            ('search', cli.search_main, ['Synthetic checkpoint', '--engine', 'embedded', '--path', str(self.log), '--json']),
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
                    if name == 'search':
                        self.assertEqual(json.loads(new[1])['total_hits'], 1)
                        text_args = args[:-1]
                        self.assertIn('Synthetic checkpoint', self.invoke(compat, *text_args)[1])
                        self.assertEqual(self.invoke(compat, *text_args), self.invoke(main, 'handoff', name, *text_args))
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
        if os.name == 'posix':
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
        ]}]), encoding='utf-8')
        codex = self.root / 'rollout-fixture.jsonl'
        rows = [{'type': 'response_item', 'payload': {'type': 'message', 'role': role,
                 'content': [{'type': 'output_text', 'text': message}]}}
                for role, message in [('system', 'private system'), ('assistant', 'public reply')]]
        codex.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        for provider, path in [('cursor', cursor), ('codex', codex)]:
            code, out, err = self.invoke(main, 'handoff', 'continue', '--from', provider, '--file', str(path))
            self.assertEqual((code, err), (0, ''))
            self.assertIn('public reply', out)
            self.assertNotIn('private', out)

    def test_continue_reports_corruption_and_recovers_cursor_prompt_history(self):
        malformed = self.root / 'corrupted.jsonl'
        malformed.write_text('{invalid\n', encoding='utf-8')
        cursor = self.root / 'store.db'
        cursor.write_text('invalid sqlite', encoding='utf-8')
        for provider, path in [('claude', malformed), ('cursor', cursor)]:
            code, out, err = self.invoke(main, 'handoff', 'continue', '--from', provider, '--file', str(path))
            self.assertEqual((code, out), (2, ''))
            self.assertIn('corrupted_', err)
        (self.root / 'prompt_history.json').write_text(json.dumps(['Synthetic prompt']), encoding='utf-8')
        self.assertIn('Synthetic prompt', self.invoke(main, 'handoff', 'continue',
                      '--from', 'cursor', '--file', str(cursor))[1])

    def test_search_explicit_inputs_take_precedence_and_errors_exit_two(self):
        from opena2a.handoff import cli

        with patch('opena2a.handoff.search.router.AgentsViewAdapter') as agent:
            from opena2a.handoff.search.base import SearchEnvelope
            agent.return_value.available.return_value = True
            agent.return_value.search.return_value = SearchEnvelope('Synthetic checkpoint', 'agentsview', None)
            code, out, err = self.invoke(cli.search_main, 'Synthetic checkpoint', '--path', str(self.log), '--json')
            self.assertEqual((code, err), (0, ''))
            self.assertGreater(len(json.loads(out)['results']), 0)
            agent.assert_not_called()
            code, out, err = self.invoke(cli.search_main, 'Synthetic checkpoint', '--engine', 'agentsview',
                                          '--path', str(self.log))
            self.assertEqual((code, out), (2, ''))
            self.assertIn('agentsview', err)
            agent.assert_not_called()

        missing = self.root / 'missing'
        invalid = self.root / 'invalid.sqlite'
        invalid.write_text('not a sqlite database', encoding='utf-8')
        link = self.root / 'link.sqlite'
        link.symlink_to(invalid)
        for path in (missing, invalid, link):
            flags = ['--path' if path == missing else '--db', str(path)]
            self.assertEqual(self.invoke(cli.search_main, 'Synthetic checkpoint', *flags)[0], 2)
        huge = self.root / 'huge.jsonl'
        with huge.open('wb') as handle:
            handle.truncate(64 * 1024 * 1024 + 1)
        code, out, err = self.invoke(cli.search_main, 'Synthetic checkpoint', '--path', str(huge))
        self.assertEqual((code, out), (2, ''))
        self.assertIn('transcript_too_large', err)

    def test_handoff_outputs_use_private_paths_and_report_write_failures(self):
        from opena2a.handoff import cli

        for entry, base, flag in (
            (cli.handoff_main, ['--summary', 'Synthetic summary'], '--output'),
            (cli.distill_main, ['--from', 'claude', '--file', str(self.log)], '--output-playbook'),
            (cli.distill_main, ['--from', 'claude', '--file', str(self.log)], '--output-handoff'),
        ):
            with self.subTest(flag=flag):
                destination = self.root / flag[2:] / 'output'
                self.assertEqual(self.invoke(entry, *base, flag, str(destination))[0], 0)
                if os.name == 'posix':
                    self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(destination.parent.stat().st_mode & 0o777, 0o700)
                code, out, err = self.invoke(entry, *base, flag, str(destination.parent))
                self.assertEqual((code, out), (2, ''))
                self.assertEqual(err, 'Error: output_write_failed\n')

    def test_search_default_index_directory_rejects_links_and_tightens_mode(self):
        from opena2a.handoff import cli

        parent = self.root / 'data' / 'handoff'
        parent.mkdir(parents=True)
        parent.chmod(0o755)
        args = ['Synthetic checkpoint', '--path', str(self.log), '--engine', 'embedded']
        self.assertEqual(self.invoke(cli.search_main, *args)[0], 0)
        if os.name == 'posix':
            self.assertEqual(parent.stat().st_mode & 0o777, 0o700)
        parent.rename(parent.with_name('existing'))
        parent.symlink_to(parent.with_name('existing'), target_is_directory=True)
        self.assertEqual(self.invoke(cli.search_main, *args)[0], 2)

    def test_continue_cli_anchor_is_unique_and_ignores_internal_claude_turns(self):
        from opena2a.handoff.cli import continue_main

        lines = [
            {'uuid': 'fixture-thought', 'type': 'assistant', 'message': {'content': [
                {'type': 'thinking', 'thinking': 'private thought'}]}},
            {'uuid': 'fixture-result', 'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'content': 'private tool output'}]}},
            {'uuid': 'fixture-reminder', 'type': 'user', 'message': {
                'content': '<system-reminder>private notification</system-reminder>'}},
        ]
        with self.log.open('a') as handle:
            handle.writelines(json.dumps(line) + '\n' for line in lines)
        args = ['--from', 'claude', '--file', str(self.log), '--after', 'fixture-anchor']
        for entry, prefix in ((continue_main, []), (main, ['handoff', 'continue'])):
            code, out, err = self.invoke(entry, *prefix, *args)
            self.assertEqual((code, err), (0, ''))
            self.assertIn('Synthetic public result', out)
            for hidden in ('private', 'Synthetic checkpoint'):
                self.assertNotIn(hidden, out)
        with self.log.open('a') as handle:
            handle.write(json.dumps({'type': 'user', 'uuid': 'fixture-anchor',
                                     'message': {'content': 'Duplicated anchor'}}) + '\n')
        code, out, err = self.invoke(continue_main, *args)
        self.assertEqual((code, out), (2, ''))
        self.assertIn('handoff_anchor_unverified', err)

    def test_session_distill_legacy_subcommands_and_validation(self):
        from opena2a.handoff import cli

        cases = [
            (['run', '--file', str(self.log)], 'Successfully distilled'),
            (['inspect', str(self.log)], 'claude-code'),
            (['send', '--summary', 'Synthetic envelope'], 'Synthetic envelope'),
            (['search', 'Synthetic checkpoint', '--path', str(self.log)], 'Synthetic checkpoint'),
        ]
        for args, expected in cases:
            with self.subTest(command=args[0]):
                code, out, err = self.invoke(cli.distill_main, *args)
                self.assertEqual((code, err), (0, ''))
                self.assertIn(expected, out)
        with self.assertRaises(SystemExit) as invalid:
            self.invoke(cli.handoff_main)
        self.assertEqual(invalid.exception.code, 2)
        self.assertEqual(self.invoke(cli.distill_main, '--inspect')[0], 2)
        with patch('opena2a.handoff.search.router.AgentsViewAdapter.available', return_value=False):
            code, out, err = self.invoke(cli.search_main, 'Synthetic checkpoint', '--engine', 'agentsview')
        self.assertEqual((code, out), (2, ''))
        self.assertIn('not available', err)
