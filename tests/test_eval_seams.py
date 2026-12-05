"""Dispatch usage ledger and recommend pin/exclude seams."""

import contextlib
from datetime import date
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.catalog.aa import save_snapshot
from opena2a.catalog.build import Catalog
from opena2a.catalog.inventory import collect
from opena2a.quota.accounts import Account
from opena2a.quota.collect import _save_run
from opena2a.quota.forecast import load_quota_rules
from opena2a.quota.model import Observation, ParseResult
from opena2a.router.records import ReportError, parse_usage
from opena2a.router.rules import RouteRulesError, load_route_rules
from opena2a.store import MIGRATIONS, open_db

from opena2a import cli_recommend
from opena2a.router import recommend as routing


NOW = '2030-01-01T12:00:00Z'
TODAY = date(2030, 1, 1)
RESET = '2030-01-01T16:00:00Z'
ACCOUNT = '<agy-test>'
CODEX = Account('<codex-a>', 'codex', 'prolite', 'fixture-codex-source', None, True)
AGY = Account('<agy-a>', 'antigravity', 'pro', 'fixture-agy-source', None, True)
ULTRA = Account('<agy-b>', 'antigravity', 'ultra', 'fixture-agy-b', None, True, 'fixture_isolated')
GROK = Account('<grok-a>', 'grok', None, 'fixture-grok-source', None, True)
CURSOR = Account('<cursor-a>', 'cursor', 'legacy', None, None, True)
DSH = Account('<dsh-a>', 'dsh', None, None, None, False)
PAYLOAD_KEYS = {
    'route_id', 'role', 'task_kind', 'difficulty', 'domain', 'task_description', 'posture',
    'primary', 'fallbacks', 'excluded', 'warnings', 'facts_as_of',
}
CONFIG = f'''
[[account]]
id = "{ACCOUNT}"
agent = "antigravity"
plan = "ultra"
agy_account = "fixture-source-id"
agyw_profile = "Fixture_Home-01"
'''
LABELS = '''
schema_version = 1
[[labels]]
id = "fixture-label"
agent = "antigravity"
model = "gemini-4-neon"
effort = "medium"
value = "recommended"
reason = "other"
evidence = "fixture"
source = "human"
set_by = "fixture author"
set_at = 2029-12-01
premise = "fixture"
'''


def combo(agent, model, effort=None, tier='low', *, pool='default', cost=3, flags=(), status='unlabeled', specialty=()):
    return {
        'agent': agent, 'model': model, 'effort': effort,
        'cli_model_id': f'{model}-{effort}' if agent == 'antigravity' and effort else model,
        'tier': tier, 'pool': pool, 'cost_per_task': cost, 'flags': flags, 'status': status,
        'is_default': False, 'specialty': specialty, 'labels': [],
    }


def facts(route):
    return {(row['model'], row['effort'], row['fact']) for row in route['excluded']}


class DispatchUsageTests(unittest.TestCase):
    def test_migration_adds_dispatch_usage_and_keeps_existing_rows(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / 'old.sqlite'
        conn = open_db(path)
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO aa_requests (at, status) VALUES ('kept', 200)")
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        self.assertEqual(version, len(MIGRATIONS))
        conn.execute('DROP TABLE dispatch_usage')
        conn.execute(f'PRAGMA user_version = {version - 1}')
        conn.commit()
        conn.close()

        conn = open_db(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], version)
        self.assertEqual(conn.execute("SELECT status FROM aa_requests").fetchone()[0], 200)
        columns = [row['name'] for row in conn.execute('PRAGMA table_info(dispatch_usage)')]
        self.assertEqual(columns, [
            'dispatch_id', 'route_id', 'session_key', 'cli_version', 'requested_model', 'echoed_model', 'effort',
            'started_at', 'finished_at', 'wall_seconds', 'input_tokens', 'cache_read_tokens', 'cache_write_tokens',
            'output_tokens', 'reasoning_tokens', 'reasoning_visibility', 'eval_tag',
        ])

    def test_parse_usage_keeps_nulls_and_rejects_bad_visibility(self):
        parsed = parse_usage({'input_tokens': 0, 'output_tokens': None, 'wall_seconds': 1.5})
        self.assertEqual(parsed['input_tokens'], 0)
        self.assertIsNone(parsed['output_tokens'])
        self.assertIsNone(parsed['cache_read_tokens'])
        self.assertEqual(parsed['reasoning_visibility'], 'unknown')
        with self.assertRaises(ReportError) as raised:
            parse_usage({'reasoning_visibility': 'inline', 'input_tokens': 0})
        self.assertEqual(raised.exception.code, 'reasoning_visibility_invalid')
        with self.assertRaises(ReportError) as raised:
            parse_usage({'input_tokens': True})
        self.assertEqual(raised.exception.code, 'usage_invalid')
        with self.assertRaises(ReportError) as raised:
            parse_usage({'extra': 1})
        self.assertEqual(raised.exception.code, 'usage_invalid')


class EvalSeamRecommendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {'OPENA2A_CONFIG_DIR': str(self.root / 'config')}))
        self.conn = self.enterContext(contextlib.closing(open_db(self.root / 'test.sqlite')))
        self.rules = load_route_rules()
        self.quota_rules = load_quota_rules()

    def active(self, source, account, at=NOW):
        _save_run(self.conn, source, at, ParseResult(active={account.agent: account.id}), None)

    def usage(self, account, pool, percent, at=NOW):
        _save_run(self.conn, 'orca', NOW, ParseResult([
            Observation(account.id, account.agent, pool, 'weekly', percent, RESET, at),
        ]), None)

    def route(self, models, accounts, role='suborc', task='investigation', *, pin=None, exclude=()):
        return routing.recommend(
            self.conn, routing.RouteRequest(role, task, pin_model=pin, exclude_vendors=tuple(exclude)),
            accounts=accounts, rules=self.rules, quota_rules=self.quota_rules,
            catalog=Catalog(models, [], None, {}), now=NOW, today=TODAY,
        ).to_payload()

    def test_default_payload_omits_eval_fields(self):
        self.active('agy-auth', ULTRA)
        self.active('codex-auth', CODEX)
        models = [combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini')]
        first = self.route(models, [ULTRA, CODEX])
        second = self.route(models, [ULTRA, CODEX], pin=None, exclude=())
        self.assertEqual(set(first), PAYLOAD_KEYS)
        first.pop('route_id')
        second.pop('route_id')
        self.assertEqual(first, second)

    def test_pin_model_matches_agent_model_and_effort(self):
        self.active('agy-auth', ULTRA)
        self.active('codex-auth', CODEX)
        models = [
            combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini'),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('codex', 'gpt-6.2-sol', 'high', 'medium'),
            combo('codex', 'gpt-6.2-sol', 'medium', 'medium'),
            combo('grok', 'grok-4.7-build-fast', 'high'),
        ]
        accounts = [ULTRA, CODEX, GROK]
        exact = self.route(models, accounts, pin='codex/gpt-6.2-sol/high')
        self.assertEqual((exact['primary']['model'], exact['primary']['effort']), ('gpt-6.2-sol', 'high'))
        self.assertIsNotNone(exact['primary']['worker'])
        self.assertEqual(exact['pin_model'], 'codex/gpt-6.2-sol/high')
        self.assertIn(('gpt-6.2-sol', 'medium', 'pin_model_mismatch'), facts(exact))
        self.assertIn(('gemini-4-neon', 'medium', 'pin_model_mismatch'), facts(exact))
        self.assertNotIn(('gpt-6.2-sol', 'high', 'pin_model_mismatch'), facts(exact))

        any_effort = self.route(models, accounts, pin='codex/gpt-6.2-sol')
        shortlist = [any_effort['primary'], *any_effort['fallbacks']]
        self.assertEqual({(item['model'], item['effort']) for item in shortlist},
                         {('gpt-6.2-sol', 'high'), ('gpt-6.2-sol', 'medium')})

        empty = self.route(models, accounts, pin='codex/gpt-6.2-astra/high')
        self.assertIsNone(empty['primary'])
        self.assertEqual(empty['fallbacks'], [])
        self.assertIn('pin_model_mismatch', {row['fact'] for row in empty['excluded']})
        self.assertTrue(empty['excluded'])

    def test_pin_keeps_plan_and_quota_exclusions(self):
        self.active('agy-auth', AGY)
        models = [
            combo('antigravity', 'claude-opus-5-5', 'high', 'high', pool='claude-gpt'),
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
        ]
        route = self.route(models, [AGY], task='design', pin='antigravity/claude-opus-5-5/high')
        self.assertIn(('claude-opus-5-5', 'high', 'plan_model_excluded'), facts(route))
        self.assertIn(('gemini-4-neon', 'high', 'pin_model_mismatch'), facts(route))

        self.usage(AGY, 'gemini', 100)
        exhausted = self.route(
            [combo('antigravity', 'gemini-4-neon', 'medium', 'medium', pool='gemini')],
            [AGY], pin='codex/gpt-6.2-sol/high',
        )
        self.assertIsNone(exhausted['primary'])
        self.assertIn(('gemini-4-neon', 'medium', 'quota_exhausted'), facts(exhausted))
        self.assertNotIn('pin_model_mismatch', {row['fact'] for row in exhausted['excluded']})

    def test_exclude_vendor_matches_harness_and_model_family(self):
        self.active('agy-auth', ULTRA)
        self.active('codex-auth', CODEX)
        self.active('grok-switch', GROK)
        worker_models = [
            combo('codex', 'gpt-6.2-sol', 'high', 'medium'),
            combo('grok', 'grok-4.7-build-fast', 'high'),
            combo('cursor', 'grok-4.7-high', pool='cursor-models'),
            combo('dsh', 'deepseek-flash'),
        ]
        worker_accounts = [CODEX, GROK, CURSOR, DSH]
        models = [
            combo('antigravity', 'gemini-4-neon', 'high', 'high', pool='gemini'),
            combo('antigravity', 'claude-opus-5-5', 'high', 'high', pool='claude-gpt'),
            combo('codex', 'gpt-6.2-astra', 'high', 'high'),
        ]
        accounts = [ULTRA, CODEX]
        anthropic = self.route(models, accounts, task='design', exclude=('anthropic',))
        self.assertIn(('claude-opus-5-5', 'high', 'vendor_excluded'), facts(anthropic))
        self.assertEqual(
            {(item['agent'], item['model']) for item in (anthropic['primary'], *anthropic['fallbacks'])},
            {('antigravity', 'gemini-4-neon'), ('codex', 'gpt-6.2-astra')},
        )
        openai = self.route(models, accounts, task='design', exclude=('openai',))
        self.assertIn(('gpt-6.2-astra', 'high', 'vendor_excluded'), facts(openai))
        self.assertNotIn('codex', {item['agent'] for item in (openai['primary'], *openai['fallbacks'])})
        harness = self.route(models, accounts, task='design', exclude=('antigravity',))
        self.assertEqual(harness['primary']['agent'], 'codex')
        self.assertIn(('gemini-4-neon', 'high', 'vendor_excluded'), facts(harness))
        self.assertIn(('claude-opus-5-5', 'high', 'vendor_excluded'), facts(harness))
        both = self.route(models, accounts, task='design', exclude=('anthropic', 'openai'))
        self.assertEqual([(both['primary']['agent'], both['primary']['model'])], [('antigravity', 'gemini-4-neon')])
        self.assertEqual(both['exclude_vendors'], ['anthropic', 'openai'])
        self.assertEqual(both['fallbacks'], [])

        workers = self.route(worker_models, worker_accounts, role='worker', task='implement', exclude=('xai',))
        kept = {item['model'] for item in (workers['primary'], *workers['fallbacks'])}
        self.assertEqual(kept, {'gpt-6.2-sol', 'deepseek-flash'})
        self.assertIn(('grok-4.7-build-fast', 'high', 'vendor_excluded'), facts(workers))
        self.assertIn(('grok-4.7-high', None, 'vendor_excluded'), facts(workers))
        grok_only = self.route(worker_models, worker_accounts, role='worker', task='implement', exclude=('grok',))
        grok_kept = {item['model'] for item in (grok_only['primary'], *grok_only['fallbacks'])}
        self.assertIn('grok-4.7-high', grok_kept)
        self.assertNotIn('grok-4.7-build-fast', grok_kept)

    def test_invalid_pin_and_vendor_raise(self):
        with self.assertRaises(RouteRulesError) as raised:
            self.route([], [], pin='not a pin')
        self.assertEqual(raised.exception.code, 'pin_model_invalid')
        with self.assertRaises(RouteRulesError) as raised:
            self.route([], [], exclude=(' ',))
        self.assertEqual(raised.exception.code, 'exclude_vendor_invalid')


class EvalSeamCliTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.config = Path(temp) / 'fixture-private-config'
        self.config.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_CONFIG_DIR': str(self.config), 'OPENA2A_DATA_DIR': str(Path(temp) / 'data'),
        }))
        self.enterContext(patch('opena2a.ops.agy_switch_host.default_home', return_value=Path(temp)))
        (self.config / 'accounts.toml').write_text(CONFIG, encoding='utf-8')
        (self.config / 'labels.toml').write_text(LABELS, encoding='utf-8')
        self.enterContext(patch.object(
            cli_recommend, 'collect_quota', side_effect=AssertionError('use a fixture for quota collection'),
        ))
        self.conn = self.enterContext(contextlib.closing(open_db()))
        self.clock = NOW

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              patch.object(cli_recommend, '_clock', side_effect=lambda: (self.clock, TODAY))):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def prepare(self):
        collect(self.conn, runner=lambda argv: 'gemini-4-neon-medium\tFixture model\n', agents=['antigravity'], now=NOW)
        save_snapshot(self.conn, 5, [{
            'slug': 'gemini-4-neon-medium', 'name': 'Fixture Neon',
            'evaluations': {'artificial_analysis_intelligence_index': 58.0},
            'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': 1.4}},
        }], NOW)
        _save_run(self.conn, 'agy-auth', NOW, ParseResult(active={'antigravity': ACCOUNT}), 'no_data')

    def test_default_recommend_and_report_leave_usage_empty(self):
        self.prepare()
        code, out, err = self.invoke('recommend', '--role', 'suborc', '--task', 'investigation', '--json')
        self.assertEqual((code, err), (0, ''))
        route = json.loads(out)
        self.assertEqual(set(route), PAYLOAD_KEYS)
        self.assertNotIn('pin_model', out)
        dispatch = 'ctx_plain'
        self.assertEqual(self.invoke(
            'report', '--route-id', route['route_id'], '--candidate-id', route['primary']['candidate_id'],
            '--dispatch-id', dispatch, '--phase', 'start', '--cached',
        )[0], 0)
        self.clock = '2030-01-01T12:07:00Z'
        code, out, err = self.invoke(
            'report', '--phase', 'finish', '--dispatch-id', dispatch, '--status', 'completed', '--cached',
        )
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(out.split()[2:], ['finish', 'completed'])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM dispatch_usage').fetchone()[0], 0)

    def test_pin_skips_version_cache_and_exclude_is_repeatable(self):
        self.prepare()
        code, out, err = self.invoke('recommend', '--role', 'suborc', '--task', 'investigation')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('strategy v', out)
        with patch('opena2a.strategy_version.effective_version', side_effect=AssertionError('cache')):
            code, out, err = self.invoke(
                'recommend', '--role', 'suborc', '--task', 'investigation',
                '--pin-model', 'antigravity/gemini-4-neon/medium',
            )
        self.assertEqual((code, err), (0, ''))
        self.assertIn('pin=antigravity/gemini-4-neon/medium', out)
        self.assertNotIn('strategy v', out)
        code, out, err = self.invoke(
            'recommend', '--role', 'suborc', '--task', 'investigation', '--json',
            '--pin-model', 'antigravity/gemini-4-neon/medium',
            '--exclude-vendor', 'openai', '--exclude-vendor', 'Anthropic',
        )
        self.assertEqual((code, err), (0, ''))
        route = json.loads(out)
        self.assertEqual(route['primary']['model'], 'gemini-4-neon')
        self.assertEqual(route['pin_model'], 'antigravity/gemini-4-neon/medium')
        self.assertEqual(route['exclude_vendors'], ['openai', 'Anthropic'])
        stored = json.loads(self.conn.execute(
            'SELECT payload FROM decisions WHERE route_id = ?', (route['route_id'],),
        ).fetchone()[0])
        self.assertEqual(stored['pin_model'], route['pin_model'])
        self.assertEqual(stored['exclude_vendors'], route['exclude_vendors'])
        code, out, err = self.invoke(
            'recommend', '--role', 'suborc', '--task', 'investigation', '--json',
            '--exclude-vendor', 'google', '--exclude-vendor', 'openai',
        )
        self.assertEqual((code, err), (0, ''))
        excluded = json.loads(out)
        self.assertIsNone(excluded['primary'])
        self.assertIn('vendor_excluded', {row['fact'] for row in excluded['excluded']})
        self.assertEqual(self.invoke(
            'recommend', '--role', 'suborc', '--task', 'investigation', '--pin-model', 'nope',
        )[2], 'pin_model_invalid\n')

    def test_finish_usage_json_preserves_null_and_falls_back(self):
        self.prepare()
        code, out, err = self.invoke('recommend', '--role', 'suborc', '--task', 'investigation', '--json')
        route = json.loads(out)
        self.assertEqual((code, err), (0, ''))
        dispatch = 'ctx_usage'
        self.assertEqual(self.invoke(
            'report', '--route-id', route['route_id'], '--candidate-id', route['primary']['candidate_id'],
            '--dispatch-id', dispatch, '--phase', 'start', '--cached',
        )[0], 0)
        path = self.config / 'usage.json'
        path.write_text(json.dumps({
            'session_key': 'sess-fixture', 'cli_version': '0', 'echoed_model': route['primary']['model'],
            'wall_seconds': 1.5, 'input_tokens': 0, 'output_tokens': None, 'reasoning_tokens': 4,
            'reasoning_visibility': 'separate', 'eval_tag': 'phase0',
        }), encoding='utf-8')
        self.clock = '2030-01-01T12:07:00Z'
        code, out, err = self.invoke(
            'report', '--phase', 'finish', '--dispatch-id', dispatch, '--status', 'completed', '--cached',
            '--usage-json', str(path),
        )
        self.assertEqual((code, err), (0, ''))
        self.assertIn('finish', out)
        row = self.conn.execute('SELECT * FROM dispatch_usage').fetchone()
        self.assertEqual(row['dispatch_id'], dispatch)
        self.assertEqual(row['route_id'], route['route_id'])
        self.assertEqual(row['requested_model'], route['primary']['model'])
        self.assertEqual(row['effort'], route['primary']['effort'])
        self.assertEqual(row['input_tokens'], 0)
        self.assertIsNone(row['output_tokens'])
        self.assertIsNone(row['cache_read_tokens'])
        self.assertIsNone(row['cache_write_tokens'])
        self.assertEqual(row['reasoning_tokens'], 4)
        self.assertEqual(row['wall_seconds'], 1.5)
        self.assertEqual(row['reasoning_visibility'], 'separate')
        self.assertEqual(row['eval_tag'], 'phase0')
        self.assertTrue(row['started_at'])
        self.assertTrue(row['finished_at'])
        outcome = self.conn.execute('SELECT started_at, finished_at FROM outcomes').fetchone()
        self.assertEqual((row['started_at'], row['finished_at']), tuple(outcome))

        bad = self.config / 'bad.json'
        bad.write_text(json.dumps({'reasoning_visibility': 'inline'}), encoding='utf-8')
        other = json.loads(self.invoke('recommend', '--role', 'suborc', '--task', 'investigation', '--json')[1])
        other_dispatch = 'ctx_bad_usage'
        self.assertEqual(self.invoke(
            'report', '--route-id', other['route_id'], '--candidate-id', other['primary']['candidate_id'],
            '--dispatch-id', other_dispatch, '--phase', 'start', '--cached',
        )[0], 0)
        code, out, err = self.invoke(
            'report', '--phase', 'finish', '--dispatch-id', other_dispatch, '--status', 'completed', '--cached',
            '--usage-json', str(bad),
        )
        self.assertEqual((code, out, err), (2, '', 'reasoning_visibility_invalid\n'))
        unfinished = self.conn.execute(
            'SELECT finished_at FROM outcomes WHERE route_id = ?', (other['route_id'],),
        ).fetchone()
        self.assertIsNone(unfinished['finished_at'])
        self.assertEqual(self.conn.execute(
            'SELECT count(*) FROM dispatch_usage WHERE dispatch_id = ?', (other_dispatch,),
        ).fetchone()[0], 0)

    def test_start_usage_json_allows_null_finish(self):
        self.prepare()
        route = json.loads(self.invoke('recommend', '--role', 'suborc', '--task', 'investigation', '--json')[1])
        path = self.config / 'start-usage.json'
        path.write_text(json.dumps({'reasoning_visibility': 'hidden', 'cache_write_tokens': 0}), encoding='utf-8')
        code, _, err = self.invoke(
            'report', '--route-id', route['route_id'], '--candidate-id', route['primary']['candidate_id'],
            '--dispatch-id', 'ctx_start_usage', '--phase', 'start', '--cached', '--usage-json', str(path),
        )
        self.assertEqual((code, err), (0, ''))
        row = self.conn.execute('SELECT * FROM dispatch_usage').fetchone()
        self.assertEqual(row['reasoning_visibility'], 'hidden')
        self.assertEqual(row['cache_write_tokens'], 0)
        self.assertIsNone(row['cache_read_tokens'])
        self.assertIsNone(row['finished_at'])
        self.assertEqual(row['requested_model'], route['primary']['model'])
