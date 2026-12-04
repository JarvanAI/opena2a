from pathlib import Path
import runpy
import unittest

SKILL = Path(__file__).resolve().parents[1] / 'skills' / 'strategy-review'


def model(name):
    return {'agent': 'claude', 'model': name, 'effort': 'high', 'account': '<fixture-pro>'}


class StrategyReviewSkillTests(unittest.TestCase):
    def test_review_groups_identical_shortlists_and_keeps_evidence_below_table(self):
        render = runpy.run_path(str(SKILL / 'scripts' / 'render_review.py'))['render']
        old = {'primary': model('fable'), 'fallbacks': []}
        new = {'primary': model('opus'),
               'fallbacks': [model('sonnet'), model('haiku'), model('third'), model('fourth')]}
        route = {'role': 'suborc', 'specialty': 'security'}
        rows = [dict(route, task_kind=task, rules=['R-rootorc-chain'], **new) for task in ('frontier', 'research')]
        comparisons = [
            dict(route, task_kind=row['task_kind'], before=old, after=new, confirm_rules=['R-rootorc-chain'])
            for row in rows
        ]
        data = {
            'routes': rows,
            'rule_metadata': {'R-rootorc-chain': {'basis': 'Human 2030-01-01', 'confirm_with_human': True}},
            'expectations': {'configured': True, 'results': [
                {'id': 'fixture-review', 'origin': 'Human 2030-01-01', 'status': 'fail', 'routes': [rows[0]]},
            ]},
        }
        output = render(data, {'comparisons': comparisons})
        table, evidence = output.split('**规则依据与核对**')
        self.assertEqual(len([line for line in table.splitlines() if line.startswith('|')]), 3)
        self.assertIn('suborc [frontier, research] +security', table)
        self.assertIn('claude opus high @<fixture-pro>', table)
        self.assertIn('claude third high @<fixture-pro>', table)
        for marker in ('fourth', 'R-rootorc-chain', '受保护', 'fixture-review'):
            self.assertNotIn(marker, table)
        for marker in ('R-rootorc-chain', '受保护', '需要 Human 核对', 'fixture-review', 'a2aops'):
            self.assertIn(marker, evidence)

    def test_skill_reads_only_matching_review_cache_and_requires_review_settings_approval(self):
        readme = (SKILL / 'SKILL.md').read_text(encoding='utf-8')
        review, edit = readme.split('## 改RSI')
        self.assertIn('strategy review --cached --json', review)
        self.assertIn('findings', review)
        self.assertIn('review_not_found', review)
        self.assertIn('[llm_review]', edit)
        self.assertIn('Human', edit)

    def test_review_omits_a2aops_gap_when_configured_and_renders_advisory_dispatch(self):
        render = runpy.run_path(str(SKILL / 'scripts' / 'render_review.py'))['render']
        row = {'role': 'worker', 'task_kind': 'implement', 'specialty': None, 'rules': ['R-rootorc-chain'],
               'primary': model('opus'), 'fallbacks': []}
        data = {
            'routes': [row],
            'a2aops_model': 'codex/gpt-5.4/high',
            'rule_metadata': {
                'R-rootorc-chain': {'basis': 'Human 2030-01-01', 'confirm_with_human': True},
                'R-a2aops-route': {'basis': 'Human 2030-01-01', 'confirm_with_human': False},
            },
            'backup_coverage': [{'agent': 'claude', 'model': 'opus', 'primary': True, 'backup_configured': True}],
            'expectations': {'configured': True, 'results': [
                {'id': 'dispatch-recorded', 'kind': 'dispatch_recorded', 'status': 'warn',
                 'advisory': True, 'unrecorded': 3},
            ]},
        }
        output = render(data)
        self.assertIn('当前快照没有违反项。', output)
        self.assertIn('未记录派活 3 次（不阻塞基线确认）', output)
        self.assertNotIn('a2aops 尚缺少可核对的路由规则', output)
        self.assertIn('当前快照没有规则缺口。', output)
