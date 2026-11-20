from dataclasses import replace
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.quota.accounts import Account
from opena2a.router import rules as routing


class RouteRulesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, name, body):
        path = self.root / name
        path.write_text(body, encoding='utf-8')
        return path

    def test_shipped_rules_keep_confirmed_role_and_pool_order(self):
        rules = routing.load_route_rules()
        self.assertEqual(rules.rootorc_agents, ('claude',))
        self.assertEqual(rules.daily_tiers, ('medium', 'high'))
        self.assertEqual([item.model for item in rules.daily_models], ['gpt-6.2-sol', 'gemini-4-neon'])
        self.assertIn(('antigravity', 'gemini-4-neon', 'high'), rules.default_combos)
        self.assertEqual(rules.super_tasks, {'research', 'frontier', '3d'})
        self.assertEqual(rules.daily_tasks, {'design', 'review', 'investigation'})
        self.assertEqual(len(rules.blocked_models), 3)
        self.assertTrue(all(item.model.startswith('gemini-pro-orchestrator') for item in rules.blocked_models))
        self.assertEqual(rules.worker_agents, ('grok', 'cursor', 'codex', 'antigravity', 'dsh'))
        self.assertEqual(rules.metadata['R-subscription-expiry'].version, rules.version)
        self.assertEqual(rules.max_open_outcome_hours, 24)

    def test_grok_expiry_is_per_account(self):
        rules = routing.load_route_rules()
        expires = date(2030, 7, 24)
        grok = Account('<grok-a>', 'grok', None, None, expires, True)
        undated = replace(grok, id='<grok-b>', expires=None)
        self.assertEqual(routing.account_rule(grok, date(2030, 6, 23), rules), (None, ()))
        self.assertEqual(routing.account_rule(grok, date(2030, 6, 24), rules),
                         (None, ('grok_expiry_review:<grok-a>',)))
        self.assertEqual(routing.account_rule(grok, expires, rules), (None, ('grok_expiry_review:<grok-a>',)))
        self.assertEqual(routing.account_rule(grok, date(2030, 7, 25), rules), ('R-subscription-expiry', ()))
        self.assertEqual(routing.account_rule(undated, date(2030, 7, 25), rules),
                         (None, ('grok_expiry_unknown:<grok-b>',)))

    def test_advice_content_is_never_returned_and_cannot_change_rules(self):
        advice = self.write('advice.toml', """
[[advice]]
id = "A-012"
text = "fixture Private suggestion from fixture@example.com"
author = "fixture@example.com"
worker_agents = ["claude"]
[[advice]]
text = "unnumbered record"
""")
        self.assertEqual(routing.load_advice_ids(advice), {'A-012'})
        self.assertEqual(routing.load_advice_ids(self.root / 'missing.toml'), set())
        contents = routing.RULES_PATH.read_text().replace(
            '[rules.R-worker-order]', '[rules.R-worker-order]\nadvice_ids = ["A-012"]',
        )
        rules_file = self.write('rules.toml', contents)
        with patch.object(routing, 'config_dir', return_value=self.root):
            rules = routing.load_route_rules(rules_file)
            self.assertEqual(rules.metadata['R-worker-order'].advice_ids, ('A-012',))
            self.assertEqual(rules.worker_agents[0], 'grok')
            self.assertNotIn('fixture@example.com', repr(rules))
            advice.unlink()
            with self.assertRaises(routing.RouteRulesError) as caught:
                routing.load_route_rules(rules_file)
            self.assertEqual(caught.exception.code, 'advice_reference')

    def test_invalid_rules_return_safe_code(self):
        contents = routing.RULES_PATH.read_text()
        changes = (
            ('version = 4', 'version = "fixture@example.com"', 'field'),
            ('codex/gpt-6.2-sol', 'codex/fixture@example.com', 'combination'),
            ('antigravity/gemini-4-neon/high', 'antigravity/gemini-4-neon/fixture', 'combination'),
            ('[rules.R-subscription-expiry]', '[rules.R-fixture]', 'rule_reference'),
            ('max_open_outcome_hours = 24', 'max_open_outcome_hours = 0', 'field'),
        )
        for before, after, code in changes:
            with self.subTest(code=code, after=after):
                path = self.write('fixture-private-path.toml', contents.replace(before, after, 1))
                with self.assertRaises(routing.RouteRulesError) as caught:
                    routing.load_route_rules(path)
                self.assertEqual(str(caught.exception), code)
