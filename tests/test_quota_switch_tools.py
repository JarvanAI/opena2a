import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.quota.accounts import Account
from opena2a.quota import switch_tools
from opena2a.quota.model import QuotaSourceError

FIXTURES = Path(__file__).parent / 'fixtures' / 'quota'
CODEX = Account('<codex-plus>', 'codex', 'plus', 'fixture-codex-profile', None, True)
AGY = Account('<agy-ultra>', 'antigravity', None, 'fixture-agy-id', None, True)
AGY_PRO = Account('<agy-pro>', 'antigravity', None, 'fixture-agy-b', None, True)
GROK = Account('<grok>', 'grok', None, 'fixture-grok-id', None, True)
NOW = '2026-09-09T12:00:00Z'


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding='utf-8'))


class SwitchToolTests(unittest.TestCase):
    def codex(self):
        return switch_tools.parse_codex_auth(
            {CODEX.source_key: fixture('codex-auth-usage.json')}, CODEX.source_key, [CODEX],
        )

    def agy(self):
        return switch_tools.parse_agy_auth(fixture('agy-auth-usage.json'), [AGY, AGY_PRO])

    def test_codex_auth_uses_window_seconds_not_derived_names(self):
        result = self.codex()
        self.assertEqual([(row.period, row.used_percent) for row in result.observations], [('weekly', 80)])
        self.assertEqual(result.observations[0].observed_at, '2026-09-09T02:00:00Z')
        self.assertEqual(result.observations[0].resets_at, '1970-01-01T01:00:00Z')

    def test_codex_auth_null_secondary_skipped(self):
        self.assertEqual(len(self.codex().observations), 1)
        self.assertEqual(self.codex().warnings, [])

    def test_codex_auth_reset_credit_count(self):
        credits, = self.codex().credits
        self.assertEqual((credits.available, credits.expiries), (2, ()))

    def test_codex_auth_reads_only_usage_json(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            profile = home / 'accounts' / 'profiles' / CODEX.source_key
            profile.mkdir(parents=True)
            (home / 'accounts' / 'current_profile').write_text(CODEX.source_key + '\n', encoding='utf-8')
            for name in ('auth.json', 'meta.json'):
                (profile / name).write_text('fixture', encoding='utf-8')
            (profile / 'usage.json').write_text('{}', encoding='utf-8')
            link_profile = profile.with_name('fixture-symlink')
            link_profile.mkdir()
            (link_profile / 'usage.json').symlink_to(profile / 'auth.json')
            with patch.object(switch_tools, '_read_json', wraps=switch_tools._read_json) as read:
                usages, active, warnings = switch_tools.read_codex_auth(home)
            self.assertEqual([call.args[0] for call in read.call_args_list], [profile / 'usage.json'])
            self.assertEqual((usages, active, warnings), ({CODEX.source_key: {}}, CODEX.source_key, []))

    def test_codex_auth_current_profile_sets_active(self):
        self.assertEqual(self.codex().active, {'codex': CODEX.id})

    def test_codex_auth_unknown_profile_and_no_rate_limit_warn(self):
        result = switch_tools.parse_codex_auth(
            {CODEX.source_key: {}, 'fixture-unknown-profile': {}}, None, [CODEX],
        )
        self.assertCountEqual(result.warnings, [
            'codex_auth_unconfigured=1', 'codex_auth_no_rate_limit:<codex-plus>',
        ])
        self.assertEqual(result.observations, [])

    def test_agy_remaining_converted_to_used(self):
        result = self.agy()
        self.assertEqual([row.used_percent for row in result.observations], [60.0, 30.0])
        self.assertEqual(result.active, {'antigravity': AGY.id})

    def test_agy_usage_error_isolated(self):
        result = self.agy()
        self.assertIn('agy_usage_error:<agy-pro>', result.warnings)
        self.assertTrue(result.observations)
        self.assertTrue(all(row.account == AGY.id for row in result.observations))

    def test_agy_unconfigured_counted_not_named(self):
        self.assertIn('agy_unconfigured=1', self.agy().warnings)
        self.assertNotIn('fixture-agy-unconfigured', repr(self.agy().warnings))

    def test_agy_schema_version_checked(self):
        with self.assertRaisesRegex(QuotaSourceError, '^schema_version$'):
            switch_tools.parse_agy_auth({'schema_version': 2}, [AGY])

    def test_grok_weekly_and_active(self):
        result = switch_tools.parse_grok_switch(fixture('grok-switch-list.json'), [GROK], NOW)
        row, = result.observations
        self.assertEqual((row.period, row.observed_at, row.used_percent), ('weekly', NOW, 15))
        self.assertEqual(result.active, {'grok': GROK.id})

    def test_grok_offline_only_sets_active(self):
        payload = fixture('grok-switch-list.json')
        payload['quotas'] = {}
        result = switch_tools.parse_grok_switch(payload, [GROK], NOW)
        self.assertEqual(result.active, {'grok': GROK.id})
        self.assertEqual(result.observations, [])
