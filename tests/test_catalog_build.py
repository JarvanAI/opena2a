from datetime import date
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.catalog.aa import save_snapshot
from opena2a.catalog.build import Catalog, MappingError, build_catalog, load_mapping
from opena2a.catalog.inventory import collect
from opena2a.catalog.labels import Label, LabelSet
from opena2a.catalog.tiers import TierRule, TierRules, knee_flags, load_tier_rules, tier_for
from opena2a.store import open_db

REPO = Path(__file__).resolve().parents[1]
TIERS_TOML = REPO / 'opena2a' / 'data' / 'rules' / 'tiers.toml'
AA_MAP_TOML = REPO / 'opena2a' / 'data' / 'aa-map.toml'


class CatalogBuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env_patch = patch.dict(
            os.environ,
            {
                'OPENA2A_DATA_DIR': str(self.root / 'data'),
                'OPENA2A_CONFIG_DIR': str(self.root / 'config'),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.conn = open_db()
        self.addCleanup(self.conn.close)
        self.rules = load_tier_rules(TIERS_TOML)

    def _seed_aa(self, fetched_at: str = '2026-11-19T00:00:00Z'):
        rows = [
            {
                'slug': 'synth-neon-high',
                'name': 'Synth Neon (High)',
                'evaluations': {'artificial_analysis_intelligence_index': 58.0},
                'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': 1.5}},
                'pricing': {'price_1m_input_tokens': 2.0, 'price_1m_output_tokens': 8.0},
                'performance': {'median_output_tokens_per_second': 90.0},
            },
            {
                'slug': 'synth-neon-xhigh',
                'name': 'Synth Neon (XHigh)',
                'evaluations': {'artificial_analysis_intelligence_index': 58.5},
                'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': 2.5}},
                'pricing': {'price_1m_input_tokens': 2.0, 'price_1m_output_tokens': 8.0},
                'performance': {'median_output_tokens_per_second': 85.0},
            },
            {
                'slug': 'synth-flash-high',
                'name': 'Synth Flash (High)',
                'evaluations': {'artificial_analysis_intelligence_index': 31.0},
                'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': 7.5}},
                'pricing': {'price_1m_input_tokens': 1.0, 'price_1m_output_tokens': 4.0},
                'performance': {'median_output_tokens_per_second': 120.0,
                                'median_time_to_first_token_seconds': 1.25},
            },
        ]
        save_snapshot(self.conn, 5, rows, fetched_at)

    def _seed_agy(self, output: str, now: str = '2026-11-19T00:00:00Z'):
        return collect(
            self.conn,
            runner=lambda argv: output,
            agents=['antigravity'],
            now=now,
        )

    def test_tier_boundaries(self):
        self.assertEqual(tier_for(60.0, self.rules), 'frontier')
        self.assertEqual(tier_for(59.9, self.rules), 'high')
        self.assertEqual(tier_for(56.0, self.rules), 'high')
        self.assertEqual(tier_for(47.0, self.rules), 'medium')
        self.assertEqual(tier_for(46.9, self.rules), 'low')
        self.assertEqual(tier_for(None, self.rules), 'unknown')

    def test_knee_chain_compares_to_last_kept(self):
        rows = [
            {'agent': 'codex', 'model': 'm', 'effort': 'low', 'ii': 40.0, 'cost_per_task': 1.0},
            {'agent': 'codex', 'model': 'm', 'effort': 'medium', 'ii': 50.0, 'cost_per_task': 1.2},
            {'agent': 'codex', 'model': 'm', 'effort': 'high', 'ii': 50.5, 'cost_per_task': 2.0},
            {'agent': 'codex', 'model': 'm', 'effort': 'xhigh', 'ii': 51.0, 'cost_per_task': 3.0},
        ]
        self.assertEqual(knee_flags(rows, self.rules), {('codex', 'm', 'high')})

    def test_forbidden_row_listed_with_tier(self):
        self._seed_aa()
        self._seed_agy('gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n')
        labels = LabelSet(
            labels=(
                Label(
                    id='L-FLASH',
                    agent='antigravity',
                    model='gemini-3.8-flash',
                    effort=None,
                    value='forbidden',
                    reason='overpriced',
                    evidence='synthetic',
                    source='aa',
                    set_by='human',
                    set_at=date(2026, 11, 19),
                    premise='synthetic',
                ),
            ),
            defaults=frozenset(),
            specialties={},
        )
        mapping = [
            {
                'agent': 'antigravity',
                'model': 'gemini-3.8-flash',
                'effort': 'high',
                'aa_slug': 'synth-flash-high',
                'pool': 'gemini',
            }
        ]
        cat = build_catalog(
            self.conn,
            labels=labels,
            mapping=mapping,
            rules=self.rules,
            today=date(2026, 11, 19),
        )
        self.assertIsInstance(cat, Catalog)
        self.assertEqual(len(cat.rows), 1)
        row = cat.rows[0]
        self.assertEqual(row['status'], 'forbidden')
        self.assertEqual(row['tier'], 'low')
        self.assertEqual(row['pool'], 'gemini')
        self.assertEqual(row['facts_as_of'], '2026-11-19T00:00:00Z')
        self.assertEqual(row['ttft_s'], 1.25)
        expected_keys = {
            'agent', 'model', 'effort', 'cli_model_id', 'pool', 'aa_slug',
            'tier', 'ii', 'cost_per_task', 'price_in', 'price_out', 'tok_per_sec', 'ttft_s',
            'status', 'is_default', 'specialty', 'flags', 'labels', 'facts_as_of',
        }
        self.assertEqual(set(row.keys()), expected_keys)
        hist_count = self.conn.execute('SELECT COUNT(*) FROM label_history').fetchone()[0]
        self.assertEqual(hist_count, 1)

    def test_missing_slug_unknown_with_warning(self):
        self._seed_aa()
        self._seed_agy('gemini-4-neon-high\tGemini 4 Neon (High)\n')
        mapping = [
            {
                'agent': 'antigravity',
                'model': 'gemini-4-neon',
                'effort': 'high',
                'aa_slug': 'x-slug',
                'pool': 'gemini',
            }
        ]
        cat = build_catalog(
            self.conn,
            labels=LabelSet(labels=(), defaults=frozenset(), specialties={}),
            mapping=mapping,
            rules=self.rules,
            today=date(2026, 11, 19),
        )
        self.assertEqual(len(cat.rows), 1)
        self.assertEqual(cat.rows[0]['tier'], 'unknown')
        self.assertIn('aa_slug_missing:x-slug', cat.warnings)

    def test_stale_snapshot_warning(self):
        self._seed_aa(fetched_at='2026-11-09T00:00:00Z')
        self._seed_agy('gemini-4-neon-high\tGemini 4 Neon (High)\n')
        cat = build_catalog(
            self.conn,
            labels=LabelSet(labels=(), defaults=frozenset(), specialties={}),
            mapping=[],
            rules=self.rules,
            today=date(2026, 11, 19),
        )
        self.assertIn('aa_snapshot_stale:10', cat.warnings)

    def test_failed_agent_keeps_previous_rows_with_warning(self):
        self._seed_aa()
        self._seed_agy('gemini-4-neon-high\tGemini 4 Neon (High)\n', now='2026-11-19T00:00:00Z')
        self._seed_agy('Please log in\n', now='2026-11-19T06:00:00Z')
        mapping = [
            {
                'agent': 'antigravity',
                'model': 'gemini-4-neon',
                'effort': 'high',
                'aa_slug': 'synth-neon-high',
                'pool': 'gemini',
            }
        ]
        cat = build_catalog(
            self.conn,
            labels=LabelSet(labels=(), defaults=frozenset(), specialties={}),
            mapping=mapping,
            rules=self.rules,
            today=date(2026, 11, 19),
        )
        self.assertEqual(len(cat.rows), 1)
        self.assertEqual(cat.rows[0]['tier'], 'high')
        self.assertIn('inventory_failed:antigravity:empty', cat.warnings)

    def test_label_target_unknown_warning(self):
        self._seed_aa()
        self._seed_agy('gemini-4-neon-high\tGemini 4 Neon (High)\n')
        labels = LabelSet(
            labels=(
                Label(
                    id='L-GHOST',
                    agent='antigravity',
                    model='does-not-exist',
                    effort=None,
                    value='forbidden',
                    reason='other',
                    evidence='synthetic',
                    source='human',
                    set_by='human',
                    set_at=date(2026, 11, 19),
                    premise='synthetic',
                ),
            ),
            defaults=frozenset(),
            specialties={},
        )
        cat = build_catalog(
            self.conn,
            labels=labels,
            mapping=[],
            rules=self.rules,
            today=date(2026, 11, 19),
        )
        self.assertIn('label_target_unknown:L-GHOST', cat.warnings)

    def test_include_unmapped_and_knee_flag(self):
        self._seed_aa()
        self._seed_agy(
            'gemini-4-neon-high\tGemini 4 Neon (High)\n'
            'gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n'
            'unmapped-model-low\tUnmapped (Low)\n'
        )
        mapping = [
            {
                'agent': 'antigravity',
                'model': 'gemini-4-neon',
                'effort': 'high',
                'aa_slug': 'synth-neon-high',
                'pool': 'gemini',
            },
            {
                'agent': 'antigravity',
                'model': 'gemini-4-neon',
                'effort': 'xhigh',
                'aa_slug': 'synth-neon-xhigh',
                'pool': 'gemini',
            },
        ]
        cat_mapped = build_catalog(
            self.conn,
            labels=LabelSet(labels=(), defaults=frozenset(), specialties={}),
            mapping=mapping,
            rules=self.rules,
            today=date(2026, 11, 19),
            include_unmapped=False,
        )
        self.assertEqual(len(cat_mapped.rows), 2)
        by_effort = {r['effort']: r for r in cat_mapped.rows}
        self.assertEqual(by_effort['high']['flags'], [])
        self.assertEqual(by_effort['xhigh']['flags'], ['knee'])
        self.assertEqual(by_effort['xhigh']['status'], 'unlabeled')

        cat_all = build_catalog(
            self.conn,
            labels=LabelSet(labels=(), defaults=frozenset(), specialties={}),
            mapping=mapping,
            rules=self.rules,
            today=date(2026, 11, 19),
            include_unmapped=True,
        )
        self.assertEqual(len(cat_all.rows), 3)
        unmapped = [r for r in cat_all.rows if r['model'] == 'unmapped-model'][0]
        self.assertEqual(unmapped['tier'], 'unmapped')

    def test_inventory_stale_warning_skips_static_agents(self):
        self._seed_aa(fetched_at='2026-11-19T00:00:00Z')
        self._seed_agy('gemini-4-neon-high\tGemini 4 Neon (High)\n', now='2026-11-10T00:00:00Z')
        collect(self.conn, agents=['claude', 'dsh'], now='2026-11-10T00:00:00Z')
        cat = build_catalog(
            self.conn,
            labels=LabelSet(labels=(), defaults=frozenset(), specialties={}),
            mapping=[],
            rules=self.rules,
            today=date(2026, 11, 19),
        )
        self.assertIn('inventory_stale:antigravity:9', cat.warnings)
        self.assertFalse(any(w.startswith('inventory_stale:claude:') for w in cat.warnings))
        self.assertFalse(any(w.startswith('inventory_stale:dsh:') for w in cat.warnings))

    def test_staleness_converts_offset_timestamp_to_utc_date(self):
        self._seed_aa(fetched_at='2026-11-19T00:00:00Z')
        # 2026-11-19T01:00:00+08:00 is 2026-11-18T17:00:00Z (UTC date 2026-11-18)
        self._seed_agy('gemini-4-neon-high\tGemini 4 Neon (High)\n', now='2026-11-19T01:00:00+08:00')
        cat = build_catalog(
            self.conn,
            labels=LabelSet(labels=(), defaults=frozenset(), specialties={}),
            mapping=[],
            rules=self.rules,
            today=date(2026, 11, 20),
        )
        self.assertIn('inventory_stale:antigravity:2', cat.warnings)

    def test_default_and_specialty_target_unknown_warnings(self):
        self._seed_aa()
        self._seed_agy('gemini-4-neon-high\tGemini 4 Neon (High)\n')
        labels = LabelSet(
            labels=(),
            defaults=frozenset({
                ('antigravity', 'gemini-4-neon', 'high'),
                ('antigravity', 'gemini-4-neon', 'hgih'),
                ('codex', 'ghost-model', 'low'),
            }),
            specialties={
                ('antigravity', 'gemini-4-neon'): ('general',),
                ('antigravity', 'ghost-model'): ('security',),
            },
        )
        cat = build_catalog(
            self.conn,
            labels=labels,
            mapping=[],
            rules=self.rules,
            today=date(2026, 11, 19),
        )
        self.assertIn('default_target_unknown:antigravity/gemini-4-neon/hgih', cat.warnings)
        self.assertIn('default_target_unknown:codex/ghost-model/low', cat.warnings)
        self.assertNotIn('default_target_unknown:antigravity/gemini-4-neon/high', cat.warnings)
        self.assertIn('specialty_target_unknown:antigravity/ghost-model', cat.warnings)
        self.assertNotIn('specialty_target_unknown:antigravity/gemini-4-neon', cat.warnings)

    def test_flags_for_no_aa_score_and_no_aa_entry(self):
        save_snapshot(
            self.conn,
            5,
            [
                {
                    'slug': 'synth-no-ii',
                    'name': 'Synth No II',
                    'evaluations': {},
                }
            ],
            '2026-11-19T00:00:00Z',
        )
        self._seed_agy(
            'gemini-4-neon-high\tGemini 4 Neon (High)\n'
            'gemini-pro-orchestrator\tOrchestrator\n'
        )
        mapping = [
            {
                'agent': 'antigravity',
                'model': 'gemini-4-neon',
                'effort': 'high',
                'aa_slug': 'synth-no-ii',
                'pool': 'gemini',
            },
            {
                'agent': 'antigravity',
                'model': 'gemini-pro-orchestrator',
                'pool': 'gemini',
            },
        ]
        cat = build_catalog(
            self.conn,
            labels=LabelSet(labels=(), defaults=frozenset(), specialties={}),
            mapping=mapping,
            rules=self.rules,
            today=date(2026, 11, 19),
        )
        by_model = {r['model']: r for r in cat.rows}
        self.assertEqual(by_model['gemini-4-neon']['tier'], 'unknown')
        self.assertEqual(by_model['gemini-4-neon']['flags'], ['no_aa_score'])
        self.assertEqual(by_model['gemini-pro-orchestrator']['tier'], 'unknown')
        self.assertEqual(by_model['gemini-pro-orchestrator']['flags'], ['no_aa_entry'])
        self.assertEqual(cat.warnings, [])

    def test_load_mapping_validates_entries_and_real_aa_map(self):
        real_entries = load_mapping(AA_MAP_TOML)
        self.assertGreater(len(real_entries), 0)

        cases = [
            (
                'missing_model.toml',
                'schema_version = 1\n[[entries]]\nagent = "antigravity"\npool = "gemini"\n',
                'field',
                0,
            ),
            (
                'missing_pool.toml',
                'schema_version = 1\n[[entries]]\nagent = "antigravity"\nmodel = "m"\n',
                'field',
                0,
            ),
            (
                'bad_agent.toml',
                'schema_version = 1\n[[entries]]\nagent = "agy"\nmodel = "m"\npool = "gemini"\n',
                'agent',
                0,
            ),
            (
                'bad_effort.toml',
                'schema_version = 1\n[[entries]]\nagent = "antigravity"\nmodel = "m"\neffort = "hgih"\npool = "gemini"\n',
                'effort',
                0,
            ),
            (
                'bad_pool.toml',
                'schema_version = 1\n[[entries]]\nagent = "antigravity"\nmodel = "m"\npool = "bogus"\n',
                'pool',
                0,
            ),
            (
                'dup_entry.toml',
                (
                    'schema_version = 1\n'
                    '[[entries]]\nagent = "antigravity"\nmodel = "m"\neffort = "high"\npool = "gemini"\n'
                    '[[entries]]\nagent = "antigravity"\nmodel = "m"\neffort = "high"\npool = "gemini"\n'
                ),
                'duplicate',
                1,
            ),
        ]
        for fname, text, expected_code, expected_idx in cases:
            p = self.root / fname
            p.write_text(text, encoding='utf-8')
            with self.subTest(case=fname):
                with self.assertRaises(MappingError) as ctx:
                    load_mapping(p)
                self.assertEqual(ctx.exception.code, expected_code)
                self.assertEqual(ctx.exception.index, expected_idx)
                self.assertIn(f'index={expected_idx}', str(ctx.exception))

    def test_load_mapping_merges_optional_user_override_file(self):
        base = self.root / 'base-aa-map.toml'
        override = self.root / 'user-aa-map.toml'
        base.write_text(
            'schema_version = 1\n'
            '[[entries]]\nagent = "codex"\nmodel = "gpt-5"\neffort = "high"\npool = "default"\naa_slug = "old-slug"\n',
            encoding='utf-8',
        )
        # Missing optional override file is cleanly skipped.
        self.assertEqual(load_mapping([base, override]), [
            {'agent': 'codex', 'model': 'gpt-5', 'effort': 'high', 'pool': 'default', 'aa_slug': 'old-slug'},
        ])
        # Existing override updates matching key and appends new key.
        override.write_text(
            'schema_version = 1\n'
            '[[entries]]\nagent = "codex"\nmodel = "gpt-5"\neffort = "high"\npool = "default"\naa_slug = "new-slug"\n'
            '[[entries]]\nagent = "cursor"\nmodel = "auto"\npool = "cursor-models"\n',
            encoding='utf-8',
        )
        merged = load_mapping([base, override])
        by_key = {(row['agent'], row['model'], row.get('effort')): row for row in merged}
        self.assertEqual(by_key[('codex', 'gpt-5', 'high')]['aa_slug'], 'new-slug')
        self.assertEqual(by_key[('cursor', 'auto', None)]['pool'], 'cursor-models')
        self.assertNotIn('aa_slug', by_key[('cursor', 'auto', None)])
        # Invalid override raises MappingError.
        override.write_text('schema_version = 99\n', encoding='utf-8')
        with self.assertRaises(MappingError) as ctx:
            load_mapping([base, override])
        self.assertEqual(ctx.exception.code, 'schema_version')


if __name__ == '__main__':
    unittest.main()
