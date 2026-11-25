import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.router.rules import RouteRulesError
from opena2a.strategy_config import load_settings
from opena2a import strategy_review_diff as review


def snapshot(routes=(), **extra):
    return {'version': 2, 'rules_version': 7, 'routes': list(routes), **extra}


def route(task, account='<fixture-first>', **extra):
    return {
        'role': 'rootorc', 'task_kind': task, 'specialty': None,
        'primary': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'account': account},
        'fallbacks': [], 'rules': ['R-rootorc-chain'], **extra,
    }


class DiffTests(unittest.TestCase):
    def setUp(self):
        self.config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'OPENA2A_CONFIG_DIR': str(self.config)}))

    def test_v1_settings_and_strict_optional_table(self):
        path = self.config / 'rsi.toml'
        path.write_text('version = 1\n', encoding='utf-8')
        path.chmod(0o600)
        settings = load_settings().llm_review
        self.assertEqual((settings.enabled, settings.provider, settings.model), (False, 'dsh', 'deepseek-flash'))
        self.assertEqual((settings.max_daily_calls, settings.max_input_chars, settings.timeout_seconds,
                          settings.cooldown_minutes, settings.notify_on), (3, 6000, 45, 30, ('suspect_regression',)))
        for field in ('extra = true', 'enabled = 1', 'provider = "jev"', 'model = "unknown"',
                      'max_daily_calls = true', 'max_daily_calls = 21', 'max_input_chars = 999',
                      'timeout_seconds = 121', 'cooldown_minutes = -1',
                      'notify_on = ["ok"]', 'notify_on = ["needs_human"]',
                      'notify_on = ["needs_human", "suspect_regression"]',
                      'notify_on = ["suspect_regression", "suspect_regression"]'):
            with self.subTest(field=field), self.assertRaisesRegex(RouteRulesError, 'strategy_rsi_invalid'):
                path.write_text('version = 1\n[llm_review]\n' + field, encoding='utf-8')
                load_settings()
        path.write_text('version = 1\nllm_review = false\n', encoding='utf-8')
        with self.assertRaisesRegex(RouteRulesError, 'strategy_rsi_invalid'):
            load_settings()
        path.write_text('version = 1\n[llm_review]\nenabled = true\nnotify_on = []\n', encoding='utf-8')
        self.assertTrue(load_settings().llm_review.enabled)
        self.assertEqual(load_settings().llm_review.notify_on, ())
        if os.name == 'posix':
            path.chmod(0o644)
            with self.assertRaisesRegex(RouteRulesError, 'strategy_config_permissions'):
                load_settings()

    def test_comment_only_and_first_snapshot(self):
        original = snapshot([route('design')], rules_digest='old')
        updated = {**original, 'rules_digest': 'new'}
        self.assertFalse(review.build_diff(original, updated, 'confirmed').has_substantive_changes)
        self.assertFalse(review.build_diff(None, updated, 'previous').has_substantive_changes)
        updated['expectations'] = {'configured': True, 'violations': 1, 'results': [
            {'id': 'fixture-rule', 'origin': 'Human 2030-01-01', 'status': 'fail', 'routes': [],
             'summary': 'Private fixture summary'},
        ]}
        diff = review.build_diff(None, updated, 'previous')
        self.assertTrue(diff.has_substantive_changes)
        self.assertEqual(diff.payload['expectations']['newly_failed'], ['fixture-rule'])
        self.assertNotIn('Private fixture summary', diff.text)

    def test_groups_aliases_and_semantic_digest(self):
        tasks = ['3d', 'design', 'frontier', 'investigation', 'research', 'review']
        excluded = [{'rule': 'R-account-paused', 'fact': 'account_paused', 'agent': 'codex',
                     'account': '<fixture-first>', 'paused_until': '2030-02-03'}]
        before = snapshot([route(task) for task in tasks])
        after = snapshot([route(task, '<fixture-second>', excluded=excluded) for task in reversed(tasks)])
        diff = review.build_diff(before, after, 'confirmed')
        group, = diff.payload['changes']
        self.assertEqual(group['tasks'], tasks)
        self.assertEqual(group['before'], ['codex/gpt-6.2-sol/high@a1'])
        self.assertEqual(group['after'], ['codex/gpt-6.2-sol/high@a2'])
        self.assertEqual(group['exclusions']['added'], ['R-account-paused:account_paused:codex@a1'])
        self.assertNotIn('<fixture-', diff.text)
        self.assertNotIn('2030-02-03', diff.text)
        renamed = review.build_diff({**before, 'captured_at': 'old', 'filename': 'old.json'},
                                    {**after, 'captured_at': 'new', 'filename': 'new.json'}, 'confirmed')
        settings = load_settings().llm_review
        self.assertEqual(renamed.payload_digest, diff.payload_digest)
        self.assertEqual(renamed.cache_key(settings), diff.cache_key(settings))

    def test_coverage_change_and_removed_protection_are_substantive(self):
        slot = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'available': True, 'backup_configured': False}
        old = snapshot(backup_coverage=[slot], rule_metadata={'R-fixture': {'confirm_with_human': True}})
        new = snapshot(backup_coverage=[{**slot, 'backup_configured': True}])
        diff = review.build_diff(old, new, 'confirmed')
        self.assertTrue(diff.has_substantive_changes)
        self.assertEqual(diff.payload['protected_rules']['protection_removed'], ['R-fixture'])
        self.assertEqual(len(diff.payload['backup_coverage_delta']), 1)
        self.assertNotEqual(diff.payload['backup_coverage_delta'][0]['before'],
                            diff.payload['backup_coverage_delta'][0]['after'])

    def test_truncates_by_risk_with_exact_group_and_detail_counts(self):
        old_routes = [route(f'fixture-{i:02d}') for i in range(9)]
        new_routes = copy.deepcopy(old_routes)
        for index, row in enumerate(new_routes):
            row['primary_reasons'] = [{'rule': 'R-fixture', 'fact': f'fixture_{index}_{fact}'} for fact in range(7)]
        new_routes[-1]['primary']['account'] = '<fixture-second>'
        before = snapshot(old_routes)
        after = snapshot(new_routes, rule_metadata={'R-rootorc-chain': {'confirm_with_human': True}})
        diff = review.build_diff(before, after, 'confirmed', max_input_chars=1000)
        payload = json.loads(diff.text)
        self.assertLessEqual(len(diff.text.encode()), 1000)
        self.assertEqual(payload['changes'][0]['tasks'], ['fixture-08'])
        kept = len(payload['changes'])
        self.assertLess(kept, 9)
        self.assertEqual(payload['truncated'], {'omitted_groups': 9 - kept, 'omitted_items': 63 - 6 * kept})

    def test_privacy_guard_rejects_markers_and_sensitive_patterns(self):
        (self.config / 'private-markers.txt').write_text('# fixture\nprivate-marker-fixture\n', encoding='utf-8')
        for value in ('fixture' + '@example.com', 'sk-' + 'z' * 24, 'aa_' + 'z' * 32,
                      'ghp_' + 'z' * 36, '/' + 'home/fixture', '/' + 'Users/fixture',
                      'C:' + chr(92) + 'fixture', 'PRIVATE-MARKER-FIXTURE', '<fixture-account>'):
            with self.subTest(value=value), self.assertRaisesRegex(RouteRulesError, 'review_payload_rejected'):
                review.guard_private_text(value)
        row = route('design')
        row['primary']['model'] = 'private-marker-fixture'
        with self.assertRaisesRegex(RouteRulesError, 'review_payload_rejected'):
            review.build_diff(snapshot(), snapshot([row]), 'confirmed')

    def test_key_prefixes_inside_route_identifiers_are_allowed(self):
        tasks = ['task-rootorc-chain', 'risk-plan-exclusion']
        diff = review.build_diff(snapshot(), snapshot(route(task) for task in tasks), 'confirmed')
        self.assertEqual(diff.payload['changes'][0]['tasks'], sorted(tasks))

    def test_invalid_rule_case_and_nonfinite_snapshot_values_are_rejected(self):
        for reason in ({'rule': 'R-fixtureMixed', 'fact': 'fixture_reason'},
                       *({'rule': 'R-fixture', 'fact': 'fixture_reason', 'advice_ids': [value]}
                         for value in (float('nan'), float('inf')))):
            with self.subTest(reason=reason), self.assertRaisesRegex(RouteRulesError, 'review_payload_rejected'):
                review.build_diff(snapshot(), snapshot([route('design', primary_reasons=[reason])]), 'confirmed')
