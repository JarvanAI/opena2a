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

    def rules_without_task_models_or_defaults(self):
        return ''.join(line for line in routing.RULES_PATH.read_text(encoding='utf-8').splitlines(keepends=True)
                       if not line.startswith(('task_models = ', 'task_defaults = ')))

    def test_shipped_rules_keep_confirmed_role_and_pool_order(self):
        rules = routing.load_route_rules(routing.RULES_PATH)
        self.assertEqual(rules.version, 17)
        self.assertTrue(rules.orthogonal_routing)
        self.assertEqual(rules.rootorc_agents, ('antigravity', 'claude', 'codex'))
        self.assertNotIn('R-rootorc-claude', rules.metadata)
        self.assertEqual({key for key, meta in rules.metadata.items() if meta.confirm_with_human}, {
            'R-rootorc-chain', 'R-worker-order', 'R-daily-medium', 'R-super-pool', 'R-plan-exclusions',
        })
        self.assertEqual(rules.daily_tiers, ('medium', 'high'))
        self.assertEqual([item.model for item in rules.daily_models],
                         ['gpt-6.2-sol', 'gpt-6.3-astra', 'gemini-4-neon', 'claude-opus-5-5', 'opus'])
        self.assertIn(('antigravity', 'gemini-4-neon', 'high'), rules.default_combos)
        self.assertEqual(rules.super_tasks, {'design', 'review', 'investigation'})
        self.assertEqual(rules.daily_tasks, {'design', 'review', 'investigation'})
        self.assertEqual(rules.worker_tasks, {'implement'})
        self.assertEqual(set(rules.domains), {'security', '3d'})
        self.assertEqual(rules.domains['3d'].difficulties, ('hard',))
        self.assertEqual(rules.domains['security'].difficulties, ('hard',))
        self.assertEqual(len(rules.blocked_models), 3)
        self.assertTrue(all(item.model.startswith('gemini-pro-orchestrator') for item in rules.blocked_models))
        self.assertEqual(rules.worker_agents, ('grok', 'cursor', 'dsh', 'codex'))
        self.assertEqual(rules.metadata['R-rootorc-chain'].basis, 'Reference policy')
        self.assertEqual(rules.metadata['R-worker-order'].basis, 'Reference policy')
        self.assertEqual(
            rules.resolve_cli_model_id('cursor', 'grok-4.7-high', None, 'grok-4.7-high'),
            'grok-4.7[context=500k,reasoning_effort=high,fast=false]',
        )
        self.assertEqual(rules.metadata['R-plan-exclusions'].basis, 'Reference policy')
        self.assertEqual(rules.metadata['R-daily-medium'].basis, 'Reference policy')
        self.assertEqual(rules.metadata['R-super-pool'].basis, 'Reference policy')
        self.assertEqual(rules.metadata['R-specialty'].basis, 'Reference policy')
        self.assertEqual(rules.metadata['R-a2aops-route'].basis, 'Reference policy')
        self.assertEqual(rules.a2aops_model, ('dsh', 'deepseek-flash', None))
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
        contents = routing.RULES_PATH.read_text(encoding='utf-8').replace(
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
        contents = routing.RULES_PATH.read_text(encoding='utf-8')
        changes = (
            ('version = 17', 'version = "fixture@example.com"', 'field'),
            ('grok-4.7[context=500k,reasoning_effort=high,fast=false]', 'grok-4.7[context=500k;rm -rf /]', 'field'),
            ('codex/gpt-6.2-sol', 'codex/fixture@example.com', 'combination'),
            ('antigravity/gemini-4-neon/high', 'antigravity/gemini-4-neon/fixture', 'combination'),
            ('[rules.R-subscription-expiry]', '[rules.R-fixture]', 'rule_reference'),
            ('[rules.R-a2aops-route]', '[rules.R-fixture]', 'rule_reference'),
            ('[a2aops]', '[a2aops]\nunknown = true', 'field'),
            ('model = "dsh/deepseek-flash"', 'model = "dsh/unknown"', 'combination'),
            ('model = "dsh/deepseek-flash"', 'model = "codex/gpt-6.2-sol/high"', 'combination'),
            ('max_open_outcome_hours = 24', 'max_open_outcome_hours = 0', 'field'),
        )
        for before, after, code in changes:
            with self.subTest(code=code, after=after):
                path = self.write('fixture-private-path.toml', contents.replace(before, after, 1))
                with self.assertRaises(routing.RouteRulesError) as caught:
                    routing.load_route_rules(path)
                self.assertEqual(str(caught.exception), code)

    def test_validates_new_rule_fields_selectors_and_conflicts(self):
        contents = self.rules_without_task_models_or_defaults().replace(
            '[daily]', '[daily]\ntask_efforts = { design = "xhigh" }',
        ).replace('[super]', '[super]\ntask_defaults = { design = ["antigravity/gemini-4-neon/xhigh"] }')
        changes = (
            ('[rootorc]', '[rootorc]\nunknown = true', 'field'),
            ('[worker]', '[worker]\nunknown = true', 'field'),
            ('[daily]', '[daily]\nunknown = true', 'field'),
            ('[super]', '[super]\nunknown = true', 'field'),
            ('[tasks]', '[tasks]\nunknown = "额外任务"', 'field'),
            ('[plans.claude.pro]', '[plans.claude.pro]\nunknown = true', 'field'),
            ('confirm_with_human = true', 'confirm_with_human = 1', 'field'),
            ('plan = "ultra"', 'plan = 12', 'field'),
            ('pool = "claude-gpt"', 'pool = "gemini"', 'combination'),
            ('claude/opus/high', 'claude/opus/imaginary', 'combination'),
            ('"claude/fable"', '"codex/gpt-6-luna"', 'combination'),
            ('"codex/gpt-6-luna"', '"codex/gpt-6.2-sol"', 'combination'),
            ('design = "xhigh"', 'design = "imaginary"', 'field'),
            ('design = "xhigh"', 'research = "xhigh"', 'field'),
            ('task_defaults = { design = ["antigravity/gemini-4-neon/xhigh"] }',
             'task_defaults = { implement = ["antigravity/gemini-4-neon/xhigh"] }', 'field'),
            ('task_defaults = { design = ["antigravity/gemini-4-neon/xhigh"] }',
             'task_defaults = { design = ["antigravity/gemini-4-carbon/high"] }', 'combination'),
        )
        for before, after, code in changes:
            with self.subTest(after=after):
                self.assertIn(before, contents)
                path = self.write('preview.toml', contents.replace(before, after, 1))
                with self.assertRaises(routing.RouteRulesError) as caught:
                    routing.load_route_rules(path)
                self.assertEqual(caught.exception.code, code)

    def test_daily_task_selectors_are_validated_against_the_allowed_pool(self):
        contents = self.rules_without_task_models_or_defaults().replace(
            '[daily]', '[daily]\ntask_efforts = { review = "xhigh" }',
        ).replace('exclude_models = ["codex/gpt-6-astra"',
                  'exclude_models = ["codex/gpt-6.2-sol/low", "codex/gpt-6-astra"')
        changes = (
            ('task_models = []', 'field'),
            ('task_models = { research = ["codex/gpt-6.2-sol"] }', 'field'),
            ('task_models = { review = ["codex/gpt-6.2-sol"] }', 'field'),
            ('task_models = { design = [] }', 'combination'),
            ('task_models = { design = "codex/gpt-6.2-sol" }', 'combination'),
            ('task_models = { design = ["antigravity/gemini-4-carbon/high"] }', 'combination'),
            ('task_models = { design = ["codex/gpt-6.1-sol/high"] }', 'combination'),
            ('task_defaults = { implement = ["codex/gpt-6.2-sol/xhigh"] }', 'field'),
            ('task_defaults = { design = [] }', 'combination'),
            ('task_defaults = { design = ["codex/gpt-6.2-sol"] }', 'combination'),
            ('task_defaults = { design = ["codex/gpt-6-astra/high"] }', 'combination'),
            ('task_models = { design = ["codex/gpt-6.2-sol/xhigh"] }\n'
             'task_defaults = { design = ["codex/gpt-6.2-sol/high"] }', 'combination'),
            ('task_models = { design = ["codex/gpt-6.2-sol"] }', 'combination'),
        )
        for fields, code in changes:
            with self.subTest(fields=fields):
                path = self.write('preview.toml', contents.replace('[daily]', f'[daily]\n{fields}'))
                with self.assertRaises(routing.RouteRulesError) as caught:
                    routing.load_route_rules(path)
                self.assertEqual(caught.exception.code, code)

    def test_super_task_selectors_are_validated_against_the_allowed_pool(self):
        contents = self.rules_without_task_models_or_defaults().replace(
            '[blocked]\nmodels = [', '[blocked]\nmodels = [\n  "codex/gpt-6.3-astra/max",',
        ).replace('[super]', '[super]\ntask_defaults = { design = ["antigravity/gemini-4-neon/xhigh"] }')
        for fields, code in (
            ('task_models = []', 'field'),
            ('task_models = { implement = ["codex/gpt-6.3-astra/high"] }', 'field'),
            ('task_models = { review = [] }', 'combination'),
            ('task_models = { review = "codex/gpt-6.3-astra/high" }', 'combination'),
            ('task_models = { review = ["codex/gpt-6.2-sol/high"] }', 'combination'),
            ('task_models = { review = ["codex/gpt-6.3-astra/max"] }', 'combination'),
            ('task_models = { review = ["codex/gpt-6.3-astra"] }', 'combination'),
            ('task_models = { design = ["antigravity/gemini-4-neon/high"] }', 'combination'),
        ):
            with self.subTest(fields=fields):
                path = self.write('preview.toml', contents.replace('[super]', f'[super]\n{fields}'))
                with self.assertRaises(routing.RouteRulesError) as caught:
                    routing.load_route_rules(path)
                self.assertEqual(caught.exception.code, code)

        contents = contents.replace(
            'task_defaults = { design = ["antigravity/gemini-4-neon/xhigh"] }',
            'task_defaults = { design = ["antigravity/gemini-4-carbon/high"] }',
        ).replace('[super]', '[super]\ntask_models = { design = ["antigravity/gemini-4-carbon"] }')
        path = self.write('preview.toml', contents)
        with self.assertRaises(routing.RouteRulesError) as caught:
            routing.load_route_rules(path)
        self.assertEqual(caught.exception.code, 'combination')

    def test_domains_validation_rejects_invalid_fields_and_selectors(self):
        contents = routing.RULES_PATH.read_text(encoding='utf-8')
        for before, after, code in (
            ('[domains.3d]', '[domains.3d]\nunknown = true', 'field'),
            ('difficulties = ["hard"]', 'difficulties = ["extreme"]', 'field'),
            ('difficulties = ["hard"]', 'difficulties = ["standard"]', 'field'),
            ('difficulties = ["hard"]', 'difficulties = ["standard", "hard"]', 'field'),
            ('models = ["codex/gpt-6.3-astra/high", "codex/gpt-6.3-astra/xhigh", "antigravity/gemini-4-neon/high"]',
             'models = ["codex/gpt-6.2-sol/high"]', 'combination'),
            ('defaults = ["codex/gpt-6.3-astra/xhigh", "antigravity/gemini-4-neon/high"]',
             'defaults = ["antigravity/gemini-4-neon/xhigh"]', 'combination'),
        ):
            with self.subTest(after=after):
                path = self.write('preview.toml', contents.replace(before, after, 1))
                with self.assertRaises(routing.RouteRulesError) as caught:
                    routing.load_route_rules(path)
                self.assertEqual(caught.exception.code, code)

    def test_normalize_request_3d_orthogonal_and_legacy_aliases(self):
        rules = routing.load_route_rules()
        self.assertEqual(rules.normalize_request('suborc', 'design'), ('suborc', 'design', 'standard', None, None))
        self.assertEqual(rules.normalize_request('suborc', 'review', difficulty='hard'),
                         ('suborc', 'review', 'hard', None, None))
        self.assertEqual(rules.normalize_request('suborc', 'frontier'), ('suborc', 'design', 'hard', None, None))
        self.assertEqual(rules.normalize_request('suborc', 'research'), ('suborc', 'design', 'hard', None, None))
        self.assertEqual(rules.normalize_request('suborc', '3d'), ('suborc', 'design', 'hard', '3d', '3d'))
        self.assertEqual(rules.normalize_request('suborc', '3d', specialty='security'),
                         ('suborc', 'design', 'hard', '3d', 'security'))
        self.assertEqual(rules.normalize_request('suborc', 'design', specialty='security'),
                         ('suborc', 'design', 'hard', 'security', 'security'))
        self.assertEqual(rules.normalize_request('suborc', 'design', specialty='security', difficulty='standard'),
                         ('suborc', 'design', 'standard', 'security', 'security'))
        self.assertEqual(rules.normalize_request('suborc', 'design', domain='3d'),
                         ('suborc', 'design', 'hard', '3d', '3d'))
        for kwargs in (
            {'difficulty': 'extreme'},
            {'domain': 'unknown'},
            {'domain': 'security', 'specialty': '3d'},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(routing.RouteRulesError) as caught:
                rules.normalize_request('suborc', 'design', **kwargs)
            self.assertEqual(caught.exception.code, 'route_input')
        for alias in ('frontier', 'research', '3d'):
            with self.subTest(alias=alias), self.assertRaises(routing.RouteRulesError) as caught:
                rules.normalize_request('suborc', alias, difficulty='standard')
            self.assertEqual(caught.exception.code, 'route_input')
        with self.assertRaises(routing.RouteRulesError) as caught:
            rules.normalize_request('suborc', '3d', domain='security')
        self.assertEqual(caught.exception.code, 'route_input')

    def test_normalize_request_validates_action_per_difficulty(self):
        contents = self.rules_without_task_models_or_defaults().replace(
            '[super]\ntasks = ["design", "review", "investigation"]',
            '[super]\ntasks = ["design", "investigation"]',
        )
        rules = routing.load_route_rules(self.write('no-hard-review.toml', contents))
        self.assertEqual(rules.normalize_request('suborc', 'review', difficulty='standard'),
                         ('suborc', 'review', 'standard', None, None))
        with self.assertRaises(routing.RouteRulesError) as caught:
            rules.normalize_request('suborc', 'review', difficulty='hard')
        self.assertEqual(caught.exception.code, 'route_input')

    def test_removed_domain_overlay_rejects_alias_and_explicit_domain(self):
        import re

        base = routing.RULES_PATH.read_text(encoding='utf-8')
        no_3d = routing.load_route_rules(self.write(
            'no-3d.toml', re.sub(r'(?ms)^\[domains\.3d\]\n.*?(?=^\[|\Z)', '', base),
        ))
        with self.assertRaises(routing.RouteRulesError) as caught:
            no_3d.normalize_request('suborc', '3d')
        self.assertEqual(caught.exception.code, 'route_input')

        no_sec = routing.load_route_rules(self.write(
            'no-sec.toml', re.sub(r'(?ms)^\[domains\.security\]\n.*?(?=^\[|\Z)', '', base),
        ))
        with self.assertRaises(routing.RouteRulesError) as caught:
            no_sec.normalize_request('suborc', 'design', domain='security')
        self.assertEqual(caught.exception.code, 'route_input')
        self.assertEqual(no_sec.normalize_request('suborc', 'design', specialty='security'),
                         ('suborc', 'design', 'standard', None, 'security'))

    def test_plan_task_exclusions_reject_unknown_tasks_and_other_agents(self):
        for task, selector, code in (
            ('unknown', 'codex/gpt-6.2-sol/high', 'field'),
            ('implement', 'antigravity/gemini-4-neon/high', 'combination'),
        ):
            with self.subTest(task=task):
                path = self.write('preview.toml', routing.RULES_PATH.read_text(encoding='utf-8') +
                                  f'\n[plans.codex.plus]\ntask_exclude_models = {{ {task} = ["{selector}"] }}\n')
                with self.assertRaises(routing.RouteRulesError) as caught:
                    routing.load_route_rules(path)
                self.assertEqual(caught.exception.code, code)

    def test_worker_difficulty_models_and_defaults_validate_and_resolve(self):
        base = routing.RULES_PATH.read_text(encoding='utf-8')
        extra = (
            'defaults = ["codex/gpt-6.2-sol/high"]\n'
            'difficulty_models = { standard = ["grok/grok-4.7-build-fast/high", "cursor/grok-4.7-high"], '
            'hard = ["codex/gpt-6.2-sol/high", "grok/grok-4.7-build-fast/high"] }\n'
            'difficulty_defaults = { standard = ["grok/grok-4.7-build-fast/high", "cursor/grok-4.7-high"], '
            'hard = ["codex/gpt-6.2-sol/high"] }'
        )
        rules = routing.load_route_rules(
            self.write('worker-diff.toml', base.replace('defaults = ["codex/gpt-6.2-sol/high"]', extra, 1)),
        )
        self.assertTrue(rules.has_worker_difficulties)
        self.assertEqual([item.agent for item in rules.worker_models_for('standard')], ['grok', 'cursor'])
        self.assertEqual([item.agent for item in rules.worker_models_for('hard')], ['codex', 'grok'])
        self.assertEqual(rules.preferred_combos('worker', 'implement', difficulty='standard')[0].agent, 'grok')
        self.assertEqual(rules.preferred_combos('worker', 'implement', difficulty='hard')[0].agent, 'codex')
        bad = base.replace(
            'defaults = ["codex/gpt-6.2-sol/high"]',
            'defaults = ["codex/gpt-6.2-sol/high"]\ndifficulty_defaults = { extreme = ["codex/gpt-6.2-sol/high"] }',
            1,
        )
        with self.assertRaises(routing.RouteRulesError) as caught:
            routing.load_route_rules(self.write('worker-diff-bad.toml', bad))
        self.assertEqual(caught.exception.code, 'field')

    def test_domain_exclude_vendors_supports_standard_and_hard_and_validates(self):
        base = routing.RULES_PATH.read_text(encoding='utf-8')
        added = base + (
            '\n[domains.biomed]\n'
            'difficulties = ["standard", "hard"]\n'
            'exclude_vendors = ["anthropic"]\n'
            'description = "Avoid Anthropic models in biomed."\n'
        )
        rules = routing.load_route_rules(self.write('biomed.toml', added))
        overlay = rules.domain_overlay('biomed', 'standard')
        self.assertIsNotNone(overlay)
        self.assertEqual(overlay.exclude_vendors, ('anthropic',))
        self.assertEqual(rules.domain_overlay('biomed', 'hard').exclude_vendors, ('anthropic',))
        self.assertEqual(rules.normalize_request('rootorc', 'design', domain='biomed'),
                         ('rootorc', 'design', 'standard', 'biomed', 'biomed'))
        self.assertEqual(rules.normalize_request('suborc', 'design', domain='biomed'),
                         ('suborc', 'design', 'standard', 'biomed', 'biomed'))
        self.assertEqual(rules.normalize_request('suborc', 'design', difficulty='hard', domain='biomed'),
                         ('suborc', 'design', 'hard', 'biomed', 'biomed'))
        for invalid in (
            '\n[domains.bad]\ndifficulties = ["standard", "hard"]\nexclude_vendors = []\n',
            '\n[domains.bad]\ndifficulties = ["standard", "hard"]\nexclude_vendors = ["Anthropic"]\n',
            '\n[domains.bad]\ndifficulties = ["standard", "hard"]\nexclude_vendors = ["anthropic", "anthropic"]\n',
            '\n[domains.bad]\ndifficulties = ["standard", "hard"]\nexclude_vendors = ["anthropic"]\nmodels = ["codex/gpt-6.3-astra/high"]\n',
        ):
            with self.subTest(invalid=invalid), self.assertRaises(routing.RouteRulesError) as caught:
                routing.load_route_rules(self.write('bad-domain.toml', base + invalid))
            self.assertEqual(caught.exception.code, 'field')
