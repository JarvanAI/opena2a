from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch

from opena2a import server
from opena2a.catalog.aa import save_snapshot as save_aa_snapshot
from opena2a.catalog.inventory import collect
from opena2a.quota.collect import _save_run
from opena2a.quota.model import ParseResult
from opena2a.router.rules import RULES_PATH, load_route_rules
from opena2a.store import open_db
from opena2a.strategy import audit, compare, confirm, save_snapshot, snapshot
from opena2a.strategy_config import load_expectations
from opena2a.strategy_view import strategy_view

DATA = Path(__file__).resolve().parents[1] / 'opena2a' / 'data'


class StrategyDashboardTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.config = root / 'data', root / 'config'
        self.config.mkdir()
        self.folder = self.root / 'strategy'
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(self.config), 'OPENA2A_DATA_DIR': str(self.root),
        }))
        self.expectations = self.config / 'strategy-expectations.toml'
        self.expectations.write_bytes((DATA / 'strategy-expectations.example.toml').read_bytes())
        self.expectations.chmod(0o600)
        self.accounts('<fixture-old>')
        with closing(open_db()) as conn:
            collect(conn, agents=['claude'], now='2030-01-01T12:00:00Z')

    def accounts(self, account):
        path = self.config / 'accounts.toml'
        path.write_text(f'[[account]]\nid = "{account}"\nagent = "claude"\nplan = "pro"\n', encoding='utf-8')
        (self.config / 'account-labels.toml').write_text(
            f'[labels]\n"{account}" = "Fixture Private Display"\n', encoding='utf-8',
        )

    def app(self, *, demo=False):
        httpd = self.enterContext(server.create_server(
            {}, port=0, serve_host='web.example.ts.net', snapshot={'demo': True} if demo else None,
        ))
        worker = threading.Thread(target=httpd.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(httpd.shutdown)
        client = HTTPConnection('127.0.0.1', httpd.server_port, timeout=3)
        self.addCleanup(client.close)

        def request(path, method='GET', headers=None, body=None):
            client.request(method, path, body=body, headers=headers or {})
            response = client.getresponse()
            return response.status, dict(response.getheaders()), response.read()

        return request

    def test_strategy_uses_latest_effective_snapshot_and_confirmed_diff_without_writes(self):
        approved = snapshot(self.folder, 'approved')
        confirm(self.folder, approved)
        self.accounts('<fixture-current>')
        latest = snapshot(self.folder, 'effective')
        snapshot(self.folder, 'preview', expectations_path=self.expectations)
        request = self.app()
        with (patch('opena2a.strategy.audit', side_effect=AssertionError('strategy view audited cache')),
              patch('opena2a.strategy.save_snapshot', side_effect=AssertionError('strategy view wrote snapshot'))):
            code, _, body = request('/api/strategy')
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertEqual((data['snapshot'], data['confirmed'], data['comparison']['baseline']),
                         (latest, approved, 'confirmed'))
        self.assertEqual(data['comparison']['human_review_count'], 8)
        roles_in_order = [row['role'] for row in data['routes']]
        self.assertLess(max(i for i, r in enumerate(roles_in_order) if r == 'suborc'),
                        min(i for i, r in enumerate(roles_in_order) if r == 'worker'))
        route = next(row for row in data['routes'] if row['role'] == 'rootorc')
        self.assertEqual(route['primary']['account'], '<fixture-current>')
        self.assertIn({'id': 'R-rootorc-chain', 'basis': 'Reference policy', 'confirm_with_human': True},
                      route['rules'])
        self.assertIn('R-rootorc-chain', data['rule_catalog'])
        self.assertTrue(data['rule_catalog']['R-rootorc-chain']['premise'])
        self.assertEqual(data['expectations']['violations'], 0)
        chain_exp = next(row for row in data['expectations']['results'] if row['id'] == 'rootorc-chain-order')
        self.assertEqual(chain_exp['kind'], 'chain')
        self.assertIn('antigravity/gemini-4-neon/high', chain_exp['models'])
        self.assertTrue(chain_exp['summary'])
        self.assertEqual(data['gaps'], [])
        self.assertEqual(len(data['backup_coverage']), 5)
        self.assertNotIn('Fixture Private Display', body.decode())
        self.assertNotIn('rules_digest', body.decode())
        for path in ('/strategy', '/strategy.css', '/strategy.js', '/api/strategy'):
            status, headers, _ = request(path)
            self.assertEqual(status, 200)
            self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertEqual(request(path, headers={'Host': 'foreign.example'})[0], 421)
            self.assertEqual(request(path, headers={'Host': 'web.example.ts.net'})[0], 200)
        for method in ('POST', 'HEAD', 'PUT', 'OPTIONS'):
            status, headers, _ = request('/api/strategy', method)
            self.assertEqual((status, headers['Allow']), (405, 'GET'))
        for path in ('/', '/quota', '/strategy'):
            self.assertIn(b'href="/strategy"', request(path)[2])

    def test_legacy_rules_and_snapshots_report_missing_a2aops_route(self):
        legacy = self.config / 'legacy-rules.toml'
        legacy.write_text(re.sub(
            r'(?ms)^\[(?:a2aops|rules\.R-a2aops-route)\]\n.*?(?=^\[|\Z)', '',
            RULES_PATH.read_text(encoding='utf-8').replace('version = 9', 'version = 8', 1),
        ), encoding='utf-8')
        self.assertIsNone(load_route_rules(legacy).a2aops_model)
        with patch('opena2a.strategy.RULES_PATH', legacy):
            data = audit()
        self.assertNotIn('R-a2aops-route', data['rule_metadata'])
        data.pop('a2aops_model', None)
        save_snapshot(self.folder, 'legacy', data)
        self.assertEqual(strategy_view(self.folder)['gaps'], [{'role': 'a2aops', 'reason': 'no_route_rule'}])

    def test_example_expectations_match_design_and_review_rules(self):
        rules = load_route_rules()
        expectations, _ = load_expectations(rules, self.expectations)
        allowed = {item.task: set(item.models) for item in expectations
                   if item.role == 'suborc' and item.kind == 'allow_only'}
        for task in ('design', 'review'):
            self.assertEqual(allowed[task], set(rules.daily_task_models[task]))

    def test_demo_strategy_is_offline_and_live_empty_state_is_read_only(self):
        request = self.app(demo=True)
        with patch('opena2a.server._read_strategy', side_effect=AssertionError('demo read private state')):
            status, _, body = request('/api/strategy')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {'demo': True, 'snapshot': None, 'routes': []})
        live = self.app()
        self.assertIsNone(json.loads(live('/api/strategy')[2])['snapshot'])
        self.assertFalse(self.folder.exists())

    def test_strategy_accepts_an_empty_specialty_model_pool(self):
        now = '2030-01-01T12:00:00Z'
        account = '<agy-fixture>'
        with (self.config / 'accounts.toml').open('a', encoding='utf-8') as handle:
            handle.write(f'\n[[account]]\nid = "{account}"\nagent = "antigravity"\nplan = "ultra"\n')
        with closing(open_db()) as conn:
            collect(conn, agents=['antigravity'], now=now, runner=lambda _: 'gemini-4-neon-high\tFixture')
            save_aa_snapshot(conn, 5, [{
                'slug': 'gemini-4-neon-high', 'name': 'gemini-4-neon',
                'evaluations': {'artificial_analysis_intelligence_index': 59},
            }], now)
            _save_run(conn, 'agy-auth', now, ParseResult(active={'antigravity': account}), None)
        before = save_snapshot(self.folder, 'baseline', audit(at=now))
        proposal = self.root.parent / 'rules.toml'
        proposal.write_text(RULES_PATH.read_text(encoding='utf-8').replace(
            'specialty_models = ["antigravity/gemini-4-carbon"]', 'specialty_models = []',
        ).replace(', "antigravity/gemini-4-carbon/high"', ''
        ).replace(
            'design = ["antigravity/gemini-4-neon/xhigh", "antigravity/gemini-4-neon/high"]',
            'design = ["antigravity/gemini-4-neon/high"]',
        ), encoding='utf-8')
        self.assertEqual(load_route_rules(proposal).specialty_models, ())
        self.expectations.write_text(self.expectations.read_text(encoding='utf-8').replace(
            'id = "design-hard-neon"\nkind = "prefer_when_present"\nrole = "suborc"\ntask = "design"\ndifficulty = "hard"\nmodel = "antigravity/gemini-4-neon/xhigh"',
            'id = "design-hard-neon"\nkind = "prefer_when_present"\nrole = "suborc"\ntask = "design"\ndifficulty = "hard"\nmodel = "antigravity/gemini-4-neon/high"\nrequire_default = true',
        ), encoding='utf-8')
        with patch('opena2a.strategy.RULES_PATH', proposal):
            current = audit(at=now)
        self.assertEqual(current['expectations']['violations'], 0)
        after = save_snapshot(self.folder, 'empty-specialty', current)
        delta = compare(self.folder / before, self.folder / after)
        view = strategy_view(self.folder)
        self.assertEqual(view['snapshot'], after)
        self.assertEqual(view['comparison']['from'], before)
        for inputs in (current['routes'], delta['comparisons'], view['routes']):
            hard_design = [row for row in inputs if row['role'] == 'suborc' and row['task_kind'] == 'design'
                           and row.get('difficulty') == 'hard' and row.get('domain') in (None, 'security')]
            self.assertEqual({row['domain'] for row in hard_design}, {None, 'security'})
            for row in hard_design:
                route = row.get('after', row)
                self.assertIsNotNone(route['primary'])
                self.assertEqual((route['primary']['model'], route['primary']['effort']), ('gemini-4-neon', 'high'))

    def test_legacy_v13_snapshot_comparison_and_expectations_compatibility(self):
        from opena2a.strategy_review_diff import build_diff

        legacy_snapshot = {
            'version': 2,
            'captured_at': '2030-01-01T10:00:00Z',
            'rules_version': 13,
            'rules_digest': '0' * 64,
            'expectations_digest': '0' * 64,
            'a2aops_model': 'dsh/deepseek-flash',
            'preview': False,
            'expectations': {'configured': True, 'violations': 0, 'results': []},
            'rule_metadata': {
                'R-rootorc-chain': {'basis': 'Human 2026-12-01', 'confirm_with_human': True},
                'R-daily-medium': {'basis': 'Human 2026-12-02', 'confirm_with_human': True},
                'R-super-pool': {'basis': 'Human 2026-12-02', 'confirm_with_human': True},
                'R-a2aops-route': {'basis': 'Human 2026-11-24', 'confirm_with_human': False},
            },
            'backup_coverage': [],
            'routes': [
                {'role': 'rootorc', 'task_kind': task, 'specialty': None,
                 'primary': {'agent': 'claude', 'account': '<fixture-old>', 'model': 'opus', 'effort': 'high'},
                 'fallbacks': [], 'primary_reasons': [], 'excluded': [], 'rules': ['R-rootorc-chain']}
                for task in ('design', 'review', 'investigation', 'frontier', 'research', '3d')
            ] + [
                {'role': 'worker', 'task_kind': 'implement', 'specialty': None,
                 'primary': None, 'fallbacks': [], 'primary_reasons': [], 'excluded': [], 'rules': ['R-worker-order']},
                {'role': 'suborc', 'task_kind': 'design', 'specialty': None,
                 'primary': None, 'fallbacks': [], 'primary_reasons': [], 'excluded': [], 'rules': ['R-daily-medium']},
                {'role': 'suborc', 'task_kind': 'frontier', 'specialty': None,
                 'primary': None, 'fallbacks': [], 'primary_reasons': [], 'excluded': [], 'rules': ['R-super-pool']},
                {'role': 'suborc', 'task_kind': 'research', 'specialty': None,
                 'primary': None, 'fallbacks': [], 'primary_reasons': [], 'excluded': [], 'rules': ['R-super-pool']},
                {'role': 'suborc', 'task_kind': '3d', 'specialty': None,
                 'primary': None, 'fallbacks': [], 'primary_reasons': [], 'excluded': [], 'rules': ['R-super-pool']},
                {'role': 'suborc', 'task_kind': 'frontier', 'specialty': 'security',
                 'primary': None, 'fallbacks': [], 'primary_reasons': [], 'excluded': [], 'rules': ['R-super-pool', 'R-specialty']},
            ],
        }
        old_name = save_snapshot(self.folder, 'legacy-v13', legacy_snapshot)
        # Legacy v13 private expectations file (frontier / research / 3d / specialty=security / design without difficulty)
        legacy_exp = self.root.parent / 'legacy-expectations.toml'
        legacy_exp.write_text("""version = 1
[[expectation]]
id = "legacy-design"
kind = "allow_only"
role = "suborc"
task = "design"
models = ["codex/gpt-6.3-astra/high", "antigravity/gemini-4-neon/high", "antigravity/claude-opus-5-5/high", "claude/opus/high"]
origin = "Human 2030-01-01"
summary = "Legacy design expectation without difficulty"

[[expectation]]
id = "legacy-frontier"
kind = "prefer_when_present"
role = "suborc"
task = "frontier"
model = "antigravity/gemini-4-neon/xhigh"
origin = "Human 2030-01-01"
summary = "Legacy frontier expectation"

[[expectation]]
id = "legacy-research"
kind = "prefer_when_present"
role = "suborc"
task = "research"
model = "antigravity/gemini-4-neon/xhigh"
origin = "Human 2030-01-01"
summary = "Legacy research expectation"

[[expectation]]
id = "legacy-3d"
kind = "exclude"
role = "suborc"
task = "3d"
model = "antigravity/gemini-4-neon/xhigh"
origin = "Human 2030-01-01"
summary = "Legacy 3d expectation"

[[expectation]]
id = "legacy-3d-security"
kind = "prefer_when_present"
role = "suborc"
task = "3d"
specialty = "security"
model = "antigravity/gemini-4-carbon/high"
origin = "Human 2030-01-01"
summary = "Legacy 3d + security dual-field expectation"

[[expectation]]
id = "legacy-3d-security-no-xhigh"
kind = "exclude"
role = "suborc"
task = "3d"
specialty = "security"
model = "antigravity/gemini-4-neon/xhigh"
origin = "Human 2030-01-01"
summary = "Legacy 3d + security still excludes Neon xhigh"

[[expectation]]
id = "legacy-security"
kind = "prefer_when_present"
role = "suborc"
specialty = "security"
model = "antigravity/gemini-4-carbon/high"
origin = "Human 2030-01-01"
summary = "Legacy security specialty expectation"
""", encoding='utf-8')
        legacy_exp.chmod(0o600)
        rules = load_route_rules()
        parsed, _ = load_expectations(rules, legacy_exp)
        by_id = {item.id: item for item in parsed}
        self.assertEqual((by_id['legacy-design'].task, by_id['legacy-design'].difficulty), ('design', 'standard'))
        self.assertEqual((by_id['legacy-frontier'].task, by_id['legacy-frontier'].difficulty), ('design', 'hard'))
        self.assertEqual((by_id['legacy-research'].task, by_id['legacy-research'].difficulty), ('design', 'hard'))
        self.assertEqual((by_id['legacy-3d'].task, by_id['legacy-3d'].difficulty, by_id['legacy-3d'].domain),
                         ('design', 'hard', '3d'))
        self.assertEqual(
            (by_id['legacy-3d-security'].task, by_id['legacy-3d-security'].difficulty,
             by_id['legacy-3d-security'].domain, by_id['legacy-3d-security'].specialty),
            ('design', 'hard', '3d', 'security'),
        )
        self.assertEqual((by_id['legacy-security'].difficulty, by_id['legacy-security'].domain), ('hard', 'security'))

        for bad_snippet in (
            'task = "frontier"\ndifficulty = "standard"\n',
            'task = "3d"\ndifficulty = "standard"\n',
            'task = "3d"\ndomain = "security"\n',
            'task = "design"\ndomain = "3d"\nspecialty = "security"\n',
        ):
            bad_exp = self.root.parent / 'bad-expectations.toml'
            bad_exp.write_text(
                'version = 1\n[[expectation]]\nid = "bad"\nkind = "exclude"\nrole = "suborc"\n'
                + bad_snippet
                + 'model = "antigravity/gemini-4-neon/xhigh"\norigin = "Human 2030-01-01"\nsummary = "Bad"\n',
                encoding='utf-8',
            )
            bad_exp.chmod(0o600)
            with self.subTest(bad_snippet=bad_snippet), self.assertRaisesRegex(Exception, 'strategy_expectations_invalid'):
                load_expectations(rules, bad_exp)

        current = audit(expectations_path=legacy_exp, at='2030-01-01T12:00:00Z')
        self.assertEqual(current['expectations']['violations'], 0)
        new_name = save_snapshot(self.folder, 'v14', {**current, 'preview': False})
        delta = compare(self.folder / old_name, self.folder / new_name)
        by_route = {(row['role'], row['task_kind'], row['difficulty'], row['domain']): row
                    for row in delta['comparisons']}
        rootorc_row = by_route[('rootorc', 'design', 'standard', None)]
        self.assertEqual(rootorc_row['status'], 'changed')
        self.assertEqual(rootorc_row['before'], rootorc_row['after'])
        self.assertEqual(by_route[('suborc', 'frontier', 'hard', None)]['status'], 'removed')
        self.assertEqual(by_route[('suborc', 'research', 'hard', None)]['status'], 'removed')
        self.assertEqual(by_route[('suborc', '3d', 'hard', None)]['status'], 'removed')
        self.assertEqual(by_route[('suborc', 'frontier', 'hard', 'security')]['status'], 'removed')
        self.assertEqual(by_route[('suborc', 'design', 'hard', None)]['status'], 'added')
        self.assertEqual(by_route[('suborc', 'design', 'hard', '3d')]['status'], 'added')
        diff = build_diff(legacy_snapshot, current, 'previous')
        self.assertTrue(diff.has_substantive_changes)
        view = strategy_view(self.folder)
        self.assertEqual(view['snapshot'], new_name)
        self.assertEqual(view['rules_version'], 17)
        self.assertEqual(view['comparison']['from'], old_name)
        self.assertEqual(len(view['routes']), 9)
        removed_by_key = {
            (row['role'], row['task_kind'], row['difficulty'], row['domain']): row
            for row in view['removed_routes']
        }
        self.assertEqual(removed_by_key[('suborc', 'frontier', 'hard', None)]['difference']['status'], 'removed')
        self.assertEqual(removed_by_key[('suborc', 'frontier', 'hard', 'security')]['difference']['status'], 'removed')

    def test_legacy_v13_rules_snapshot_preserves_normalized_difficulty_without_phantom_diffs(self):
        from opena2a.strategy import compare_snapshots

        v13_text = re.sub(r'(?ms)^\[domains\.[^\]]+\]\n.*?(?=^\[|\Z)', '', RULES_PATH.read_text(encoding='utf-8'))
        v13_text = re.sub(r'(?m)^version = \d+', 'version = 13', v13_text, count=1)
        v13_text = v13_text.replace(
            '[super]\ntasks = ["design", "review", "investigation"]',
            '[super]\ntasks = ["research", "frontier", "3d"]',
        )
        v13_text = re.sub(
            r'(?m)^task_models = \{ design = \["antigravity/gemini-4-neon/high", "antigravity/gemini-4-neon/xhigh".*$',
            'task_models = { research = ["codex/gpt-6.3-astra/high", "codex/gpt-6.3-astra/xhigh", "antigravity/gemini-4-neon/high", "antigravity/gemini-4-carbon/high"], 3d = ["codex/gpt-6.3-astra/high", "codex/gpt-6.3-astra/xhigh", "antigravity/gemini-4-neon/high", "antigravity/gemini-4-carbon/high"], frontier = ["antigravity/gemini-4-neon/high", "antigravity/gemini-4-neon/xhigh", "codex/gpt-6.3-astra/high", "codex/gpt-6.3-astra/xhigh", "codex/gpt-6.3-astra/max", "antigravity/gemini-4-carbon/high"] }',
            v13_text,
        )
        v13_text = re.sub(
            r'(?m)^task_defaults = \{ design = \["antigravity/gemini-4-neon/xhigh".*$',
            'task_defaults = { frontier = ["antigravity/gemini-4-neon/xhigh", "antigravity/gemini-4-neon/high"] }',
            v13_text,
        )
        v13_text = v13_text.replace(
            '[tasks]\n',
            '[tasks]\nresearch = "科研"\nfrontier = "前沿"\n3d = "3D"\n',
        )
        v13_path = self.root.parent / 'v13-rules.toml'
        v13_path.write_text(v13_text, encoding='utf-8')
        fresh = audit(rules_path=v13_path, at='2030-01-01T12:00:00Z')
        self.assertEqual(len(fresh['routes']), 22)
        for row in fresh['routes']:
            expected_diff = 'hard' if row['role'] == 'suborc' and row['task_kind'] in ('frontier', 'research', '3d') else 'standard'
            self.assertEqual(row['difficulty'], expected_diff)
        historical = {
            **fresh,
            'routes': [
                {k: v for k, v in row.items() if k not in ('difficulty', 'domain')}
                for row in fresh['routes']
            ],
        }
        diff = compare_snapshots(historical, fresh, 'confirmed')
        self.assertEqual(diff['summary']['changed_combinations'], 0)
        self.assertEqual(diff['summary']['added'], 0)
        self.assertEqual(diff['summary']['removed'], 0)

    def test_effective_version_increments_on_off_table_routable_change(self):
        from datetime import date
        from opena2a.quota.accounts import load_accounts
        from opena2a.quota.forecast import load_quota_rules
        from opena2a.strategy_version import effective_version

        now = '2030-01-01T12:00:00Z'
        today = date(2030, 1, 1)
        (self.config / 'accounts.toml').write_text(
            '[[account]]\nid = "<codex-v>"\nagent = "codex"\nplan = "prolite"\n'
            '[[account]]\nid = "<agy-v>"\nagent = "antigravity"\nplan = "ultra"\n',
            encoding='utf-8',
        )
        cache = self.root.parent / 'codex-v.json'
        cache.write_text(json.dumps({'models': [
            {'slug': 'gpt-6.3-astra', 'visibility': 'list', 'supported_reasoning_levels': ['high', 'xhigh']},
        ]}), encoding='utf-8')
        with closing(open_db()) as conn:
            collect(conn, agents=['codex'], codex_cache_path=cache, now=now)
            collect(conn, agents=['antigravity'], now=now,
                    runner=lambda _: 'gemini-4-neon-high\tNeon\ngemini-4-neon-xhigh\tNeonX')
            save_aa_snapshot(conn, 5, [
                {'slug': 'gpt-6-3-astra-high', 'name': 'gpt-6.3-astra',
                 'evaluations': {'artificial_analysis_intelligence_index': 61}},
                {'slug': 'gpt-6-3-astra-xhigh', 'name': 'gpt-6.3-astra',
                 'evaluations': {'artificial_analysis_intelligence_index': 62}},
                {'slug': 'gemini-4-neon-high', 'name': 'gemini-4-neon',
                 'evaluations': {'artificial_analysis_intelligence_index': 59}},
                {'slug': 'gemini-4-neon-xhigh', 'name': 'gemini-4-neon',
                 'evaluations': {'artificial_analysis_intelligence_index': 64}},
            ], now)
            _save_run(conn, 'codex-auth', now, ParseResult(active={'codex': '<codex-v>'}), None)
            _save_run(conn, 'agy-auth', now, ParseResult(active={'antigravity': '<agy-v>'}), None)
            accounts, quota_rules = load_accounts(), load_quota_rules()
            rules_v1 = self.root.parent / 'v1.toml'
            rules_v1.write_text(RULES_PATH.read_text(encoding='utf-8'), encoding='utf-8')
            rules_v2 = self.root.parent / 'v2.toml'
            rules_v2.write_text(
                RULES_PATH.read_text(encoding='utf-8').replace(
                    'investigation = ["antigravity/gemini-4-neon/xhigh", "antigravity/gemini-4-neon/high"]',
                    'investigation = ["codex/gpt-6.3-astra/xhigh"]',
                ),
                encoding='utf-8',
            )
            with patch('opena2a.strategy_version.RULES_PATH', rules_v1), conn:
                v1 = effective_version(conn, rules=load_route_rules(rules_v1), quota_rules=quota_rules,
                                       accounts=accounts, now=now, today=today)
            with patch('opena2a.strategy_version.RULES_PATH', rules_v2), conn:
                v2 = effective_version(conn, rules=load_route_rules(rules_v2), quota_rules=quota_rules,
                                       accounts=accounts, now=now, today=today)
        self.assertEqual((v1, v2), (1, 2))

    def test_expectations_cover_routable_combinations_outside_compact_snapshot_matrix(self):
        now = '2030-01-01T12:00:00Z'
        (self.config / 'accounts.toml').write_text(
            '[[account]]\nid = "<codex-fix>"\nagent = "codex"\nplan = "prolite"\n'
            '[[account]]\nid = "<agy-ultra>"\nagent = "antigravity"\nplan = "ultra"\n',
            encoding='utf-8',
        )
        (self.config / 'labels.toml').write_text(
            'schema_version = 1\n[[specialties]]\nagent = "antigravity"\nmodel = "gemini-4-carbon"\ntags = ["security"]\n',
            encoding='utf-8',
        )
        cache = self.root.parent / 'codex-models.json'
        cache.write_text(json.dumps({'models': [
            {'slug': 'gpt-6.2-sol', 'visibility': 'list', 'supported_reasoning_levels': ['high']},
        ]}), encoding='utf-8')
        with closing(open_db()) as conn:
            collect(conn, agents=['codex'], codex_cache_path=cache, now=now)
            collect(conn, agents=['antigravity'], now=now,
                    runner=lambda _: 'gemini-4-neon-high\tNeon\ngemini-4-carbon-high\tCarbon')
            save_aa_snapshot(conn, 5, [
                {'slug': 'gpt-6-2-sol-high', 'name': 'gpt-6.2-sol',
                 'evaluations': {'artificial_analysis_intelligence_index': 50}},
                {'slug': 'gemini-4-neon-high', 'name': 'gemini-4-neon',
                 'evaluations': {'artificial_analysis_intelligence_index': 59}},
                {'slug': 'gemini-4-carbon', 'name': 'gemini-4-carbon',
                 'evaluations': {'artificial_analysis_intelligence_index': 62}},
            ], now)
            _save_run(conn, 'codex-auth', now, ParseResult(active={'codex': '<codex-fix>'}), None)
            _save_run(conn, 'agy-auth', now, ParseResult(active={'antigravity': '<agy-ultra>'}), None)
        exp_path = self.root.parent / 'extra-expectations.toml'
        exp_path.write_text("""version = 1
[[expectation]]
id = "worker-review-no-sol"
kind = "exclude"
role = "worker"
task = "review"
model = "codex/gpt-6.2-sol/high"
origin = "Human 2030-01-01"
summary = "Worker review expectation outside 9-row matrix"

[[expectation]]
id = "suborc-inv-hard-no-neon"
kind = "exclude"
role = "suborc"
task = "investigation"
difficulty = "hard"
model = "antigravity/gemini-4-neon/high"
origin = "Human 2030-01-01"
summary = "Hard investigation expectation outside 9-row matrix"

[[expectation]]
id = "suborc-review-hard-sec-no-carbon"
kind = "exclude"
role = "suborc"
task = "review"
difficulty = "hard"
domain = "security"
model = "antigravity/gemini-4-carbon/high"
origin = "Human 2030-01-01"
summary = "Hard review security expectation outside 9-row matrix"
""", encoding='utf-8')
        exp_path.chmod(0o600)
        report = audit(expectations_path=exp_path, at=now)
        self.assertEqual(len(report['routes']), 9)
        self.assertEqual(report['expectations']['violations'], 3)
        by_id = {row['id']: row for row in report['expectations']['results']}
        for exp_id in ('worker-review-no-sol', 'suborc-inv-hard-no-neon', 'suborc-review-hard-sec-no-carbon'):
            self.assertEqual(by_id[exp_id]['status'], 'fail')
            self.assertTrue(by_id[exp_id]['routes'])

    def test_audit_summary_is_visible_without_a_strategy_snapshot(self):
        from opena2a.router.dispatch_audit import save_audit

        with closing(open_db()) as conn:
            save_audit(conn, {
                'run': 'run_fixture', 'since': None, 'complete': True,
                'counts': {'primary': 2, 'fallback': 1, 'deviation': 0, 'unrecorded': 1},
                'details': [{'dispatch_id': 'ctx_fixture', 'category': 'unrecorded'}],
            }, '2030-01-01T12:00:00Z')
        app = self.app()
        self.assertIn('派活对账', app('/strategy')[2].decode())
        view = json.loads(app('/api/strategy')[2])
        self.assertEqual(view['dispatch_audit']['counts']['unrecorded'], 1)
        self.assertEqual(view['dispatch_audit']['run'], 'run_fixture')
        self.assertIsNone(view['dispatch_audit']['since'])
        self.assertNotIn('details', view['dispatch_audit'])

    def test_current_review_matches_semantic_diff_and_api_stays_read_only(self):
        from unittest.mock import Mock

        from opena2a.strategy import read_snapshot
        from opena2a.strategy_config import load_settings
        from opena2a.strategy_review import run_review, ReviewError
        from opena2a.strategy_review_diff import build_diff
        from test_strategy_review import GOOD

        approved = snapshot(self.folder, 'approved')
        confirm(self.folder, approved)
        original = read_snapshot(self.folder / approved)
        self.accounts('<fixture-current>')
        latest = snapshot(self.folder, 'effective')
        current = read_snapshot(self.folder / latest)
        settings = load_settings().llm_review
        provider = Mock()
        provider.review.return_value = {**GOOD, 'verdict': 'suspect_regression'}
        diff = build_diff(original, current, 'confirmed')
        run_review(self.folder, diff, settings, provider, from_snapshot=approved, to_snapshot=latest)
        current['captured_at'] = '2030-02-01T12:00:00Z'
        self.assertEqual(diff.payload_digest, build_diff(original, current, 'confirmed').payload_digest)
        renamed = save_snapshot(self.folder, 'new-filename', current)
        app = self.app()

        def files():
            return {path.relative_to(self.folder): path.stat().st_mtime_ns
                    for path in self.folder.rglob('*') if path.is_file()}

        before = files()
        with (patch('opena2a.strategy_review.DshStrategyReviewer.review', side_effect=AssertionError('provider')),
              patch('opena2a.strategy_review.atomic_private_text', side_effect=AssertionError('write'))):
            code, headers, body = app('/api/strategy')
        self.assertEqual(files(), before)
        self.assertEqual(code, 200)
        self.assertEqual(headers['Content-Security-Policy'], "default-src 'self'")
        view = json.loads(body)
        self.assertEqual(view['snapshot'], renamed)
        self.assertEqual(set(view['llm_review']), {
            'status', 'verdict', 'summary', 'findings', 'provider', 'model', 'reviewed_at', 'error_code',
        })
        self.assertEqual(view['llm_review']['verdict'], 'suspect_regression')
        self.assertEqual(view['llm_review']['summary'], GOOD['summary'])

        current['routes'][0]['primary_reasons'].append({'rule': 'R-fixture', 'fact': 'fixture_new_reason'})
        save_snapshot(self.folder, 'different', current)
        self.assertIsNone(json.loads(app('/api/strategy')[2])['llm_review'])
        provider.review.side_effect = ReviewError('review_timeout')
        run_review(self.folder, build_diff(original, current, 'confirmed'), settings, provider)
        failed = json.loads(app('/api/strategy')[2])['llm_review']
        self.assertEqual((failed['status'], failed['error_code']), ('failed', 'review_timeout'))
        self.assertEqual((failed['summary'], failed['findings']), (None, []))

    def test_strategy_use_endpoint_switches_profile_and_enforces_guards(self):
        strategies = self.config / 'strategies'
        strategies.mkdir(mode=0o700)
        base = RULES_PATH.read_text(encoding='utf-8')
        (strategies / 'alpha.toml').write_text(
            base.replace('basis = "Reference policy"', 'basis = "Human 2030-05-05"', 1),
            encoding='utf-8',
        )
        (strategies / 'beta.toml').write_text(
            base.replace('basis = "Reference policy"', 'basis = "Human 2030-06-06"', 1),
            encoding='utf-8',
        )
        app = self.app()
        # GET /api/strategy/use is rejected with 405 Allow: POST.
        status, headers, _ = app('/api/strategy/use', 'GET')
        self.assertEqual((status, headers['Allow']), (405, 'POST'))
        # Non-JSON Content-Type rejected.
        status, _, body = app('/api/strategy/use', 'POST', headers={'Content-Type': 'text/plain'}, body=b'{}')
        self.assertEqual(status, 415)
        self.assertEqual(json.loads(body)['error'], 'json_required')
        # Cross-origin rejected.
        status, _, body = app(
            '/api/strategy/use', 'POST',
            headers={'Content-Type': 'application/json', 'Origin': 'https://evil.example'},
            body=json.dumps({'strategy': 'alpha'}).encode('utf-8'),
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)['error'], 'origin_rejected')
        # Missing/invalid profile rejected.
        status, _, body = app(
            '/api/strategy/use', 'POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'strategy': 'nonexistent'}).encode('utf-8'),
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)['error'], 'strategy_profile_missing')
        # Valid switch succeeds, captures a fresh snapshot, and returns updated view.
        status, _, body = app(
            '/api/strategy/use', 'POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'strategy': 'beta'}).encode('utf-8'),
        )
        self.assertEqual(status, 200, body)
        view = json.loads(body)
        self.assertEqual(view['active_strategy'], 'beta')
        self.assertEqual(view['available_strategies'], ['alpha', 'beta'])
        self.assertEqual(view['rule_catalog']['R-rootorc-chain']['basis'], 'Human 2030-06-06')
        # Switch back to default (null).
        status, _, body = app(
            '/api/strategy/use', 'POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'strategy': None}).encode('utf-8'),
        )
        self.assertEqual(status, 200, body)
        self.assertIsNone(json.loads(body)['active_strategy'])
        # Demo mode rejects POST /api/strategy/use with 403.
        demo_app = self.app(demo=True)
        status, _, body = demo_app(
            '/api/strategy/use', 'POST',
            headers={'Content-Type': 'application/json'},
            body=json.dumps({'strategy': 'alpha'}).encode('utf-8'),
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)['error'], 'demo_mode_readonly')
