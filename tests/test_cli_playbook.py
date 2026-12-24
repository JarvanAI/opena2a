import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.ops.playbooks import load_playbooks


class PackagedPlaybookTests(unittest.TestCase):
    def test_strategy_checklist_is_listed_and_readable(self):
        def cli(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(['playbook', *args, '--json']), 0)
            return json.loads(out.getvalue())

        book_id = 'P-strategy-rule-checklist'
        self.assertIn(book_id, {row['id'] for row in cli('list')['playbooks']})
        body = cli('show', book_id)['body']
        for evidence in ('confirm_with_human', 'tier', 'plan exclusions', 'strategy check',
                         'dispatch_recorded', 'strategy diff', '--mark-reviewed'):
            self.assertIn(evidence, body)

    def test_safeguard_fallback_playbook_is_listed_and_readable(self):
        def cli(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(['playbook', *args, '--json']), 0)
            return json.loads(out.getvalue())

        book_id = 'P-safeguard-fallback'
        self.assertIn(book_id, {row['id'] for row in cli('list')['playbooks']})
        body = cli('show', book_id)['body']
        for evidence in ('Claude 5.6', 'claude-opus-5-5', 'safeguard_fallback', 'notify the Human'):
            self.assertIn(evidence, body)

    def test_tested_versions_are_records_not_gates(self):
        playbook = load_playbooks()['P-agyw-launch']

        self.assertEqual(playbook.versions['agy'], {'min': '1.5.13', 'max': '1.5.14'})
        self.assertFalse(hasattr(playbook, 'supports'))

    def test_list_works_without_user_configuration(self):
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as empty:
            with patch.dict('os.environ', {'XDG_CONFIG_HOME': empty, 'XDG_DATA_HOME': empty}):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    status = self.run_cli()
            self.assertEqual(list(Path(empty).iterdir()), [])
        self.assertEqual(status, 0)
        self.assertEqual(err.getvalue(), '')
        self.assertIsInstance(json.loads(out.getvalue())['playbooks'], list)

    def test_agy_global_handbook_records_live_evidence_and_pending_checks(self):
        resource = Path(__file__).parents[1] / 'opena2a/data/playbooks/P-agy-global-switch.md'
        self.assertTrue(resource.is_file())
        body = resource.read_text(encoding='utf-8')
        for check, evidence in (
            ('Experiment 1', 'refresh its in-memory credential and write it back'),
            ('Experiment 2', 'Conversations can reattach after switching'),
            ('Experiment 3', 'Original tabs and history can recover'),
            ('Experiment 4', 'Two interrupted sessions received one continuation each'),
            ('One-hour observation', 'The record covers only the first few minutes'),
        ):
            with self.subTest(check=check):
                row = next(line for line in body.splitlines() if line.startswith(f'| {check}'))
                self.assertIn(evidence, row)

    @staticmethod
    def run_cli():
        try:
            return main(['playbook', 'list', '--json'])
        except SystemExit as error:
            return error.code


ENTRY = """[[playbooks]]
id = "P-codex-switch"
title = "Codex account recovery"
operation = "codex_switch"
file = "P-codex-switch.md"
versions = { codex = { min = "1.2.9", max = "1.2.11" } }
"""


class PlaybookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'index.toml').write_text(ENTRY, encoding='utf-8')
        (self.root / 'P-codex-switch.md').write_text('# Recovery\n', encoding='utf-8')

    def cli(self, *args):
        from opena2a.ops import playbooks

        out, err = io.StringIO(), io.StringIO()
        with patch.object(playbooks, 'resource_root', return_value=self.root):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status = main(['playbook', *args])
        return status, out.getvalue(), err.getvalue()

    def test_default_list_and_explicit_list_share_index(self):
        self.assertEqual(self.cli(), self.cli('list'))
        status, out, err = self.cli('list')
        self.assertEqual((status, err), (0, ''))
        self.assertIn('P-codex-switch  Codex account recovery', out)
        self.assertIn('codex 1.2.9–1.2.11', out)
        row, = json.loads(self.cli('--json')[1])['playbooks']
        self.assertEqual(row['id'], 'P-codex-switch')
        self.assertEqual(row['versions']['codex'], {'min': '1.2.9', 'max': '1.2.11'})

    def test_show_reads_bundled_markdown(self):
        self.assertEqual(self.cli('show', 'P-codex-switch'), (0, '# Recovery\n', ''))
        self.assertEqual(
            json.loads(self.cli('show', 'P-codex-switch', '--json')[1])['body'],
            '# Recovery\n',
        )

    def test_unknown_id_uses_fixed_diagnostic(self):
        self.assertEqual(self.cli('show', 'unknown'), (2, '', 'playbook_unknown\n'))

    def test_invalid_index_fails_closed(self):
        for source in (
            ENTRY + ENTRY,
            ENTRY.replace('file = "P-codex-switch.md"', 'file = "../P-codex-switch.md"'),
            ENTRY.replace('operation = "codex_switch"', 'operation = "shell"'),
            ENTRY.replace('min = "1.2.9"', 'min = "1.2.12"'),
        ):
            with self.subTest(source=source):
                (self.root / 'index.toml').write_text(source, encoding='utf-8')
                self.assertEqual(self.cli(), (2, '', 'playbook_index_invalid\n'))
