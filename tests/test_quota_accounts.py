import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.quota.accounts import SOURCE_KEYS, AccountError, load_accounts
from opena2a.timeutil import format_utc, from_epoch, parse_iso

EXAMPLE = Path(__file__).resolve().parents[1] / 'opena2a' / 'data' / 'accounts.example.toml'


class QuotaAccountsTests(unittest.TestCase):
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

    def _write(self, text: str) -> Path:
        path = self.root / 'accounts.toml'
        path.write_text(text, encoding='utf-8')
        return path

    def _code(self, text: str) -> AccountError:
        with self.assertRaises(AccountError) as ctx:
            load_accounts(self._write(text))
        return ctx.exception

    def test_example_file_loads(self):
        accounts = load_accounts(EXAMPLE)
        self.assertGreaterEqual(len(accounts), 4)
        for account in accounts:
            self.assertTrue(account.id.startswith('<') and account.id.endswith('>'), account.id)
        by_id = {a.id: a for a in accounts}
        self.assertFalse(by_id['<dsh>'].tracked)
        self.assertTrue(by_id['<codex-plus>'].tracked)
        self.assertEqual(by_id['<codex-plus>'].plan, 'plus')
        self.assertIsNone(by_id['<grok-main>'].expires)
        self.assertEqual(by_id['<agy-ultra>'].reserved_pools, ())
        self.assertEqual(SOURCE_KEYS['codex'], 'codex_profile')

    def test_agyw_profile_is_private_optional_and_agy_only(self):
        agy = '[[account]]\nid = "<agy-a>"\nagent = "antigravity"\nagy_account = "fixture-agy-id"\n'
        codex = '[[account]]\nid = "<codex-a>"\nagent = "codex"\n'
        field = 'agyw_profile = "Fixture_home-1"\n'
        old, = load_accounts(self._write(agy))
        self.assertIsNone(getattr(old, 'agyw_profile', 'missing field'))
        new, = load_accounts(self._write(agy + field))
        self.assertEqual(new.agyw_profile, 'Fixture_home-1')
        self.assertEqual(new.source_key, 'fixture-agy-id')
        self.assertNotIn(new.agyw_profile, repr(new))
        self.assertEqual(self._code(codex + field).code, 'agyw_profile')
        other = '[[account]]\nid = "<agy-b>"\nagent = "antigravity"\n'
        self.assertEqual(self._code(agy + field + other + field).code, 'duplicate_agyw_profile')
        for value in ('-option', 'contains space', '../outside', r'bad\tname', 'a' * 33):
            with self.subTest(value=value):
                error = self._code(agy + f'agyw_profile = "{value}"\n')
                self.assertEqual(error.code, 'agyw_profile')
                self.assertNotIn(value, str(error))

    def test_rejects_bad_placeholder(self):
        err = self._code('[[account]]\nid = "realname"\nagent = "codex"\n')
        self.assertEqual(err.code, 'id')
        self.assertEqual(err.index, 0)

    def test_rejects_placeholder_with_trailing_newline(self):
        err = self._code('[[account]]\nid = "<a>\\n"\nagent = "codex"\n')
        self.assertEqual(err.code, 'id')

    def test_rejects_duplicate_id(self):
        err = self._code(
            '[[account]]\nid = "<a>"\nagent = "codex"\n'
            '[[account]]\nid = "<a>"\nagent = "grok"\n'
        )
        self.assertEqual(err.code, 'duplicate')
        self.assertEqual(err.index, 1)

    def test_rejects_foreign_source_key(self):
        err = self._code('[[account]]\nid = "<a>"\nagent = "codex"\nagy_account = "x"\n')
        self.assertEqual(err.code, 'source_key')

    def test_duplicate_source_key_rejected(self):
        distinct = (
            '[[account]]\nid = "<grok>"\nagent = "grok"\ngrok_account = "fixture-key"\n'
            '[[account]]\nid = "<codex-a>"\nagent = "codex"\ncodex_profile = "fixture-key"\n'
        )
        self.assertEqual(len(load_accounts(self._write(distinct))), 2)
        err = self._code(
            distinct + '[[account]]\nid = "<codex-b>"\nagent = "codex"\n'
            'codex_profile = "fixture-key"\ntracked = false\n',
        )
        self.assertEqual((err.code, err.index), ('duplicate_source', 2))
        self.assertNotIn('fixture-key', str(err))

    def test_rejects_second_claude_account(self):
        err = self._code(
            '[[account]]\nid = "<claude-a>"\nagent = "claude"\n'
            '[[account]]\nid = "<claude-b>"\nagent = "claude"\n'
        )
        self.assertEqual(err.code, 'single_account')
        # An untracked second account is allowed.
        accounts = load_accounts(self._write(
            '[[account]]\nid = "<claude-a>"\nagent = "claude"\n'
            '[[account]]\nid = "<claude-b>"\nagent = "claude"\ntracked = false\n'
        ))
        self.assertEqual(len(accounts), 2)

    def test_rejects_unknown_key_agent_and_expires(self):
        self.assertEqual(self._code('[[account]]\nid = "<a>"\nagent = "codex"\nemail = "x"\n').code, 'unknown_key')
        self.assertEqual(self._code('[[account]]\nid = "<a>"\nagent = "agy"\n').code, 'agent')
        self.assertEqual(self._code('[[account]]\nid = "<a>"\nagent = "grok"\nexpires = "2026-12-01"\n').code, 'expires')

    def test_reserved_pools_rejects_invalid_values_without_echoing_them(self):
        account = '[[account]]\nid = "<agy-a>"\nagent = "antigravity"\n'
        for value in ('"gemini"', '[42]', '["fixture@example.com"]'):
            with self.subTest(value=value):
                error = self._code(account + f'reserved_pools = {value}\n')
                self.assertEqual(error.code, 'reserved_pools')
                self.assertNotIn('fixture@example.com', str(error))

    def test_missing_file(self):
        with self.assertRaises(AccountError) as ctx:
            load_accounts()
        self.assertEqual(ctx.exception.code, 'missing')

    def test_parse_iso_and_epoch(self):
        self.assertEqual(from_epoch(1763600000000, millis=True), from_epoch(1763600000, millis=False))
        self.assertEqual(from_epoch(1763600000, millis=False), '2025-11-20T00:53:20Z')
        self.assertEqual(parse_iso('2026-11-20T10:37:00+08:00'), '2026-11-20T02:37:00Z')
        self.assertEqual(parse_iso('2026-11-20T02:37:00Z'), '2026-11-20T02:37:00Z')
        self.assertEqual(parse_iso('2026-11-20T02:37:00'), '2026-11-20T02:37:00Z')
        with self.assertRaises(ValueError):
            parse_iso('yesterday')
        self.assertEqual(format_utc('2026-11-20T10:37:00+08:00'), '2026-11-20T02:37:00Z')


if __name__ == '__main__':
    unittest.main()
