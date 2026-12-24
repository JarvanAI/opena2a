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
            ('fable', '5-2', 'high', 62), ('opus', '5-6', 'xhigh', 60), ('sonnet', '5-6', 'high', 55),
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

    def assert_check_passes(self):
        code, out, err = self.invoke('check', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['violations'], 0)

    def expectation(self, model='claude/fable', *, path=None):
        path = path or self.data.parent / 'config' / 'strategy-expectations.toml'
        path.write_text(f"""version = 1
[[expectation]]
id = "fixture-pro-model"
kind = "exclude"
role = "rootorc"
task = "design"
model = "{model}"
plan = "pro"
origin = "Human 2030-01-01"
summary = "Fixture private rule summary"
""", encoding='utf-8')
        path.chmod(0o600)
        return path

    def test_check_is_read_only_and_snapshot_records_failed_expectations(self):
        self.expectation()
        self.assert_check_passes()
        self.assertFalse((self.data / 'strategy').exists())
        proposal = self.expectation('claude/opus/high', path=self.root / 'proposal.toml')
        code, out, err = self.invoke('check', '--expectations', str(proposal))
        self.assertEqual((code, err), (1, ''))
        self.assertIn('fixture-pro-model', out)
        self.assertNotIn('Fixture private rule summary', out)
        snap = self.snapshot('--expectations', str(proposal))
        report = json.loads(snap.read_text(encoding='utf-8'))['expectations']
        self.assertEqual(report, {'configured': True, 'violations': 1, 'results': [{
            'id': 'fixture-pro-model', 'origin': 'Human 2030-01-01', 'status': 'fail',
            'routes': [{'role': 'rootorc', 'task_kind': 'design', 'specialty': None}],
        }]})
        self.assertNotIn('Fixture private rule summary', snap.read_text(encoding='utf-8'))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_runs').fetchone()[0], 0)

    def test_worker_expectation_detects_a_changed_default_without_full_inventory(self):
        path = self.expectation()
        example = RULES_PATH.parents[1] / 'strategy-expectations.example.toml'
        path.write_bytes(example.read_bytes())
        self.assert_check_passes()
        proposed = self.root / 'old-default.toml'
        proposed.write_text(RULES_PATH.read_text(encoding='utf-8').replace('codex/gpt-6.2-sol/high', 'codex/gpt-6.2-sol/medium'),
                            encoding='utf-8')
        code, out, err = self.invoke('check', '--rules', str(proposed), '--json')
        self.assertEqual((code, err), (1, ''))
        report = json.loads(out)
        failure, = (row for row in report['results'] if row['status'] == 'fail')
        self.assertEqual(failure['id'], 'worker-sol-high')
        self.assertIn({'role': 'worker', 'task_kind': 'implement', 'specialty': None}, failure['routes'])

    def test_expectation_file_validation_rejects_unknown_fields_and_invalid_selectors(self):
        path = self.expectation('claude/fixture-invalid')
        self.assertEqual(self.invoke('check'), (2, '', 'strategy_expectation_selector\n'))
        self.expectation()
        path.write_text(path.read_text(encoding='utf-8') + 'unknown = true\n', encoding='utf-8')
        self.assertEqual(self.invoke('check'), (2, '', 'strategy_expectations_invalid\n'))
        if os.name == 'posix':
            self.expectation()
            path.chmod(0o644)
            self.assertEqual(self.invoke('check'), (2, '', 'strategy_config_permissions\n'))

    def test_chain_expectation_checks_ultra_plan_and_astra_high_without_full_inventory(self):
        path = self.expectation()
        example = RULES_PATH.parents[1] / 'strategy-expectations.example.toml'
        path.write_bytes(example.read_bytes())
        self.assert_check_passes()
        variants = (
            ('model = "antigravity/claude-opus-5-5", pool = "claude-gpt", plan = "ultra"',
             'model = "antigravity/claude-opus-5-5", pool = "claude-gpt", plan = "pro"'),
            ('model = "codex/gpt-6.3-astra/high", pool', 'model = "codex/gpt-6.3-astra/xhigh", pool'),
        )
        proposed = self.root / 'proposed-rules.toml'
        for before, after in variants:
            with self.subTest(after=after):
                proposed.write_text(RULES_PATH.read_text(encoding='utf-8').replace(before, after), encoding='utf-8')
                code, out, err = self.invoke('check', '--rules', str(proposed))
                self.assertEqual((code, err), (1, ''))
                self.assertIn('rootorc-chain-order', out)

    def test_guarded_change_uses_confirmed_baseline_and_retains_old_protection(self):
        self.expectation()
        baseline = self.snapshot('--label', 'approved')
        code, out, err = self.invoke('confirm', '--snapshot', baseline.name)
        self.assertEqual((code, err), (0, ''))
        self.assertIn(baseline.name, out)
        self.snapshot('--label', 'same')
        preview = self.root / 'proposal.toml'
        preview.write_text(RULES_PATH.read_text(encoding='utf-8').replace('confirm_with_human = true', 'confirm_with_human = false'),
                           encoding='utf-8')
        config = self.data.parent / 'config' / 'accounts.toml'
        config.write_text(config.read_text(encoding='utf-8') + 'paused_until = "2099-12-31"\n', encoding='utf-8')
        proposed = self.snapshot('--rules', str(preview), '--label', 'after')
        code, out, err = self.invoke('diff', '--json')
        self.assertEqual((code, err), (0, ''))
        delta = json.loads(out)
        self.assertEqual((delta['from'], delta['to'], delta['baseline']), (baseline.name, proposed.name, 'confirmed'))
        self.assertEqual(delta['human_review_count'], 8)
        self.assertTrue(all('R-rootorc-chain' in row['confirm_rules'] for row in delta['comparisons']
                            if row['role'] == 'rootorc'))
        self.assertEqual(self.invoke('confirm', '--snapshot', proposed.name),
                         (2, '', 'strategy_snapshot_outdated\n'))

        effective = self.snapshot('--label', 'new-approved')
        self.assertEqual(self.invoke('confirm', '--snapshot', effective.name)[0], 0)
        code, out, err = self.invoke('diff', '--json')
        self.assertEqual((code, err), (0, ''))
        delta = json.loads(out)
        self.assertEqual((delta['from'], delta['human_review_count']), (effective.name, 0))
        receipt = self.data / 'strategy' / 'confirmed.json'
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o600)

    def test_confirm_rejects_unchecked_failed_and_external_snapshots(self):
        unchecked = self.snapshot()
        self.assertEqual(self.invoke('confirm', '--snapshot', unchecked.name),
                         (2, '', 'strategy_expectations_unchecked\n'))
        self.expectation('claude/opus/high')
        failed = self.snapshot()
        self.assertEqual(self.invoke('confirm', '--snapshot', failed.name),
                         (2, '', 'strategy_expectations_failed\n'))
        self.assertEqual(self.invoke('confirm', '--snapshot', str(failed)), (2, '', 'strategy_snapshot_id\n'))
        self.assertFalse((self.data / 'strategy' / 'confirmed.json').exists())

    def test_confirm_allows_advisory_dispatch_recorded_warn(self):
        from opena2a.router.dispatch_audit import save_audit

        self.expectation()
        now = '2030-01-01T12:00:00Z'
        save_audit(self.conn, {
            'run': None, 'since': now, 'complete': True,
            'counts': {'primary': 2, 'fallback': 0, 'deviation': 0, 'unrecorded': 3},
            'details': [{'dispatch_id': 'ctx_u1', 'category': 'unrecorded'}],
        }, now)
        code, out, err = self.invoke('check', '--json')
        self.assertEqual((code, err), (0, ''))
        report = json.loads(out)
        self.assertEqual(report['violations'], 0)
        dispatch_row = next(row for row in report['results'] if row.get('kind') == 'dispatch_recorded')
        self.assertEqual(dispatch_row['status'], 'warn')
        self.assertTrue(dispatch_row['advisory'])
        self.assertEqual(dispatch_row['unrecorded'], 3)
        snap = self.snapshot('--label', 'advisory-ok')
        code, out, err = self.invoke('confirm', '--snapshot', snap.name)
        self.assertEqual((code, err), (0, ''))
        self.assertTrue((self.data / 'strategy' / 'confirmed.json').exists())

    def test_plan_exclusion_change_requires_review_even_when_choices_are_identical(self):
        before = self.snapshot()
        preview = self.root / 'proposal.toml'
        preview.write_text(RULES_PATH.read_text(encoding='utf-8').replace('exclude_models = ["claude/fable"]', 'exclude_models = []'),
                           encoding='utf-8')
        after = self.snapshot('--rules', str(preview))
        code, out, err = self.invoke('diff', '--from', before.name, '--to', after.name, '--json')
        self.assertEqual((code, err), (0, ''))
        data = json.loads(out)
        self.assertEqual(data['human_review_count'], 8)
        for row in data['comparisons']:
            self.assertEqual(row['before'], row['after'])
            expected = ['R-plan-exclusions'] if row['role'] in ('rootorc', 'suborc') else []
            self.assertEqual(row['confirm_rules'], expected)

    def test_snapshot_evaluates_entire_matrix_from_cache_without_saving_dispatches(self):
        root = self.data / 'strategy'
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        path = self.snapshot('--rules', str(RULES_PATH), '--label', 'baseline')
        raw = path.read_text(encoding='utf-8')
        data = json.loads(raw)
        expected = {
            ('rootorc', 'design', 'standard', None),
            ('worker', 'implement', 'standard', None),
            ('suborc', 'investigation', 'standard', None),
            ('suborc', 'design', 'standard', None),
            ('suborc', 'review', 'standard', None),
            ('suborc', 'design', 'hard', None),
            ('suborc', 'review', 'hard', None),
            ('suborc', 'design', 'hard', 'security'),
            ('suborc', 'design', 'hard', '3d'),
        }
        actual = {(row['role'], row['task_kind'], row['difficulty'], row['domain']) for row in data['routes']}
        self.assertEqual(actual, expected)
        self.assertEqual(len(data['routes']), 9)
        self.assertTrue(path.name.endswith('-baseline.json'))
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        self.assertIn('<claude-test>', raw)
        self.assertNotIn('Fixture Private Display', raw)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM quota_runs').fetchone()[0], 0)

    def test_diff_reports_added_removed_and_changed_routes_and_their_evidence(self):
        old = self.snapshot('--label', 'before')
        preview = self.root / 'preview.toml'
        preview.write_text(RULES_PATH.read_text(encoding='utf-8').replace('"investigation"', '"prototype"')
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
            'total': 11, 'changed_combinations': 10, 'added': 2, 'removed': 1, 'changed': 7, 'unchanged': 1,
        })
        row = next(row for row in diff['comparisons'] if (row['role'], row['task_kind']) == ('rootorc', 'design'))
        self.assertEqual(row['before']['primary']['model'], 'opus')
        self.assertIsNone(row['after']['primary'])
        self.assertEqual(len(row['before']['fallbacks']), 0)
        self.assertIn('R-rootorc-chain', {item['rule'] for item in row['primary_reasons']['removed']})
        self.assertIn('R-account-paused', {item['rule'] for item in row['exclusions']['added']})
        code, out, err = self.invoke('diff', '--from', str(old), '--to', new.name)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('opus/high <claude-test> → —', out)
        self.assertIn('R-account-paused account_paused', out)
        self.assertIn('10/11 combinations changed', out)

    def test_identical_strategies_ignore_snapshot_identity(self):
        self.snapshot('--label', 'one')
        self.snapshot('--label', 'two')
        code, out, err = self.invoke('diff', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['summary']['changed_combinations'], 0)

    def test_bad_label_and_missing_snapshots_return_safe_errors(self):
        self.assertEqual(self.invoke('snapshot', '--label', '../fixture-private'), (2, '', 'strategy_label\n'))
        self.assertEqual(self.invoke('diff'), (2, '', 'strategy_snapshots_missing\n'))

    def test_review_dry_run_cache_and_refresh_use_existing_snapshots(self):
        from test_strategy_review import GOOD

        before = self.snapshot('--label', 'before')
        accounts = self.data.parent / 'config' / 'accounts.toml'
        accounts.write_text(accounts.read_text(encoding='utf-8').replace('<claude-test>', '<claude-next>'), encoding='utf-8')
        after = self.snapshot('--label', 'after')
        args = ('--from', before.name, '--to', after.name)
        with patch('opena2a.strategy_review.DshStrategyReviewer') as provider:
            code, out, err = self.invoke('review', *args, '--dry-run', '--json')
            self.assertEqual((code, err), (0, ''))
            result = json.loads(out)
            self.assertTrue(result['has_substantive_changes'])
            self.assertFalse(result['cache_hit'])
            self.assertGreater(result['estimated_input_tokens'], 0)
            self.assertNotIn('<claude-', out)
            self.assertEqual(self.invoke('review', *args, '--cached'), (1, '', 'review_not_found\n'))
            provider.assert_not_called()
            provider.return_value.review.return_value = {**GOOD, 'verdict': 'needs_human'}
            code, out, err = self.invoke('review', *args, '--json')
            self.assertEqual((code, err), (1, ''))
            self.assertEqual(json.loads(out)['result']['verdict'], 'needs_human')
            code, out, err = self.invoke('review', *args, '--cached', '--json')
            self.assertEqual((code, err), (1, ''))
            self.assertEqual(json.loads(out)['status'], 'cached')
            provider.return_value.review.assert_called_once()
            provider.return_value.review.return_value = GOOD
            self.assertEqual(self.invoke('review', *args, '--refresh', '--json')[0], 0)
            self.assertEqual(provider.return_value.review.call_count, 2)

    def test_review_probe_failure_and_argument_errors_have_safe_exit_codes(self):
        from opena2a.strategy_review import ReviewError
        from opena2a.runner import CommandError

        with patch('opena2a.strategy_review.DshStrategyReviewer') as provider:
            provider.return_value.probe.return_value = 'strategy_review_harness_verified'
            self.assertEqual(self.invoke('review', '--probe'), (0, 'strategy_review_harness_verified\n', ''))
            provider.return_value.probe.side_effect = ReviewError('review_provider_unavailable')
            self.assertEqual(self.invoke('review', '--probe'), (2, '', 'review_provider_unavailable\n'))
            self.assertEqual(self.invoke('review', '--cached', '--refresh'), (2, '', 'invalid_arguments\n'))
            self.assertEqual(self.invoke('review'), (2, '', 'strategy_snapshots_missing\n'))
        with patch('opena2a.router.dispatch_audit.audit_run', side_effect=CommandError('timeout')):
            self.assertEqual(self.invoke('check', '--run', 'fixture-run'), (2, '', 'timeout\n'))

    def test_review_empty_or_confirmed_self_comparison_uses_no_provider_call(self):
        self.expectation('claude/opus/high')
        after = self.snapshot()
        with patch('opena2a.strategy_review.DshStrategyReviewer') as provider:
            code, out, err = self.invoke('review', '--from', after.name, '--to', after.name, '--json')
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(json.loads(out)['error_code'], 'review_no_changes')
            provider.return_value.review.assert_not_called()

    def test_mark_reviewed_requires_two_local_snapshots_and_does_not_confirm(self):
        from opena2a.strategy import manually_reviewed

        before = self.snapshot('--label', 'before')
        after = self.snapshot('--label', 'after')
        external = self.root / after.name
        external.write_bytes(after.read_bytes())
        with patch('opena2a.strategy_review.DshStrategyReviewer') as provider:
            self.assertEqual(self.invoke('review', '--mark-reviewed', '--to', after.name),
                             (2, '', 'invalid_arguments\n'))
            self.assertEqual(self.invoke('review', '--mark-reviewed', '--from', before.name, '--to', str(external)),
                             (2, '', 'strategy_snapshot_id\n'))
            code, out, err = self.invoke('review', '--mark-reviewed', '--from', before.name, '--to', after.name,
                                         '--json')
            self.assertEqual((code, err), (0, ''))
            receipt = json.loads(out)
            self.assertEqual((receipt['status'], receipt['from_snapshot'], receipt['to_snapshot']),
                             ('marked_reviewed', before.name, after.name))
            self.assertFalse((after.parent / 'confirmed.json').exists())
            self.assertFalse((after.parent / 'review-index.json').exists())
            provider.assert_not_called()
        self.assertTrue(manually_reviewed(after.parent, before, after))
        original = before.read_bytes()
        before.write_bytes(original + b'\n')
        self.assertFalse(manually_reviewed(after.parent, before, after))
        before.write_bytes(original)
        after.write_bytes(after.read_bytes() + b'\n')
        self.assertFalse(manually_reviewed(after.parent, before, after))

    def test_invalid_manual_review_receipts_are_ignored(self):
        from opena2a.strategy import manually_reviewed

        before = self.snapshot('--label', 'before')
        after = self.snapshot('--label', 'after')
        self.assertEqual(self.invoke('review', '--mark-reviewed', '--from', before.name, '--to', after.name)[0], 0)
        path, = after.parent.glob('reviewed-*.json')
        receipt = path.read_bytes()
        for malformed in (b'{', b'[]', b'{}'):
            with self.subTest(malformed=malformed):
                path.write_bytes(malformed)
                self.assertFalse(manually_reviewed(after.parent, before, after))
        target = after.parent / 'receipt.json'
        path.write_bytes(receipt)
        path.rename(target)
        path.symlink_to(target)
        self.assertFalse(manually_reviewed(after.parent, before, after))

    def test_review_json_includes_failure_record_and_refresh_obeys_limit(self):
        from opena2a.strategy_review import ReviewError
        from test_strategy_review import GOOD

        before = self.snapshot()
        accounts = self.data.parent / 'config' / 'accounts.toml'
        accounts.write_text(accounts.read_text(encoding='utf-8').replace('<claude-test>', '<claude-next>'), encoding='utf-8')
        after = self.snapshot()
        settings = self.data.parent / 'config' / 'rsi.toml'
        settings.write_text('version = 1\n[llm_review]\nmax_daily_calls = 1\n', encoding='utf-8')
        settings.chmod(0o600)
        args = ('--from', before.name, '--to', after.name, '--json')
        with patch('opena2a.strategy_review.DshStrategyReviewer') as provider:
            provider.return_value.review.side_effect = ReviewError('review_timeout')
            code, out, err = self.invoke('review', *args)
            self.assertEqual((code, err), (2, 'review_timeout\n'))
            self.assertEqual(json.loads(out)['status'], 'failed')
            self.assertEqual(self.invoke('review', *args, '--refresh')[2], 'review_daily_limit\n')
            provider.return_value.review.assert_called_once()
            provider.return_value.review.side_effect = None
            provider.return_value.review.return_value = GOOD
            self.assertEqual(self.invoke('review', *args, '--refresh', '--ignore-limit')[0], 0)
            self.assertEqual(provider.return_value.review.call_count, 2)

    def test_review_dry_run_uses_non_ascii_token_rate(self):
        from math import ceil

        from opena2a.strategy_review_diff import ReviewDiff, compact_json

        self.snapshot()
        payload = {'fixture': '策略核对测试数据'}
        text = compact_json(payload)
        with patch('opena2a.strategy_review_diff.build_diff', return_value=ReviewDiff(payload, text, False)):
            code, out, err = self.invoke('review', '--dry-run', '--json')
        self.assertEqual((code, err), (0, ''))
        non_ascii = len(payload['fixture'])
        self.assertEqual(json.loads(out)['estimated_input_tokens'], ceil((len(text) - non_ascii) / 3.75 + 6))

    def test_local_config_recommend_toml_overrides_packaged_default(self):
        from opena2a.daemon.strategy import _fingerprint
        from opena2a.router.rules import effective_rules_path

        local = self.data.parent / 'config' / 'recommend.toml'
        local.write_text(
            RULES_PATH.read_text(encoding='utf-8').replace('basis = "Reference policy"', 'basis = "Human 2030-02-02"', 1),
            encoding='utf-8',
        )
        local.chmod(0o600)
        self.assertEqual(effective_rules_path(), local)
        rules = load_route_rules()
        self.assertEqual(rules.metadata['R-rootorc-chain'].basis, 'Human 2030-02-02')
        self.expectation()
        snap = self.snapshot('--label', 'local-override')
        data = json.loads(snap.read_text(encoding='utf-8'))
        self.assertFalse(data['preview'])
        self.assertEqual(data['rule_metadata']['R-rootorc-chain']['basis'], 'Human 2030-02-02')
        code, _, err = self.invoke('confirm', '--snapshot', snap.name)
        self.assertEqual((code, err), (0, ''))
        # Routing fingerprint must still hash packaged tiers/quota cleanly when recommend.toml lives in config_dir.
        fp1 = _fingerprint(self.conn, local, ('aa', 'inventory', 'accounts', 'rules'), routing=True)
        fp2 = _fingerprint(self.conn, local, ('aa', 'inventory', 'accounts', 'rules'), routing=True)
        self.assertEqual(fp1, fp2)

    def test_strategy_profiles_list_use_and_preview_flag(self):
        from opena2a.strategy_view import strategy_view

        strategies = self.data.parent / 'config' / 'strategies'
        strategies.mkdir(mode=0o700)
        base = RULES_PATH.read_text(encoding='utf-8')
        (strategies / 'alpha.toml').write_text(
            base.replace('basis = "Reference policy"', 'basis = "Human 2030-03-03"', 1),
            encoding='utf-8',
        )
        (strategies / 'beta.toml').write_text(
            base.replace('basis = "Reference policy"', 'basis = "Human 2030-04-04"', 1),
            encoding='utf-8',
        )
        code, out, err = self.invoke('profiles', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out), {'active': None, 'profiles': ['alpha', 'beta'], 'effective_file': 'recommend.toml'})

        code, out, err = self.invoke('use', 'alpha', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out), {'active': 'alpha', 'effective_file': 'alpha.toml'})
        self.assertEqual(load_route_rules().metadata['R-rootorc-chain'].basis, 'Human 2030-03-03')

        # Preview --strategy beta without switching active profile.
        preview = self.snapshot('--strategy', 'beta', '--label', 'beta-preview')
        preview_data = json.loads(preview.read_text(encoding='utf-8'))
        self.assertTrue(preview_data['preview'])
        self.assertEqual(preview_data['rule_metadata']['R-rootorc-chain']['basis'], 'Human 2030-04-04')

        # Active snapshot reflects alpha and surfaces active_strategy in strategy_view.
        self.snapshot('--label', 'alpha-live')
        view = strategy_view(self.data / 'strategy')
        self.assertEqual(view['active_strategy'], 'alpha')
        self.assertEqual(view['available_strategies'], ['alpha', 'beta'])

        # Missing or invalid profile fails cleanly without changing active.
        self.assertEqual(self.invoke('use', 'missing')[0], 2)
        self.assertEqual(self.invoke('use', '../evil')[0], 2)

        # --default clears active pointer.
        code, out, err = self.invoke('use', '--default', '--json')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['active'], None)

    def test_domain_exclude_vendors_expectation_checks_rootorc_and_suborc(self):
        rules_path = self.data.parent / 'config' / 'recommend.toml'
        rules_path.write_text(
            RULES_PATH.read_text(encoding='utf-8')
            + '\n[domains.biomed]\ndifficulties = ["standard", "hard"]\nexclude_vendors = ["anthropic"]\n',
            encoding='utf-8',
        )
        exp_path = self.data.parent / 'config' / 'strategy-expectations.toml'
        exp_path.write_text("""version = 1
[[expectation]]
id = "rootorc-biomed-no-claude"
kind = "exclude"
role = "rootorc"
domain = "biomed"
model = "claude/opus"
origin = "Human 2030-01-01"
summary = "Biomed excludes Claude on rootorc"

[[expectation]]
id = "suborc-biomed-no-claude"
kind = "exclude"
role = "suborc"
domain = "biomed"
model = "claude/opus"
origin = "Human 2030-01-01"
summary = "Biomed excludes Claude on suborc"
""", encoding='utf-8')
        exp_path.chmod(0o600)
        code, out, err = self.invoke('check', '--json')
        self.assertEqual((code, err), (0, ''))
        report = json.loads(out)
        self.assertEqual(report['violations'], 0)
        statuses = {row['id']: row['status'] for row in report['results']}
        self.assertEqual(statuses['rootorc-biomed-no-claude'], 'pass')
        self.assertEqual(statuses['suborc-biomed-no-claude'], 'pass')
