import contextlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.catalog.aa import save_snapshot
from opena2a.catalog.inventory import collect
from opena2a.router.rules import ROLES, RULES_PATH, load_route_rules
from opena2a.store import open_db


class CliStrategyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = self.root / 'config'
        config.mkdir()
        self.data = self.root / 'data'
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(config), 'OPENA2A_DATA_DIR': str(self.data),
        }))
        (config / 'accounts.toml').write_text(
            '[[account]]\nid = "<claude-test>"\nagent = "claude"\nplan = "pro"\n', encoding='utf-8',
        )
        (config / 'account-labels.toml').write_text(
            '[labels]\n"<claude-test>" = "Fixture Private Display"\n', encoding='utf-8',
        )
        self.conn = self.enterContext(contextlib.closing(open_db()))
        now = '2030-01-01T12:00:00Z'
        collect(self.conn, agents=['claude'], now=now)
        save_snapshot(self.conn, 5, [{
            'slug': f'claude-{model}-{release}-{effort}',
            'name': model,
            'evaluations': {'artificial_analysis_intelligence_index': score},
            'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': 1}},
        } for model, release, effort, score in (
            ('fable', '5-2', 'high', 62), ('opus', '5-5', 'xhigh', 60), ('sonnet', '5-5', 'high', 55),
        )], now)

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              patch('subprocess.Popen', side_effect=AssertionError('unexpected subprocess')),
              patch('socket.create_connection', side_effect=AssertionError('unexpected network request')),
              patch('opena2a.cli_recommend.collect_quota', side_effect=AssertionError('unexpected collection'))):
            code = main(['strategy', *args])
        return code, out.getvalue(), err.getvalue()

    def snapshot(self, *args):
        code, out, err = self.invoke('snapshot', *args)
        self.assertEqual((code, err), (0, ''))
        return self.data / 'strategy' / out.strip()

    def test_snapshot_evaluates_entire_matrix_from_cache_without_saving_dispatches(self):
        rules = load_route_rules()
        root = self.data / 'strategy'
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        path = self.snapshot('--rules', str(RULES_PATH), '--label', 'baseline')
        raw = path.read_text()
        data = json.loads(raw)
        expected = {(role, task, None) for role in ROLES for task in rules.task_kinds}
        expected.update(('suborc', task, 'security') for task in rules.super_tasks)
        actual = {(row['role'], row['task_kind'], row['specialty']) for row in data['routes']}
        self.assertEqual(actual, expected)
        self.assertEqual(len(data['routes']), len(expected))
        self.assertTrue(path.name.endswith('-baseline.json'))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        self.assertIn('<claude-test>', raw)
        self.assertNotIn('Fixture Private Display', raw)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_runs').fetchone()[0], 0)

    def test_diff_reports_added_removed_and_changed_routes_and_their_evidence(self):
        old = self.snapshot('--label', 'before')
        preview = self.root / 'preview.toml'
        preview.write_text(RULES_PATH.read_text().replace('"investigation"', '"prototype"')
                           .replace('investigation = ', 'prototype = '), encoding='utf-8')
        (self.data.parent / 'config' / 'accounts.toml').write_text(
            '[[account]]\nid = "<claude-preview>"\nagent = "claude"\nplan = "pro"\n'
            'paused_until = "2099-12-31"\n', encoding='utf-8',
        )
        new = self.snapshot('--rules', str(preview), '--label', 'after')
        code, out, err = self.invoke('diff', '--json')
        self.assertEqual((code, err), (0, ''))
        diff = json.loads(out)
        self.assertEqual(diff['from'], old.name)
        self.assertEqual(diff['to'], new.name)
        self.assertEqual(diff['summary'], {
            'total': 24, 'changed_combinations': 11, 'added': 3, 'removed': 3, 'changed': 5, 'unchanged': 13,
        })
        row = next(row for row in diff['comparisons'] if (row['role'], row['task_kind']) == ('rootorc', 'design'))
        self.assertEqual(row['before']['primary']['model'], 'opus')
        self.assertIsNone(row['after']['primary'])
        self.assertEqual(len(row['before']['fallbacks']), 0)
        self.assertIn('R-rootorc-chain', {item['rule'] for item in row['primary_reasons']['removed']})
        self.assertIn('R-account-paused', {item['rule'] for item in row['exclusions']['added']})
        code, out, err = self.invoke('diff', '--from', str(old), '--to', new.name)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('opus/xhigh <claude-test> → —', out)
        self.assertIn('R-account-paused account_paused', out)
        self.assertIn('11/24 combinations changed', out)

    def test_identical_strategies_ignore_snapshot_identity(self):
        self.snapshot('--label', 'one')
        self.snapshot('--label', 'two')
        code, out, err = self.invoke('diff', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['summary']['changed_combinations'], 0)

    def test_bad_label_and_missing_snapshots_return_safe_errors(self):
        self.assertEqual(self.invoke('snapshot', '--label', '../fixture-private'), (2, '', 'strategy_label\n'))
        self.assertEqual(self.invoke('diff'), (2, '', 'strategy_snapshots_missing\n'))
