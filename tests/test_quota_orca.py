from dataclasses import asdict
import json
from pathlib import Path
import unittest

from opena2a.quota.accounts import SOURCE_KEYS, Account
from opena2a.quota.model import QuotaSourceError
from opena2a.quota.orca import parse_orca

FIXTURE = Path(__file__).parent / 'fixtures' / 'quota' / 'orca-account-list.json'


class QuotaOrcaTests(unittest.TestCase):
    def setUp(self):
        self.payload = json.loads(FIXTURE.read_text(encoding='utf-8'))
        self.limits = self.payload['result']['rateLimits']
        self.accounts = [
            Account(f'<{agent}>', agent, None, None, None, True)
            for agent in self.limits
        ]
        self.active = {account.agent: account.id for account in self.accounts if account.agent in SOURCE_KEYS}

    def parse(self, active=None):
        return parse_orca(self.payload, self.accounts, self.active if active is None else active)

    def observations(self, agent, active=None):
        return [item for item in self.parse(active).observations if item.agent == agent]

    def test_claude_two_windows(self):
        rows = self.observations('claude')
        self.assertEqual([row.period for row in rows], ['5h', 'weekly'])
        self.assertEqual(rows[0].resets_at, '1970-01-01T01:00:00Z')
        self.assertEqual(rows[0].observed_at, '1970-01-01T00:00:00Z')
        self.assertIsNone(rows[1].resets_at)

    def test_agy_buckets_to_pools(self):
        rows = self.observations('antigravity')
        self.assertCountEqual(
            [(row.pool, row.period) for row in rows],
            [('gemini', '5h'), ('gemini', 'weekly'), ('claude-gpt', '5h'),
             ('claude-gpt', 'weekly'), ('argon', 'weekly')],
        )

    def test_cursor_monthly_two_pools(self):
        self.assertEqual(
            [(row.pool, row.period) for row in self.observations('cursor')],
            [('cursor-models', 'monthly'), ('other', 'monthly')],
        )

    def test_codex_reset_credits(self):
        credit, = self.parse().credits
        self.assertEqual(credit.available, 3)
        self.assertEqual(credit.expiries, (
            '1970-01-01T01:00:00Z', '1970-01-01T03:00:00Z', '1970-01-01T04:00:00Z',
        ))
        row, = self.observations('codex')
        self.assertEqual(row.period, 'weekly')

    def test_unavailable_provider_warns(self):
        self.limits['grok']['status'] = 'error'
        self.assertIn('orca_grok_unavailable', self.parse().warnings)
        self.assertFalse(self.observations('grok'))

    def test_unattributed_with_two_accounts(self):
        self.accounts.append(Account('<codex-b>', 'codex', None, None, None, True))
        self.assertIn('orca_codex_unattributed', self.parse({}).warnings)
        self.assertFalse(self.observations('codex', {}))
        result = self.parse({'codex': '<codex-b>'})
        self.assertEqual([row.account for row in result.observations if row.agent == 'codex'], ['<codex-b>'])

    def test_orca_single_candidate_needs_active_for_switch_agents(self):
        result = self.parse({})
        self.assertEqual({row.agent for row in result.observations}, {'claude', 'cursor'})
        for agent in SOURCE_KEYS:
            with self.subTest(agent=agent):
                self.assertIn(f'orca_{agent}_unattributed', result.warnings)
                wrong_active = self.parse({agent: '<unconfigured>'})
                self.assertIn(f'orca_{agent}_unattributed', wrong_active.warnings)
                self.assertFalse(any(row.agent == agent for row in wrong_active.observations))
                self.assertTrue(self.observations(agent))

        self.accounts.append(Account('<untracked>', 'codex', None, None, None, False))
        result = self.parse({'codex': '<untracked>'})
        self.assertIn('orca_codex_unattributed', result.warnings)
        self.assertFalse(any(row.agent == 'codex' for row in result.observations))

    def test_unknown_window_skipped(self):
        self.limits['codex']['session']['windowMinutes'] = 1440
        self.assertIn('window_unknown', self.parse().warnings)
        self.assertFalse(self.observations('codex'))

    def test_invalid_percent_skipped(self):
        self.limits['grok']['weekly']['usedPercent'] = 101
        self.assertIn('percent_out_of_range', self.parse().warnings)
        self.assertFalse(self.observations('grok'))

    def test_never_emits_private_fields(self):
        result = json.dumps(asdict(self.parse()))
        for value in ('someone@example.com', 'providerAccountId', 'fixture-private-identifier'):
            self.assertNotIn(value, result)

    def test_invalid_envelope_raises_schema_error(self):
        with self.assertRaisesRegex(QuotaSourceError, '^schema$'):
            parse_orca({'ok': True, 'result': {}}, self.accounts, {})
