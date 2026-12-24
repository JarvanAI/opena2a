from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.catalog.build import Catalog
from opena2a.quota.accounts import Account, load_accounts
from opena2a.quota.collect import _save_run
from opena2a.quota.forecast import Forecast, load_quota_rules
from opena2a.quota.model import Observation, ParseResult, ResetCredits
from opena2a.router.rules import RULES_PATH, ModelSelector, load_route_rules
from opena2a.store import open_db

from opena2a.router import recommend as routing


NOW = '2030-01-01T12:00:00Z'
TODAY = date(2030, 1, 1)
RESET = '2030-01-01T16:00:00Z'
CODEX = Account('<codex-a>', 'codex', 'prolite', 'fixture-codex-source', None, True)
CODEX_B = replace(CODEX, id='<codex-b>', source_key='fixture-alternate')
AGY = Account('<agy-a>', 'antigravity', 'pro', 'fixture-agy-source', None, True)
ULTRA = replace(
    AGY, id='<agy-b>', plan='ultra', source_key='fixture-agy-b', agyw_profile='fixture_isolated',
)
GROK = Account('<grok-a>', 'grok', None, 'fixture-grok-source', None, True)
CURSOR = Account('<cursor-a>', 'cursor', 'legacy', None, None, True)
CLAUDE = Account('<claude-a>', 'claude', 'pro', None, None, True)
DSH = Account('<dsh-a>', 'dsh', None, None, None, False)


def combo(agent, model, effort=None, tier='low', *, pool='default', cost=3, flags=(), status='unlabeled',
          specialty=(), default=False):
    return {
        'agent': agent, 'model': model, 'effort': effort,
        'cli_model_id': f'{model}-{effort}' if agent == 'antigravity' and effort else model,
        'tier': tier, 'pool': pool, 'cost_per_task': cost, 'flags': flags, 'status': status,
        'is_default': default, 'specialty': specialty,
        'labels': [{'id': 'fixture-private-label', 'evidence': 'fixture@example.com'}],
    }


def reason_codes(candidate):
    return {reason['fact'] for reason in candidate['reasons']}


class RecommendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict('os.environ', {'OPENA2A_CONFIG_DIR': str(self.root / 'config')}))
        self.conn = self.enterContext(closing(open_db(self.root / 'test.sqlite')))
        self.rules = load_route_rules()
        self.quota_rules = load_quota_rules()

    def configure(self, contents):
        path = self.root / 'rules.toml'
        path.write_text(contents, encoding='utf-8')
        self.rules = load_route_rules(path)

    def route(self, models, accounts, role='suborc', task='investigation', specialty=None,
              difficulty=None, domain=None):
        return routing.recommend(
            self.conn, routing.RouteRequest(role, task, specialty, difficulty=difficulty, domain=domain),
            accounts=accounts, rules=self.rules,
            quota_rules=self.quota_rules, catalog=Catalog(models, [], None, {}), now=NOW, today=TODAY,
        ).to_payload()

    def active(self, source, account, at=NOW):
        _save_run(self.conn, source, at, ParseResult(active={account.agent: account.id}), None)

    def usage(self, account, pool, percent, at=NOW, period='weekly', reset=RESET, source='orca', credits=()):
        _save_run(self.conn, source, NOW, ParseResult(
            [Observation(account.id, account.agent, pool, period, percent, reset, at)], list(credits),
        ), None)

    def test_rootorc_routes_in_fixed_order_across_providers(self):
        self.active('agy-auth', AGY)
        self.active('codex-auth', CODEX)
        models = [
            combo('claude', 'fable', 'high', 'frontier', cost=1),
            combo('claude', 'opus', 'high', 'frontier', cost=4, flags=('knee',)),
            combo('claude', 'sonnet', 'high', 'medium', cost=6),
            combo('antigravity', 'claude-opus-5-5', 'medium', 'high', pool='claude-gpt'),
            combo('antigravity', 'claude-opus-5-5', 'high', 'high', pool='claude-gpt'),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini', status='discouraged'),
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
            combo('antigravity', 'gemini-4-hydrogen', 'xhigh', 'frontier', pool='gemini'),
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier'),
            combo('codex', 'gpt-6.3-astra', 'high', 'frontier'),
        ]
        accounts = [AGY, ULTRA, CODEX, CLAUDE]
        self.usage(CLAUDE, 'default', 98)
        route = self.route(models, accounts, role='rootorc', specialty='security')
        shortlist = [route['primary'], *route['fallbacks']]
        self.assertEqual(list(dict.fromkeys((row['model'], row['effort']) for row in shortlist)), [
            ('gemini-4-neon', 'xhigh'), ('gemini-4-neon', 'high'), ('opus', 'high'),
            ('claude-opus-5-5', 'high'), ('gpt-6.3-astra', 'high'),
        ])
        self.assertEqual((shortlist[0]['account'], shortlist[0]['effort']), (ULTRA.id, 'xhigh'))
        self.assertEqual(next(row for row in shortlist if row['account'] == ULTRA.id)['launch']['method'], 'agyw')
        self.assertEqual(shortlist[-1]['launch']['method'], 'orca')
        non_ultra = self.route(models, [AGY, CODEX, CLAUDE], role='rootorc')
        self.assertEqual((non_ultra['primary']['account'], non_ultra['primary']['model'], non_ultra['primary']['effort']),
                         (AGY.id, 'gemini-4-neon', 'high'))
        excluded = {(row['model'], row['account'], row['rule']) for row in route['excluded']}
        self.assertIn(('fable', CLAUDE.id, 'R-plan-exclusions'), excluded)
        self.assertIn(('claude-opus-5-5', AGY.id, 'R-plan-exclusions'), excluded)
        agy_models = [row for row in models if row['agent'] == 'antigravity' and row['effort'] not in ('high', 'xhigh')]
        self.assertEqual(self.route(agy_models, [ULTRA], role='rootorc')['primary']['effort'], 'medium')
        self.usage(CLAUDE, 'default', 100)
        self.assertEqual(self.route(models, [ULTRA, CODEX, CLAUDE], role='rootorc')['primary']['account'], ULTRA.id)
        unavailable = [replace(CLAUDE, plan='max'), AGY, CODEX]
        self.assertEqual(self.route(models, unavailable, role='rootorc')['primary']['model'], 'gemini-4-neon')
        self.assertEqual(self.route(models, [CODEX], role='rootorc')['primary']['model'], 'gpt-6.3-astra')
        suborc_cc = self.route([combo('claude', 'opus', 'high', 'medium', cost=3.5)],
                               [replace(CLAUDE, id='<claude-suborc>')], role='suborc', task='design')
        self.assertEqual((suborc_cc['primary']['agent'], suborc_cc['primary']['model'], suborc_cc['primary']['effort']),
                         ('claude', 'opus', 'high'))
        self.assertEqual(suborc_cc['primary']['launch']['method'], 'orca')
        self.assertIn('--effort', suborc_cc['primary']['launch']['steps'][0])

    def test_worker_prefers_sol_high_and_saves_with_grok_cursor_then_dsh(self):
        self.active('codex-auth', CODEX)
        self.active('grok-switch', GROK)
        models = [
            combo('codex', 'gpt-6-luna', 'high'),
            combo('codex', 'gpt-6.2-sol', 'medium', 'medium'),
            combo('codex', 'gpt-6.2-sol', 'high', 'medium'),
            combo('codex', 'gpt-6.2-sol', 'low'),
            combo('grok', 'grok-4.7-build-fast', 'high'),
            combo('cursor', 'grok-4.7-high', pool='cursor-models'),
            combo('dsh', 'deepseek-flash'),
        ]
        accounts = [CODEX, GROK, CURSOR, DSH]
        route = self.route(models, accounts, role='worker')
        self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gpt-6.2-sol', 'high'))
        self.assertEqual([item['agent'] for item in route['fallbacks']], ['grok', 'cursor', 'dsh'])
        self.assertEqual(self.route(models, accounts, role='worker', task='implement')['primary']['effort'], 'high')

        self.usage(CODEX, 'default', 98)
        route = self.route(models, accounts, role='worker')
        shortlist = [route['primary'], *route['fallbacks']]
        self.assertEqual([item['agent'] for item in shortlist], ['grok', 'cursor', 'dsh', 'codex'])
        self.assertEqual(shortlist[-1]['posture'], 'save')

    def test_design_and_review_default_to_neon_high_with_task_specific_codex_fallbacks(self):
        self.active('codex-auth', CODEX)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini',
                  status='discouraged', flags=('knee',)),
            combo('codex', 'gpt-6.2-sol', 'xhigh', 'high'),
            combo('codex', 'gpt-6.2-sol', 'high', 'high'),
            combo('codex', 'gpt-6.1-sol', 'xhigh', 'high'),
            combo('antigravity', 'gemini-4-hydrogen', 'xhigh', 'medium', pool='gemini'),
            combo('codex', 'gpt-6.3-astra', 'high', 'high'),
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier'),
        ]
        for task, primary, fallback in (
            ('design', ('gemini-4-neon', 'high'), ('gpt-6.3-astra', 'high')),
            ('review', ('gpt-6.3-astra', 'high'), ('gemini-4-neon', 'high')),
        ):
            with self.subTest(task=task):
                route = self.route(models, [ULTRA, CODEX], task=task)
                shortlist = [route['primary'], *route['fallbacks']]
                self.assertEqual({(item['model'], item['effort']) for item in shortlist},
                                 {primary, fallback})
                self.assertEqual((route['primary']['model'], route['primary']['effort']), primary)
                self.assertIn('configured_default', reason_codes(route['primary']))

    def test_investigation_defaults_to_neon_medium_and_allows_multiple_sol_efforts(self):
        self.active('codex-auth', CODEX)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini'),
            combo('codex', 'gpt-6.2-sol', 'high', 'high'),
            combo('codex', 'gpt-6.2-sol', 'medium', 'medium'),
        ]
        route = self.route(models, [ULTRA, CODEX], task='investigation')
        self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gemini-4-neon', 'medium'))
        self.assertIn('configured_default', reason_codes(route['primary']))
        self.assertEqual({(row['model'], row['effort']) for row in route['fallbacks']},
                         {('gpt-6.2-sol', 'medium'), ('gpt-6.2-sol', 'high')})

    def test_daily_task_model_selectors_pin_efforts_and_defaults(self):
        self.rules = replace(self.rules, daily_task_defaults={
            **self.rules.daily_task_defaults, 'design': (ModelSelector('codex', 'gpt-6.3-astra', 'high'),),
        })
        self.active('agy-auth', AGY)
        self.active('codex-auth', CODEX)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini', cost=1,
                  flags=('knee',), default=True),
            combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini', cost=2),
            combo('codex', 'gpt-6.2-sol', 'xhigh', 'frontier', flags=('knee',)),
            combo('codex', 'gpt-6.2-sol', 'high', 'medium'),
            combo('codex', 'gpt-6.2-sol', 'medium', 'medium', flags=('knee',)),
            combo('codex', 'gpt-6.1-sol', 'xhigh', 'high'),
            combo('codex', 'gpt-6.3-astra', 'high', 'frontier', flags=('knee',)),
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier'),
        ]
        for task, expected, wrong_effort, sol_medium_reason in (
            ('design', [('gpt-6.3-astra', 'high'), ('gemini-4-neon', 'high')], 'medium',
             ('R-daily-medium', 'daily_model_not_allowed')),
            ('review', [('gpt-6.3-astra', 'high'), ('gemini-4-neon', 'high')], 'medium',
             ('R-daily-medium', 'daily_model_not_allowed')),
            ('investigation', [('gemini-4-neon', 'medium'), ('gpt-6.2-sol', 'high')], 'high',
             ('R-pareto-knee', 'knee')),
        ):
            with self.subTest(task=task):
                route = self.route(models, [AGY, CODEX], task=task)
                shortlist = [route['primary'], *route['fallbacks']]
                self.assertEqual([(item['model'], item['effort']) for item in shortlist], expected)
                excluded = {(row['model'], row['effort']): (row['rule'], row['fact']) for row in route['excluded']}
                self.assertEqual(excluded['gpt-6.1-sol', 'xhigh'], ('R-daily-medium', 'daily_model_not_allowed'))
                self.assertEqual(excluded['gemini-4-neon', wrong_effort], ('R-daily-medium', 'task_effort_required'))
                self.assertEqual(excluded['gpt-6.2-sol', 'medium'], sol_medium_reason)
                if task == 'design':
                    self.assertIn('configured_default', reason_codes(route['primary']))
                    self.assertEqual(excluded['gpt-6.3-astra', 'xhigh'], ('R-daily-medium', 'task_effort_required'))

    def test_daily_task_default_can_prefer_a_combo_from_the_global_pool(self):
        self.rules = replace(
            self.rules,
            daily_task_models={},
            daily_task_defaults={'investigation': (ModelSelector('codex', 'gpt-6.2-sol', 'medium'),)},
        )
        self.active('agy-auth', AGY)
        self.active('codex-auth', CODEX)
        route = self.route([
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini', cost=1),
            combo('codex', 'gpt-6.2-sol', 'medium', 'medium'),
        ], [AGY, CODEX])
        self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gpt-6.2-sol', 'medium'))

    def test_super_admits_high_tier_only_for_precise_selectors(self):
        self.rules = replace(self.rules, super_task_models={})
        self.active('agy-auth', AGY)
        self.active('codex-auth', CODEX)
        route = self.route([
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini'),
            combo('codex', 'gpt-6.3-astra', 'high', 'high'),
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier'),
        ], [AGY, CODEX], task='frontier')
        self.assertIsNotNone(route['primary'])
        self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gemini-4-neon', 'high'))
        self.assertEqual([(row['model'], row['effort']) for row in route['fallbacks']], [('gpt-6.3-astra', 'xhigh')])
        self.assertEqual({(row['model'], row['effort'], row['rule'], row['fact'])
                          for row in route['excluded'] if row['model'] is not None}, {
            ('gemini-4-neon', 'medium', 'R-super-pool', 'super_pool_ineligible'),
            ('gpt-6.3-astra', 'high', 'R-super-pool', 'super_pool_ineligible'),
        })

    def test_3d_overlay_pins_neon_high_while_hard_design_and_research_unlock_xhigh_and_max(self):
        self.active('agy-auth', AGY)
        self.active('codex-auth', CODEX)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini', status='discouraged'),
            combo('codex', 'gpt-6.3-astra', 'high', 'high'),
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier'),
            combo('codex', 'gpt-6.3-astra', 'max', 'frontier', flags=('knee',)),
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
        ]
        for kwargs in ({'task': '3d'}, {'task': 'design', 'difficulty': 'hard', 'domain': '3d'}):
            with self.subTest(**kwargs):
                route = self.route(models, [ULTRA, CODEX], **kwargs)
                candidates = [route['primary'], *route['fallbacks']]
                self.assertEqual((route['task_kind'], route['difficulty'], route['domain']), ('design', 'hard', '3d'))
                self.assertEqual({(row['model'], row['effort']) for row in candidates}, {
                    ('gemini-4-neon', 'high'), ('gpt-6.3-astra', 'high'), ('gpt-6.3-astra', 'xhigh'),
                })
                self.assertEqual({(row['model'], row['effort'], row['rule'], row['fact'])
                                  for row in route['excluded'] if row['model'] is not None}, {
                    ('gemini-4-neon', 'xhigh', 'R-super-pool', 'super_pool_ineligible'),
                    ('gpt-6.3-astra', 'max', 'R-super-pool', 'super_pool_ineligible'),
                    ('gemini-4-carbon', 'high', 'R-specialty', 'specialty_required'),
                })
        for kwargs in ({'task': 'research'}, {'task': 'frontier'}, {'task': 'design', 'difficulty': 'hard'}):
            with self.subTest(**kwargs):
                route = self.route(models, [ULTRA, CODEX], **kwargs)
                candidates = [route['primary'], *route['fallbacks']]
                self.assertEqual((route['task_kind'], route['difficulty'], route['domain']), ('design', 'hard', None))
                self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gemini-4-neon', 'xhigh'))
                self.assertEqual({(row['model'], row['effort']) for row in candidates}, {
                    ('gemini-4-neon', 'high'), ('gemini-4-neon', 'xhigh'),
                    ('gpt-6.3-astra', 'high'), ('gpt-6.3-astra', 'xhigh'), ('gpt-6.3-astra', 'max'),
                })

    def test_super_task_model_without_effort_still_checks_knee_and_tier(self):
        self.rules = replace(self.rules, super_task_models={
            'frontier': (ModelSelector('codex', 'gpt-6.3-astra', None),
                         ModelSelector('antigravity', 'gemini-4-neon', None)),
        })
        self.active('codex-auth', CODEX)
        route = self.route([
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier'),
            combo('codex', 'gpt-6.3-astra', 'max', 'frontier', flags=('knee',)),
            combo('codex', 'gpt-6.3-astra', 'high', 'high'),
        ], [CODEX], task='frontier')
        self.assertEqual(route['primary']['effort'], 'xhigh')
        self.assertEqual(route['fallbacks'], [])
        self.assertEqual({(row['effort'], row['rule'], row['fact']) for row in route['excluded'] if row['model']}, {
            ('max', 'R-pareto-knee', 'knee'),
            ('high', 'R-super-pool', 'super_pool_ineligible'),
        })

    def test_plan_model_exclusions_apply_by_task_to_every_role(self):
        self.configure(RULES_PATH.read_text(encoding='utf-8') + """
[plans.codex.prolite]
exclude_models = ["codex/gpt-6.2-sol/medium"]
[plans.codex.prolite.task_exclude_models]
investigation = ["codex/gpt-6.2-sol/high", "codex/gpt-6.3-astra/high"]
implement = ["codex/gpt-6.2-sol/high"]
review = ["codex/gpt-6.3-astra/xhigh"]
""")
        self.active('codex-auth', CODEX)
        models = [
            combo('codex', 'gpt-6.2-sol', 'high', 'medium'),
            combo('codex', 'gpt-6.2-sol', 'medium', 'medium'),
            combo('codex', 'gpt-6.3-astra', 'high', 'frontier'),
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier'),
        ]
        for role, task, difficulty, model, effort in (
            ('suborc', 'investigation', 'standard', 'gpt-6.2-sol', 'high'),
            ('suborc', 'review', 'hard', 'gpt-6.3-astra', 'xhigh'),
            ('worker', 'implement', 'standard', 'gpt-6.2-sol', 'high'),
            ('rootorc', 'investigation', 'standard', 'gpt-6.3-astra', 'high'),
        ):
            with self.subTest(role=role, task=task, difficulty=difficulty):
                route = self.route(models, [CODEX], role=role, task=task, difficulty=difficulty)
                excluded = {(row['model'], row['effort'], row['rule'], row['fact']) for row in route['excluded']}
                for key in ((model, effort), ('gpt-6.2-sol', 'medium')):
                    self.assertIn((*key, 'R-plan-exclusions', 'plan_model_excluded'), excluded)
                choices = [row for row in [route['primary'], *route['fallbacks']] if row is not None]
                self.assertNotIn((model, effort), {(row['model'], row['effort']) for row in choices})
                other_plan = self.route(models, [replace(CODEX, plan='plus')], role=role, task=task, difficulty=difficulty)
                choices = [other_plan['primary'], *other_plan['fallbacks']]
                self.assertIn((model, effort), {(row['model'], row['effort']) for row in choices})
        other_task = self.route(models, [CODEX], role='rootorc', task='design')
        self.assertEqual(other_task['primary']['model'], 'gpt-6.3-astra')

    def test_frontier_prefers_ultra_neon_and_preserves_security_routing(self):
        self.active('codex-auth', CODEX)
        self.active('agy-auth', AGY)
        models = [
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier', cost=1),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', cost=5, pool='gemini', status='discouraged'),
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
        ]
        for task, expected in (('frontier', 'gemini-4-neon'), ('research', 'gemini-4-neon'),
                               ('3d', 'gpt-6.3-astra')):
            with self.subTest(task=task):
                route = self.route(models, [CODEX, AGY, ULTRA], task=task)
                self.assertEqual(route['primary']['model'], expected)
                shortlist = [route['primary'], *route['fallbacks']]
                self.assertNotIn('gemini-4-carbon', {item['model'] for item in shortlist})
                other = self.route(models, [CODEX, AGY, ULTRA], task=task, specialty='other')
                self.assertEqual(other['primary']['model'], expected)
                secure = self.route(models, [CODEX, AGY, ULTRA], task=task, specialty='security')['primary']
                self.assertEqual((secure['model'], secure['account']), ('gemini-4-carbon', ULTRA.id))
        unavailable = replace(ULTRA, paused_until=date(2030, 1, 2))
        for plan in ('pro', None):
            for specialty in (None, 'security'):
                route = self.route(models, [CODEX, replace(AGY, plan=plan), unavailable],
                                   task='frontier', specialty=specialty)
                self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gemini-4-neon', 'high'))

    def test_review_hard_preserves_gpt_caution_with_three_family_triad(self):
        self.active('codex-auth', CODEX)
        self.active('agy-auth', AGY)
        models = [
            combo('codex', 'gpt-6.3-astra', 'high', 'high', cost=2.1),
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier', cost=2.5),
            combo('codex', 'gpt-6.3-astra', 'max', 'frontier', cost=4.0, flags=('knee',)),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini', cost=3.7),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini', status='discouraged', cost=6.4),
            combo('antigravity', 'claude-opus-5-5', 'high', 'medium', pool='claude-gpt', cost=3.5),
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
        ]
        route = self.route(models, [AGY, ULTRA, CODEX], task='review', difficulty='hard')
        self.assertEqual((route['task_kind'], route['difficulty'], route['domain']), ('review', 'hard', None))
        self.assertEqual((route['primary']['agent'], route['primary']['model'], route['primary']['effort']),
                         ('codex', 'gpt-6.3-astra', 'xhigh'))
        shortlist = [route['primary'], *route['fallbacks']]
        self.assertEqual([(row['model'], row['effort']) for row in shortlist[:3]], [
            ('gpt-6.3-astra', 'xhigh'), ('gpt-6.3-astra', 'max'), ('gpt-6.3-astra', 'high'),
        ])
        shortlist_set = {(row['account'], row['model'], row['effort']) for row in shortlist}
        self.assertIn((ULTRA.id, 'gemini-4-neon', 'xhigh'), shortlist_set)
        self.assertIn((ULTRA.id, 'claude-opus-5-5', 'high'), shortlist_set)
        self.assertNotIn((ULTRA.id, 'gemini-4-carbon', 'high'), shortlist_set)
        plan_excluded = {(row['account'], row['model'], row['effort']) for row in route['excluded']
                         if row['rule'] == 'R-plan-exclusions'}
        self.assertEqual(plan_excluded, {
            (AGY.id, 'gemini-4-neon', 'xhigh'),
            (AGY.id, 'claude-opus-5-5', 'high'),
            (AGY.id, 'gemini-4-carbon', 'high'),
        })

    def test_security_domain_explicit_standard_stays_in_standard_pool(self):
        self.active('codex-auth', CODEX)
        self.active('agy-auth', AGY)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini', status='discouraged'),
            combo('codex', 'gpt-6.3-astra', 'high', 'high'),
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
        ]
        hard_from_specialty = self.route(models, [ULTRA, CODEX], task='design', specialty='security')
        self.assertEqual((hard_from_specialty['difficulty'], hard_from_specialty['domain']), ('hard', 'security'))
        self.assertEqual(hard_from_specialty['primary']['model'], 'gemini-4-carbon')
        hard_from_domain = self.route(models, [ULTRA, CODEX], task='design', domain='security')
        self.assertEqual((hard_from_domain['difficulty'], hard_from_domain['domain']), ('hard', 'security'))
        self.assertEqual(hard_from_domain['primary']['model'], 'gemini-4-carbon')
        standard_explicit = self.route(models, [ULTRA, CODEX], task='design', difficulty='standard', domain='security')
        self.assertEqual((standard_explicit['difficulty'], standard_explicit['domain']), ('standard', 'security'))
        self.assertEqual(standard_explicit['primary']['model'], 'gemini-4-neon')
        self.assertNotIn('gemini-4-carbon', {
            row['model'] for row in [standard_explicit['primary'], *standard_explicit['fallbacks']]
        })

    def test_security_carbon_does_not_bypass_effort_whitelist(self):
        self.active('codex-auth', CODEX)
        self.active('agy-auth', AGY)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-carbon', 'medium', 'frontier', pool='gemini', specialty=('security',)),
        ]
        for kwargs, expected_domain in (
            ({'task': 'design', 'difficulty': 'hard', 'domain': 'security'}, 'security'),
            ({'task': '3d', 'specialty': 'security'}, '3d'),
        ):
            with self.subTest(**kwargs):
                route = self.route(models, [ULTRA, CODEX], **kwargs)
                self.assertEqual((route['task_kind'], route['difficulty'], route['domain']),
                                 ('design', 'hard', expected_domain))
                self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gemini-4-neon', 'high'))
                self.assertNotIn(('gemini-4-carbon', 'medium'), {
                    (row['model'], row['effort']) for row in [route['primary'], *route['fallbacks']]
                })
                self.assertIn(('gemini-4-carbon', 'medium', 'R-super-pool', 'super_pool_ineligible'), {
                    (row['model'], row['effort'], row['rule'], row['fact']) for row in route['excluded']
                })

    def test_legacy_3d_with_security_keeps_neon_high_limit_and_requires_active_overlay(self):
        import re

        self.active('agy-auth', AGY)
        neon_only = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini', status='discouraged'),
        ]
        route = self.route(neon_only, [ULTRA], task='3d', specialty='security')
        self.assertEqual((route['task_kind'], route['difficulty'], route['domain']), ('design', 'hard', '3d'))
        self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gemini-4-neon', 'high'))
        self.assertEqual(route['fallbacks'], [])
        self.assertIn(('gemini-4-neon', 'xhigh', 'R-super-pool', 'super_pool_ineligible'), {
            (row['model'], row['effort'], row['rule'], row['fact']) for row in route['excluded']
        })

        with_carbon = [
            *neon_only,
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
        ]
        route_carbon = self.route(with_carbon, [ULTRA], task='3d', specialty='security')
        self.assertEqual((route_carbon['primary']['model'], route_carbon['primary']['effort']),
                         ('gemini-4-carbon', 'high'))
        self.assertEqual([(row['model'], row['effort']) for row in route_carbon['fallbacks']],
                         [('gemini-4-neon', 'high')])

        self.configure(re.sub(
            r'(?ms)^\[domains\.security\]\n.*?(?=^\[|\Z)', '',
            RULES_PATH.read_text(encoding='utf-8'),
        ))
        no_sec = self.route(with_carbon, [ULTRA], task='frontier', specialty='security')
        self.assertIsNone(no_sec['domain'])
        self.assertEqual((no_sec['primary']['model'], no_sec['primary']['effort']), ('gemini-4-neon', 'xhigh'))
        self.assertIn(('gemini-4-carbon', 'high', 'R-specialty', 'specialty_required'), {
            (row['model'], row['effort'], row['rule'], row['fact']) for row in no_sec['excluded']
        })

    def test_frontier_shortlists_all_astra_efforts_with_and_without_security(self):
        self.active('codex-auth', CODEX)
        self.active('agy-auth', AGY)
        models = [
            combo('codex', 'gpt-6.3-astra', 'high', 'high'),
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier'),
            combo('codex', 'gpt-6.3-astra', 'max', 'frontier', flags=('knee',)),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini', status='discouraged'),
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
        ]
        expected = {
            (CODEX.id, 'gpt-6.3-astra', 'high'),
            (CODEX.id, 'gpt-6.3-astra', 'xhigh'),
            (CODEX.id, 'gpt-6.3-astra', 'max'),
            (AGY.id, 'gemini-4-neon', 'high'),
            (ULTRA.id, 'gemini-4-neon', 'high'),
            (ULTRA.id, 'gemini-4-neon', 'xhigh'),
        }
        for specialty in (None, 'security'):
            with self.subTest(specialty=specialty):
                route = self.route(models, [AGY, ULTRA, CODEX], task='frontier', specialty=specialty)
                candidates = [route['primary'], *route['fallbacks']]
                carbon = {(ULTRA.id, 'gemini-4-carbon', 'high')} if specialty == 'security' else set()
                self.assertEqual({(row['account'], row['model'], row['effort']) for row in candidates}, expected | carbon)
                plan_exclusions = {(row['account'], row['model'], row['effort']) for row in route['excluded']
                                   if row['rule'] == 'R-plan-exclusions'}
                self.assertEqual(plan_exclusions, {
                    (AGY.id, 'gemini-4-neon', 'xhigh'),
                    (AGY.id, 'gemini-4-carbon', 'high'),
                })

    def test_worker_retires_grok_46_and_keeps_only_grok_47_high(self):
        self.active('grok-switch', GROK)
        models = [
            *(combo('grok', 'grok-4.5', effort) for effort in ('low', 'medium', 'high')),
            *(combo('grok', 'grok-4.6', effort) for effort in ('low', 'medium', 'high', 'xhigh')),
            *(combo('grok', 'grok-4.7', effort) for effort in ('low', 'high', 'xhigh')),
            *(combo('grok', 'grok-4.7-build-fast', effort) for effort in ('low', 'high', 'xhigh')),
            *(combo('cursor', f'cursor-grok-4.6-{effort}', pool='cursor-models')
              for effort in ('low', 'medium', 'high', 'xhigh')),
            *(combo('cursor', f'grok-4.7-{effort}', pool='cursor-models') for effort in ('low', 'high', 'xhigh')),
        ]
        route = self.route(models, [GROK, CURSOR], role='worker', task='implement')
        candidates = [route['primary'], *route['fallbacks']]
        self.assertEqual([(row['agent'], row['model'], row['effort']) for row in candidates],
                         [('grok', 'grok-4.7-build-fast', 'high'), ('cursor', 'grok-4.7-high', None)])
        cursor = next(row for row in candidates if row['agent'] == 'cursor')
        self.assertEqual(cursor['cli_model_id'], 'grok-4.7[context=500k,reasoning_effort=high,fast=false]')
        self.assertEqual(cursor['launch']['steps'][0][:5], [
            'orca', 'orchestration', 'worker-start', '--agent', 'cursor',
        ])
        self.assertIn('grok-4.7[context=500k,reasoning_effort=high,fast=false]', cursor['launch']['steps'][0])

    def test_daily_and_super_pool_route_only_eligible_models(self):
        self.active('agy-auth', AGY)
        self.active('codex-auth', CODEX)
        models = [
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier'),
            combo('antigravity', 'gemini-pro-orchestrator-neon', None, 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini', cost=2),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini', status='discouraged'),
            combo('antigravity', 'gemini-4-neon', 'low', 'medium', pool='gemini', status='forbidden'),
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
            combo('antigravity', 'claude-opus-5-5', 'high', 'high', pool='claude-gpt', cost=1),
        ]
        daily = self.route(models, [CODEX, AGY, ULTRA])
        self.assertEqual((daily['primary']['model'], daily['primary']['effort']), ('gemini-4-neon', 'medium'))
        self.assertTrue({'gemini-4-carbon', 'gpt-6.3-astra', 'gemini-pro-orchestrator-neon', 'claude-opus-5-5'} <= {
            item['model'] for item in daily['excluded']
        })
        frontier = self.route(models, [CODEX, AGY, ULTRA], task='research')
        self.assertIn('gpt-6.3-astra', {c['model'] for c in [frontier['primary'], *frontier['fallbacks']]})
        self.assertNotIn('gemini-4-carbon', {c['model'] for c in [frontier['primary'], *frontier['fallbacks']]})
        specialized = self.route(models, [CODEX, AGY, ULTRA], task='research', specialty='security')
        self.assertEqual((specialized['primary']['model'], specialized['primary']['account']),
                         ('gemini-4-carbon', ULTRA.id))
        empty = self.route(models[6:], [AGY], task='frontier', specialty='security')
        self.assertIsNone(empty['primary'])
        self.assertIsNone(empty['posture'])
        self.assertEqual(empty['fallbacks'], [])
        self.assertTrue(empty['excluded'])
        self.assertIn('super_pool_downgrade_review', empty['warnings'])

    def test_fixed_claude_and_worker_order_with_expiry(self):
        self.active('grok-switch', GROK)
        models = [
            combo('grok', 'grok-4.7-build-fast', 'high'), combo('claude', 'opus', 'high', 'high'),
            combo('cursor', 'grok-4.7-high', pool='cursor-models', cost=7),
            combo('cursor', 'composer-2.5', tier='unknown', pool='cursor-models', cost=None),
            combo('cursor', 'cursor-grok-4.6-high', pool='cursor-models', cost=1),
            combo('dsh', 'deepseek-flash'),
        ]
        accounts = [CURSOR, GROK, DSH]
        missing = self.route(models, accounts, role='rootorc')
        self.assertIsNone(missing['primary'])
        self.assertTrue(missing['excluded'])
        fixed = self.route(models, accounts + [CLAUDE], role='rootorc')
        self.assertEqual(fixed['primary']['launch']['method'], 'existing_rootorc')
        worker = self.route(models, accounts, role='worker')
        self.assertEqual(worker['primary']['agent'], 'grok')
        self.assertEqual(worker['primary']['launch']['method'], 'orca')
        self.assertIn('grok_expiry_unknown:<grok-a>', worker['warnings'])
        self.assertNotIn('launch_unverified', reason_codes(worker['primary']))
        dsh_fallback = next(row for row in worker['fallbacks'] if row['agent'] == 'dsh')
        self.assertEqual(dsh_fallback['launch']['method'], 'launch_unverified')
        self.assertIn('launch_unverified', reason_codes(dsh_fallback))
        expired = self.route(models, [CURSOR, DSH, replace(GROK, expires=date(2029, 12, 30))], role='worker')
        self.assertEqual(expired['primary']['model'], 'grok-4.7-high')
        self.assertNotIn('composer-2.5', [row['model'] for row in expired['fallbacks']])
        self.assertIn('R-subscription-expiry', {row['rule'] for row in expired['excluded']})

    def test_active_account_gates_and_agy_argon_pool(self):
        models = [
            combo('codex', 'gpt-6.2-sol', 'high', 'high'),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'gemini-4-argon', 'high', 'medium', pool='gemini'),
        ]
        unavailable = self.route(models, [CODEX, CODEX_B, AGY])
        self.assertIsNone(unavailable['primary'])
        self.rules = replace(self.rules, daily_task_models={}, daily_task_defaults={})
        self.active('agy-auth', AGY, '2030-01-01T08:59:00Z')
        self.active('codex-auth', CODEX)
        self.usage(AGY, 'gemini', 38)
        route = self.route(models, [CODEX, CODEX_B, AGY, ULTRA])
        choices = [route['primary'], *route['fallbacks']]
        self.assertNotIn(CODEX_B.id, {c['account'] for c in choices})
        self.assertIn('active_account_stale:<agy-a>', route['warnings'])
        argon = {c['account']: c for c in choices if c['model'] == 'gemini-4-argon'}
        self.assertEqual(argon[AGY.id]['quota']['pool'], 'argon')
        self.assertEqual(argon[AGY.id]['quota']['windows'][0]['status'], 'no_data')
        self.assertEqual(argon[ULTRA.id]['quota']['pool'], 'gemini')
        self.assertEqual(argon[ULTRA.id]['launch']['method'], 'agyw')
        self.assertNotIn(ULTRA.agyw_profile, repr(route))
        self.assertNotIn('fixture@example.com', repr(route))

    def test_expired_non_grok_account_is_excluded(self):
        self.active('codex-auth', CODEX)
        model = combo('codex', 'gpt-6.2-sol', 'high', 'high')
        expired = self.route([model], [replace(CODEX, expires=date(2029, 12, 31))])
        self.assertIsNone(expired['primary'])
        self.assertIn(('R-subscription-expiry', 'subscription_expired'), {
            (item['rule'], item['fact']) for item in expired['excluded']
        })
        last_day = self.route([model], [replace(CODEX, expires=TODAY)])
        self.assertEqual(last_day['primary']['account'], CODEX.id)
        self.assertFalse(any(warning.startswith('grok_expiry_') for warning in last_day['warnings']))

    def test_paused_account_excluded_until_date(self):
        self.active('agy-auth', AGY)
        self.active('codex-auth', CODEX)
        models = [
            combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini'),
            combo('codex', 'gpt-6.2-sol', 'high', tier='medium'),
        ]
        deadline = date(2030, 1, 2)
        route = self.route(models, [AGY, CODEX, replace(ULTRA, paused_until=deadline)])
        self.assertEqual(route['primary']['account'], AGY.id)
        self.assertEqual(route['primary']['worker']['account'], CODEX.id)
        self.assertNotIn(ULTRA.id, {item['account'] for item in route['fallbacks']})
        exclusion, = [row for row in route['excluded'] if row['account'] == ULTRA.id]
        self.assertEqual((exclusion['rule'], exclusion['fact'], exclusion['paused_until']),
                         ('R-account-paused', 'account_paused', deadline.isoformat()))

    def test_paused_account_returns_on_date(self):
        self.active('agy-auth', AGY)
        account = replace(AGY, paused_until=TODAY)
        model = combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini')
        route = self.route([model], [account])
        self.assertEqual(route['primary']['account'], account.id)

        self.usage(account, 'gemini', 100, at='2030-01-01T11:29:00Z')
        exhausted = self.route([model], [account])
        self.assertIsNone(exhausted['primary'])
        exclusion, = [row for row in exhausted['excluded'] if row['account'] == account.id]
        self.assertEqual((exclusion['rule'], exclusion['fact']), ('R-pool-capacity', 'stale_exhausted'))

    def test_daily_prefers_default_and_cheaper_over_higher_tier(self):
        self.rules = replace(self.rules, daily_task_models={}, daily_task_defaults={})
        self.active('codex-auth', CODEX)
        self.active('agy-auth', ULTRA)
        models = [
            combo('codex', 'gpt-6.2-sol', 'max', 'high', cost=1),
            combo('codex', 'gpt-6.2-sol', 'high', 'high', cost=2),
            combo('codex', 'gpt-6.2-sol', 'medium', 'medium', cost=1.5),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini', cost=3),
            combo('antigravity', 'claude-sonnet-5-5', 'high', 'high', pool='claude-gpt', cost=0),
        ]
        route = self.route(models, [CODEX, ULTRA])
        self.assertEqual(route['primary']['model'], 'gemini-4-neon')
        self.assertEqual([item['effort'] for item in route['fallbacks'][:3]], ['max', 'medium', 'high'])
        self.assertEqual(route['fallbacks'][-1]['model'], 'claude-sonnet-5-5')
        models[2]['is_default'] = True
        route = self.route(models, [CODEX, ULTRA])
        self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gpt-6.2-sol', 'medium'))

    def test_tie_prefers_more_remaining_percent(self):
        from opena2a.router.capacity import TaskDelta

        self.active('agy-auth', AGY)
        self.usage(AGY, 'gemini', 5, period='5h')
        self.usage(AGY, 'gemini', 81)
        self.usage(ULTRA, 'gemini', 26, period='5h')
        self.usage(ULTRA, 'gemini', 25)
        self.usage(ULTRA, 'gemini', 85, period='monthly', at='2030-01-01T11:29:00Z')
        models = [combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini')]

        route = self.route(models, [AGY, ULTRA])
        self.assertEqual(route['primary']['account'], ULTRA.id)
        self.assertIsNone(route['primary']['quota']['tasks_remaining'])
        self.assertIsNone(route['fallbacks'][0]['quota']['tasks_remaining'])

        # Each pool can handle five tasks, but a different window limits it.
        pro_deltas = [TaskDelta('5h', 19), TaskDelta('weekly', 1)] * 3
        ultra_deltas = [TaskDelta('5h', 10), TaskDelta('weekly', 15)] * 3
        with patch.object(routing, 'load_task_deltas', side_effect=[pro_deltas, ultra_deltas]):
            route = self.route(models, [AGY, ULTRA])
        self.assertEqual(route['primary']['account'], AGY.id)
        self.assertEqual(route['primary']['quota']['limiting_period'], '5h')
        self.assertEqual(route['fallbacks'][0]['quota']['limiting_period'], 'weekly')

    def test_reserved_pool_ranks_last_in_group(self):
        config = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'accounts.toml'
        config.write_text(
            '[[account]]\nid = "<agy-a>"\nagent = "antigravity"\nplan = "ultra"\n'
            'reserved_pools = ["gemini"]\n',
            encoding='utf-8',
        )
        account, = load_accounts(config)
        self.rules = replace(self.rules, daily_task_models={}, daily_task_defaults={})
        self.active('agy-auth', account)
        self.usage(account, 'gemini', 50, period='5h')
        self.usage(account, 'gemini', 50)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini', cost=1),
            combo('antigravity', 'claude-opus-5-5', 'high', 'high', pool='claude-gpt', cost=2),
        ]
        route = self.route(models, [account])
        self.assertEqual(route['primary']['quota']['pool'], 'claude-gpt')
        self.assertNotIn('human_reserved_pool', reason_codes(route['primary']))
        self.assertEqual(route['fallbacks'][0]['quota']['pool'], 'gemini')
        self.assertIn('human_reserved_pool', reason_codes(route['fallbacks'][0]))
        self.assertNotIn('reserved_pools', repr(route))
        self.assertEqual(self.route(models[:1], [account])['primary']['quota']['pool'], 'gemini')

    def test_reserved_pool_ranks_after_usable_unreserved_even_with_samples(self):
        from opena2a.router.capacity import TaskDelta

        account = replace(ULTRA, reserved_pools=('gemini',))
        self.rules = replace(self.rules, daily_task_models={}, daily_task_defaults={})
        self.active('agy-auth', account)
        for period in ('5h', 'weekly'):
            self.usage(account, 'gemini', 50, period=period)
            self.usage(account, 'claude-gpt', 95, period=period)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'claude-opus-5-5', 'high', 'high', pool='claude-gpt'),
        ]
        points = [TaskDelta('5h', 10), TaskDelta('weekly', 10)] * 3
        cases = (
            ([], [('claude-gpt', None), ('gemini', 5)]),
            (points, [('gemini', 5), ('claude-gpt', 0.5)]),
        )
        for unreserved_samples, expected in cases:
            with self.subTest(unreserved_has_samples=bool(unreserved_samples)):
                with patch.object(routing, 'load_task_deltas', side_effect=[points, unreserved_samples]):
                    route = self.route(models, [account])
                candidates = [route['primary'], *route['fallbacks']]
                self.assertEqual([(c['quota']['pool'], c['quota']['tasks_remaining']) for c in candidates], expected)

    def test_stale_agy_identity_with_profile_uses_agyw(self):
        self.active('agy-auth', ULTRA, '2030-01-01T08:59:00Z')
        model = combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini')
        route = self.route([model], [ULTRA])
        self.assertEqual(route['primary']['launch']['method'], 'agyw')
        self.assertIn('active_account_stale:<agy-b>', route['warnings'])
        self.assertNotIn(ULTRA.agyw_profile, repr(route))
        self.active('agy-auth', ULTRA)
        self.assertEqual(self.route([model], [ULTRA])['primary']['launch']['method'], 'orca')

    def test_nearly_exhausted_sets_save_posture(self):
        self.active('codex-auth', CODEX)
        self.usage(CODEX, 'default', 98)
        route = self.route([combo('codex', 'gpt-6.2-sol', 'high', 'high')], [CODEX])
        self.assertEqual(route['primary']['quota']['quality'], 'nearly_exhausted')
        self.assertEqual(route['posture'], 'save')
        self.assertIn('save_quota', reason_codes(route['primary']))

    def test_stale_full_without_reset_ranks_nearly_exhausted(self):
        self.active('grok-switch', GROK)
        self.usage(GROK, 'default', 100, at='2030-01-01T11:29:00Z', reset=None)
        models = [combo('grok', 'grok-4.7-build-fast', 'high'), combo('cursor', 'grok-4.7-high', pool='cursor-models')]
        route = self.route(models, [GROK, CURSOR], role='worker')
        self.assertEqual(route['primary']['agent'], 'cursor')
        fallback = route['fallbacks'][0]
        self.assertEqual((fallback['agent'], fallback['quota']['quality']), ('grok', 'nearly_exhausted'))
        self.assertIsNone(fallback['quota']['tasks_remaining'])

    def test_unconfigured_plan_windows_warns(self):
        self.active('codex-auth', CODEX)
        models = [combo('codex', 'gpt-6.2-sol', 'high', 'high')]
        route = self.route(models, [replace(CODEX, plan='pro')])
        self.assertEqual(route['primary']['quota']['expected_periods'], [])
        self.assertIn('capacity_windows_unconfigured:<codex-a>', route['warnings'])
        route = self.route(models, [CODEX])
        self.assertNotIn('capacity_windows_unconfigured:<codex-a>', route['warnings'])

    def test_untracked_account_has_no_window_warning(self):
        route = self.route([combo('dsh', 'deepseek-flash')], [DSH], role='worker')
        self.assertEqual(route['primary']['account'], DSH.id)
        self.assertEqual(route['primary']['quota']['expected_periods'], [])
        self.assertNotIn(f'capacity_windows_unconfigured:{DSH.id}', route['warnings'])

    def test_capacity_group_precedes_role_priority(self):
        from opena2a.router.capacity import TaskDelta

        self.rules = replace(self.rules, daily_task_models={}, daily_task_defaults={})
        self.active('codex-auth', CODEX)
        self.active('agy-auth', ULTRA)
        self.usage(ULTRA, 'claude-gpt', 50)
        self.usage(ULTRA, 'claude-gpt', 50, period='5h')
        models = [
            combo('codex', 'gpt-6.2-sol', 'high', 'high'),
            combo('antigravity', 'claude-opus-5-5', 'high', 'high', pool='claude-gpt'),
        ]
        points = [TaskDelta(period, 10) for period in ('weekly', '5h')] * 3
        with patch.object(routing, 'load_task_deltas', side_effect=[[], points]):
            route = self.route(models, [CODEX, ULTRA])
        self.assertEqual(route['primary']['model'], 'claude-opus-5-5')

    def test_suborc_strong_model_triad_includes_ultra_agy_opus_only(self):
        self.active('codex-auth', CODEX)
        self.active('agy-auth', AGY)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini', cost=3.7),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini', status='discouraged', cost=6.4),
            combo('antigravity', 'claude-opus-5-5', 'high', 'medium', pool='claude-gpt', cost=3.5),
            combo('codex', 'gpt-6.3-astra', 'high', 'frontier', cost=2.1),
            combo('codex', 'gpt-6.3-astra', 'xhigh', 'frontier', cost=2.5),
        ]
        for task in ('design', 'review', 'research', 'frontier'):
            with self.subTest(task=task):
                route = self.route(models, [ULTRA, CODEX, AGY], task=task)
                shortlist = [route['primary'], *route['fallbacks']]
                shortlist_models = {(row['agent'], row['model'], row['effort'], row['account']) for row in shortlist}
                self.assertIn(('antigravity', 'claude-opus-5-5', 'high', ULTRA.id), shortlist_models)
                self.assertNotIn(('antigravity', 'claude-opus-5-5', 'high', AGY.id), shortlist_models)
                self.assertIn(('antigravity', 'claude-opus-5-5', 'high', AGY.id), {
                    (row['agent'], row['model'], row['effort'], row['account'])
                    for row in route['excluded'] if row['rule'] == 'R-plan-exclusions'
                })

    def test_capacity_order_does_not_flip_on_forecast_alone(self):
        self.rules = replace(self.rules, daily_task_defaults={})
        self.active('codex-auth', CODEX)
        self.active('agy-auth', AGY)
        self.usage(CODEX, 'default', 23)
        self.usage(AGY, 'gemini', 39)
        models = [
            combo('codex', 'gpt-6.2-sol', 'high', 'medium', cost=1, default=True),
            combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini'),
        ]
        routes = []
        for prediction in (Forecast('exhausts_before_reset'), Forecast('lasts_to_reset', unused_at_reset=40)):
            with patch.object(routing, 'forecast', return_value=prediction):
                routes.append(self.route(models, [CODEX, AGY]))
        first, second = [item['primary'] for item in routes]
        self.assertEqual(first['account'], second['account'])
        self.assertEqual(first['launch'], second['launch'])
        self.assertEqual(first['posture'], second['posture'])
        self.assertIn('prepare_fallback', reason_codes(first))
        self.assertIn('quota_may_expire_unused', reason_codes(second))
        self.assertEqual(first['worker']['agent'], 'codex')
        self.assertIn('paired_worker_shares_pool', reason_codes(first))
        self.assertIsNotNone(routes[0]['facts_as_of'])

    def test_stale_quota_does_not_claim_exhausted_or_push(self):
        self.active('codex-auth', CODEX)
        models = [combo('codex', 'gpt-6.2-sol', 'high', 'high')]
        old = '2030-01-01T11:29:00Z'
        cards = ResetCredits(CODEX.id, old, 3, ('2030-01-03T12:00:00Z',) * 3)
        self.usage(CODEX, 'default', 100, at=old, reset='2030-01-01T11:50:00Z', credits=[cards])
        route = self.route(models, [CODEX])
        window = route['primary']['quota']['windows'][0]
        self.assertEqual(window['status'], 'stale')
        self.assertEqual(window['flags'], ['stale', 'reset_passed'])
        self.assertEqual(route['posture'], 'normal')
        self.assertNotIn('exhausted', repr(route))
        self.usage(CODEX, 'default', 100)
        exhausted = self.route(models, [CODEX])
        self.assertIsNone(exhausted['primary'])
        self.assertIn('quota_exhausted', {item['fact'] for item in exhausted['excluded']})

    def test_stale_full_window_before_reset_is_exhausted(self):
        self.active('codex-auth', CODEX)
        model = combo('codex', 'gpt-6.2-sol', 'high', 'high')
        self.usage(CODEX, 'default', 100, at='2030-01-01T11:29:00Z')
        route = self.route([model], [CODEX])
        self.assertIsNone(route['primary'])
        self.assertIn('stale_exhausted', {item['fact'] for item in route['excluded']})

    def test_unknown_capacity_nearly_empty_ranks_last(self):
        self.active('grok-switch', GROK)
        models = [combo('grok', 'grok-4.7-build-fast', 'high'), combo('cursor', 'grok-4.7-high', pool='cursor-models')]
        for used, at, reset, first in (
            (95, NOW, RESET, 'grok'),
            (97, '2030-01-01T11:48:00Z', RESET, 'cursor'),
            (97, NOW, RESET, 'cursor'),
            (97, NOW, '2030-01-01T11:59:00Z', 'grok'),
        ):
            with self.subTest(used=used, at=at, reset=reset):
                with self.conn:
                    self.conn.execute('DELETE FROM quota_observations')
                self.usage(GROK, 'default', used, at=at, reset=reset)
                route = self.route(models, [GROK, CURSOR], role='worker')
                self.assertEqual(route['primary']['agent'], first)
                if first == 'cursor':
                    self.assertEqual(route['fallbacks'][0]['quota']['quality'], 'nearly_exhausted')
                    self.assertIsNone(route['fallbacks'][0]['quota']['tasks_remaining'])
                    self.assertIn('nearly_exhausted', reason_codes(route['fallbacks'][0]))

    def test_capacity_sorting_and_push_depend_on_independent_evidence(self):
        from opena2a.router.capacity import TaskDelta

        self.rules = replace(self.rules, daily_task_defaults={})
        self.active('codex-auth', CODEX)
        self.active('agy-auth', AGY)
        self.usage(CODEX, 'default', 50, reset='2030-01-01T13:30:00Z')
        self.usage(AGY, 'gemini', 20)
        self.usage(AGY, 'gemini', 20, period='5h')
        models = [
            combo('codex', 'gpt-6.2-sol', 'high', 'high', cost=5),
            combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini', cost=1),
        ]
        points = [TaskDelta('weekly', 10)] * 3
        with patch.object(routing, 'load_task_deltas', side_effect=[points, []]):
            route = self.route(models, [CODEX, AGY])
        self.assertEqual(route['primary']['account'], CODEX.id)
        self.assertEqual(route['posture'], 'push')
        self.assertIn('fast_review', reason_codes(route['primary']))

    def test_unused_tasks_uses_same_account_pool_period_median(self):
        from opena2a.router.capacity import TaskDelta
        self.active('agy-auth', AGY)
        self.usage(AGY, 'gemini', 70)
        self.usage(AGY, 'gemini', 80, period='5h')
        models = [combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini')]
        deltas = [TaskDelta('weekly', 6), TaskDelta('5h', 9)] * 3
        with (patch.object(routing, 'load_task_deltas', return_value=deltas),
              patch.object(routing, 'forecast', return_value=Forecast('lasts_to_reset', unused_at_reset=18))):
            windows = self.route(models, [AGY])['primary']['quota']['windows']
        self.assertEqual({w['period']: w['unused_tasks_at_reset'] for w in windows}, {'weekly': 3, '5h': 2})

    def test_unused_tasks_is_unknown_without_comparable_fresh_evidence(self):
        from opena2a.router.capacity import TaskDelta
        self.active('codex-auth', CODEX)
        models = [combo('codex', 'gpt-6.2-sol', 'high', 'high')]
        fresh = Forecast('lasts_to_reset', unused_at_reset=18)
        samples = [TaskDelta('weekly', 6)] * 3
        for observed, reset, deltas, prediction in (
            (NOW, RESET, samples[:2], fresh),
            (NOW, RESET, [TaskDelta('weekly', 6, 'concurrent')] * 3, fresh),
            ('2030-01-01T11:29:00Z', RESET, samples, fresh),
            (NOW, NOW, samples, fresh),
            (NOW, RESET, samples, Forecast('insufficient')),
        ):
            with self.subTest(observed=observed, reset=reset, deltas=deltas, prediction=prediction):
                with self.conn:
                    self.conn.execute('DELETE FROM quota_observations')
                self.usage(CODEX, 'default', 52, at=observed, reset=reset)
                with (patch.object(routing, 'load_task_deltas', return_value=deltas),
                      patch.object(routing, 'forecast', return_value=prediction)):
                    window = self.route(models, [CODEX])['primary']['quota']['windows'][0]
                self.assertIsNone(window['unused_tasks_at_reset'])

    def test_unused_tasks_does_not_change_posture_or_order(self):
        from opena2a.router.capacity import TaskDelta
        self.active('codex-auth', CODEX)
        self.usage(CODEX, 'default', 50, reset='2030-01-01T13:30:00Z')
        models = [combo('codex', 'gpt-6.2-sol', 'high', 'high'),
                  combo('codex', 'gpt-6.2-sol', 'medium', 'high')]
        routes = []
        with patch.object(routing, 'load_task_deltas', return_value=[TaskDelta('weekly', 7)] * 3):
            for points in (0, 28):
                with patch.object(routing, 'forecast', return_value=Forecast('lasts_to_reset', unused_at_reset=points)):
                    routes.append(self.route(models, [CODEX]))
        self.assertEqual(routes[0]['primary']['quota']['windows'][0]['unused_tasks_at_reset'], 0)
        self.assertEqual([r['posture'] for r in routes], ['push', 'push'])
        self.assertEqual(routes[0]['primary']['effort'], routes[1]['primary']['effort'])

    def test_runtime_auth_alert_does_not_hard_filter_recommendation(self):
        from opena2a.daemon.events import DetectionRules, detect_events
        from opena2a.daemon.orca import RuntimeSnapshot, Session
        self.active('codex-auth', CODEX)
        models = [combo('codex', 'gpt-6.2-sol', 'high', 'high')]
        baseline = self.route(models, [CODEX])['primary']
        key = 'e' * 64
        snapshot = RuntimeSnapshot('active', True, key, (
            Session(key, 'codex', scope=key, markers=('authentication_failed',), screen_known=True),
        ))
        self.assertEqual(detect_events(self.conn, snapshot, (), now=NOW, rules=DetectionRules())[0].code,
                         'authentication_failed')
        self.assertEqual(self.route(models, [CODEX])['primary'], baseline)

    def test_worker_ranks_earliest_primary_window_reset_first(self):
        codex_plus = replace(CODEX, plan='plus')
        self.active('codex-auth', codex_plus)
        self.active('grok-switch', GROK)
        # Codex has an earlier 5h reset, but Grok's primary (weekly) window resets sooner.
        self.usage(codex_plus, 'default', 20, period='5h', reset='2030-01-01T15:00:00Z')
        self.usage(codex_plus, 'default', 55, period='weekly', reset='2030-01-03T00:00:00Z')
        self.usage(GROK, 'default', 12, period='weekly', reset='2030-01-02T00:00:00Z')
        self.usage(CURSOR, 'cursor-models', 20, period='monthly', reset='2030-01-20T00:00:00Z')
        models = [
            combo('codex', 'gpt-6.2-sol', 'high', 'medium'),
            combo('grok', 'grok-4.7-build-fast', 'high'),
            combo('cursor', 'grok-4.7-high', pool='cursor-models'),
            combo('dsh', 'deepseek-flash'),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('codex', 'gpt-6.3-astra', 'high', 'high'),
        ]
        accounts = [codex_plus, GROK, CURSOR, DSH]
        route = self.route(models, accounts, role='worker', task='implement')
        shortlist = [route['primary'], *route['fallbacks']]
        self.assertEqual([item['agent'] for item in shortlist], ['grok', 'codex', 'cursor', 'dsh'])

        # Capacity-limited worker still drops behind quota-sufficient workers despite earlier reset.
        self.usage(GROK, 'default', 98, period='weekly', reset='2030-01-02T00:00:00Z')
        limited = self.route(models, accounts, role='worker', task='implement')
        self.assertEqual(
            [item['agent'] for item in (limited['primary'], *limited['fallbacks'])],
            ['codex', 'cursor', 'dsh', 'grok'],
        )

        # Suborc ordering is unchanged even when Codex resets earlier than Antigravity.
        self.active('agy-auth', ULTRA)
        self.usage(ULTRA, 'gemini', 20, period='5h', reset='2030-01-01T17:00:00Z')
        self.usage(ULTRA, 'gemini', 25, period='weekly', reset='2030-01-05T00:00:00Z')
        suborc = self.route(models, [ULTRA, codex_plus], role='suborc', task='design')
        self.assertEqual(suborc['primary']['agent'], 'antigravity')

    def test_security_overlay_model_whitelist_restricts_carbon_and_all_routes_skips_unnormalizable_3d(self):
        from opena2a.router.rules import ModelSelector
        from opena2a.strategy import evaluate_all_routes

        self.active('agy-auth', ULTRA)
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini', cost=3.7),
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',), cost=2.0),
            combo('codex', 'gpt-6.3-astra', 'high', 'frontier', cost=2.1),
        ]
        # 1. Explicit security overlay models=["antigravity/gemini-4-neon/high"] must restrict Carbon/high.
        restricted = replace(
            self.rules,
            domains={
                **self.rules.domains,
                'security': replace(
                    self.rules.domains['security'],
                    models=(ModelSelector('antigravity', 'gemini-4-neon', 'high'),),
                ),
            },
        )
        self.rules = restricted
        route = self.route(models, [ULTRA], role='suborc', task='design', difficulty='hard', domain='security')
        self.assertEqual(route['primary']['model'], 'gemini-4-neon')
        self.assertNotIn('gemini-4-carbon', [row['model'] for row in route['fallbacks']])

        # 2. evaluate_all_routes skips legacy 3d+security alias when super_tasks omits 'design'.
        no_design_super = replace(
            self.rules,
            super_tasks=frozenset({'review', 'investigation'}),
            super_task_models={k: v for k, v in self.rules.super_task_models.items() if k in ('review', 'investigation')},
        )
        with patch('opena2a.strategy.recommend', return_value={'primary': None, 'fallbacks': [], 'excluded': []}):
            evaluated = list(evaluate_all_routes(self.conn, no_design_super, None, [ULTRA], models, NOW, TODAY))
        self.assertTrue(evaluated)
        self.assertNotIn(('suborc', '3d', 'security'), [(req.role, req.task_kind, req.specialty) for req, _ in evaluated])

    def test_worker_difficulty_defaults_rank_grok_for_standard_and_codex_sol_for_hard(self):
        from opena2a.router.rules import ModelSelector

        codex_plus = Account('<codex-plus>', 'codex', 'plus', None, None, True)
        grok = Account('<grok-a>', 'grok', 'supergrokpro', None, None, True)
        self.active('codex-auth', codex_plus)
        self.active('grok-switch', grok)
        # Codex resets EARLIER than Grok; standard must still pick Grok and hard must pick Codex Sol.
        self.usage(codex_plus, 'default', 20, period='5h', reset='2030-01-01T15:00:00Z')
        self.usage(codex_plus, 'default', 20, period='weekly', reset='2030-01-02T00:00:00Z')
        self.usage(grok, 'default', 20, period='weekly', reset='2030-01-06T00:00:00Z')
        models = [
            combo('codex', 'gpt-6.2-sol', 'high', 'medium', cost=1.0),
            combo('grok', 'grok-4.7-build-fast', 'high', 'low', cost=0.8),
        ]
        self.rules = replace(
            self.rules,
            worker_difficulty_models={
                'standard': (ModelSelector('grok', 'grok-4.7-build-fast', 'high'), ModelSelector('codex', 'gpt-6.2-sol', 'high')),
                'hard': (ModelSelector('codex', 'gpt-6.2-sol', 'high'), ModelSelector('grok', 'grok-4.7-build-fast', 'high')),
            },
            worker_difficulty_defaults={
                'standard': (ModelSelector('grok', 'grok-4.7-build-fast', 'high'),),
                'hard': (ModelSelector('codex', 'gpt-6.2-sol', 'high'),),
            },
        )
        std = self.route(models, [codex_plus, grok], role='worker', task='implement', difficulty='standard')
        hard = self.route(models, [codex_plus, grok], role='worker', task='implement', difficulty='hard')
        self.assertEqual((std['primary']['agent'], std['primary']['model']), ('grok', 'grok-4.7-build-fast'))
        self.assertEqual((hard['primary']['agent'], hard['primary']['model']), ('codex', 'gpt-6.2-sol'))

    def test_opencode_precedes_antigravity_and_expires_independently(self):
        from opena2a.router.rules import ModelSelector

        self.active('agy-auth', ULTRA)
        self.usage(ULTRA, 'gemini', 10, period='5h', reset='2030-01-01T15:00:00Z')
        self.usage(ULTRA, 'gemini', 10, period='weekly', reset='2030-01-06T00:00:00Z')
        oc = Account('<opencode-agy-ultra>', 'opencode', 'ultra', None, date(2030, 1, 2), False)
        models = [
            {**combo('opencode', 'gemini-4-neon', 'high', 'frontier', pool='gemini'),
             'cli_model_id': 'google-ai-plan/gemini-4-neon#high'},
            combo('antigravity', 'gemini-4-neon', 'high', 'frontier', pool='gemini'),
            {**combo('opencode', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
             'cli_model_id': 'google-ai-plan/gemini-4-carbon#high'},
            combo('antigravity', 'gemini-4-carbon', 'high', 'frontier', pool='gemini', specialty=('security',)),
        ]
        self.rules = replace(
            self.rules,
            daily_models=(ModelSelector('opencode', 'gemini-4-neon', None), *self.rules.daily_models),
            daily_task_models={
                **self.rules.daily_task_models,
                'design': (ModelSelector('opencode', 'gemini-4-neon', 'high'),
                           ModelSelector('antigravity', 'gemini-4-neon', 'high')),
            },
            daily_task_defaults={
                **self.rules.daily_task_defaults,
                'design': (ModelSelector('opencode', 'gemini-4-neon', 'high'),
                           ModelSelector('antigravity', 'gemini-4-neon', 'high')),
            },
            super_models=(ModelSelector('opencode', 'gemini-4-carbon', None), *self.rules.super_models),
            specialty_models=(ModelSelector('opencode', 'gemini-4-carbon', None), *self.rules.specialty_models),
            super_task_models={
                **self.rules.super_task_models,
                'design': (ModelSelector('opencode', 'gemini-4-carbon', 'high'),
                           ModelSelector('antigravity', 'gemini-4-carbon', 'high')),
            },
        )
        std = self.route(models, [ULTRA, oc], role='suborc', task='design')
        self.assertEqual((std['primary']['agent'], std['primary']['cli_model_id']),
                         ('opencode', 'google-ai-plan/gemini-4-neon#high'))
        self.assertEqual(std['primary']['launch']['method'], 'orca')
        self.assertNotIn('--effort', std['primary']['launch']['steps'][0])
        sec = self.route(models, [ULTRA, oc], role='suborc', task='design', difficulty='hard', domain='security')
        self.assertEqual((sec['primary']['agent'], sec['primary']['model']), ('opencode', 'gemini-4-carbon'))
        expired = replace(oc, expires=date(2029, 12, 31))
        fell_back = self.route(models, [ULTRA, expired], role='suborc', task='design')
        self.assertEqual(fell_back['primary']['agent'], 'antigravity')
        self.assertIn(('gemini-4-neon', 'high', 'subscription_expired'),
                      {(row['model'], row['effort'], row['fact']) for row in fell_back['excluded']})

    def test_domain_exclude_vendors_filters_anthropic_across_rootorc_and_suborc(self):
        from opena2a.router.rules import DomainOverlay

        self.active('agy-auth', ULTRA)
        self.active('codex-auth', CODEX)
        self.usage(ULTRA, 'gemini', 10, period='5h', reset='2030-01-01T15:00:00Z')
        self.usage(ULTRA, 'gemini', 10, period='weekly', reset='2030-01-06T00:00:00Z')
        self.usage(ULTRA, 'claude-gpt', 10, period='5h', reset='2030-01-01T15:00:00Z')
        self.usage(ULTRA, 'claude-gpt', 10, period='weekly', reset='2030-01-06T00:00:00Z')
        self.usage(CLAUDE, 'default', 10, period='5h', reset='2030-01-01T15:00:00Z')
        self.usage(CLAUDE, 'default', 10, period='weekly', reset='2030-01-06T00:00:00Z')
        self.usage(CODEX, 'default', 10, period='weekly', reset='2030-01-06T00:00:00Z')
        models = [
            combo('claude', 'opus', 'high', 'frontier', pool='default', cost=2.2),
            combo('antigravity', 'claude-opus-5-5', 'high', 'medium', pool='claude-gpt', cost=4.17),
            combo('antigravity', 'gemini-4-neon', 'xhigh', 'frontier', pool='gemini', status='discouraged', cost=7.52),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini', cost=4.39),
            combo('codex', 'gpt-6.3-astra', 'high', 'high', pool='default', cost=2.39),
        ]
        self.rules = replace(
            self.rules,
            domains={
                **self.rules.domains,
                'biomed': DomainOverlay('biomed', ('standard', 'hard'), description='No Claude',
                                        exclude_vendors=('anthropic',)),
            },
        )
        for role, difficulty in (('rootorc', 'standard'), ('suborc', 'standard'), ('suborc', 'hard')):
            with self.subTest(role=role, difficulty=difficulty):
                route = self.route(models, [CLAUDE, ULTRA, CODEX], role=role, task='design',
                                   difficulty=difficulty, domain='biomed')
                shortlist = [route['primary'], *route['fallbacks']]
                self.assertTrue(shortlist)
                self.assertFalse(any(row['agent'] == 'claude' or 'claude' in row['model'] for row in shortlist))
                self.assertIn(('opus', 'high', 'R-specialty', 'domain_vendor_excluded'), {
                    (row['model'], row['effort'], row['rule'], row['fact']) for row in route['excluded']
                })
                self.assertIn(('claude-opus-5-5', 'high', 'R-specialty', 'domain_vendor_excluded'), {
                    (row['model'], row['effort'], row['rule'], row['fact']) for row in route['excluded']
                })
