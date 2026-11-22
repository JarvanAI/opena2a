from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from opena2a.catalog.aa import save_snapshot as save_aa
from opena2a.catalog.inventory import collect
from opena2a.daemon.delivery import HumanChannel
from opena2a.router.rules import RULES_PATH
from opena2a.store import open_db

NOW = '2030-01-01T12:00:00Z'
LATER = '2030-01-02T12:00:00Z'


class StrategyWatchTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = workspace / 'data'
        self.config = workspace / 'config'
        self.config.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_DATA_DIR': str(self.root), 'OPENA2A_CONFIG_DIR': str(self.config),
        }))
        self.conn = self.enterContext(closing(open_db()))
        self.rules_path = workspace / 'rules.toml'
        self.rules_path.write_bytes(RULES_PATH.read_bytes())
        self.enterContext(patch('opena2a.strategy.RULES_PATH', self.rules_path))
        self.write_config('rsi.toml', 'version = 1\nchannel = "feishu"\n')
        self.accounts('fixture-initial')
        self.expect('claude/fable')
        collect(self.conn, agents=['claude'], now=NOW)
        self.sender = self.enterContext(patch.object(HumanChannel, '_send_feishu', return_value=True))
        self.channel = HumanChannel(self.root)
        self.enterContext(patch('opena2a.cli_recommend.collect_quota',
                                side_effect=AssertionError('watch attempted quota collection')))

    def write_config(self, name, content):
        path = self.config / name
        path.write_text(content, encoding='utf-8')
        path.chmod(0o600)

    def accounts(self, identifier):
        self.write_config('accounts.toml', f'[[account]]\nid = "<{identifier}>"\nagent = "claude"\nplan = "pro"\n')
        self.write_config('account-labels.toml', f'[labels]\n"<{identifier}>" = "Private Fixture Display"\n')

    def expect(self, model):
        self.write_config('strategy-expectations.toml', f"""version = 1
[[expectation]]
id = "fixture-exclude"
kind = "exclude"
role = "rootorc"
model = "{model}"
origin = "Human 2030-01-01"
summary = "Fixture private policy"
""")

    def watch(self, at=NOW):
        from opena2a.daemon.strategy import watch_strategy

        return watch_strategy(self.conn, root=self.root, channel=self.channel, now=at, rules_path=self.rules_path)

    def snapshots(self):
        return sorted((self.root / 'strategy').glob('*-auto.json'))

    def test_daemon_watches_all_five_inputs_and_ignores_unchanged_inventory_and_quota(self):
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 1)
        save_aa(self.conn, 5, [{'slug': 'claude-opus-5-5-xhigh', 'name': 'Opus Fixture', 'evaluations': {}}], NOW)
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 2)
        collect(self.conn, agents=['antigravity'], runner=lambda _: 'gemini-4-neon-xhigh\tFixture', now=NOW)
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 3)
        self.accounts('fixture-next')
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 4)
        self.rules_path.write_bytes(self.rules_path.read_bytes() + b'\n# changed fixture\n')
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 5)
        self.expect('claude/haiku')
        self.assertEqual(self.watch(), ())
        self.assertEqual(len(self.snapshots()), 6)
        collect(self.conn, agents=['antigravity'], runner=lambda _: 'gemini-4-neon-xhigh\tFixture', now=LATER)
        with self.conn:
            self.conn.execute('INSERT INTO quota_runs (source, started_at, ok) VALUES (?, ?, ?)', ('orca', LATER, 1))
        self.assertEqual(self.watch(LATER), ())
        self.assertEqual(len(self.snapshots()), 6)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM decisions').fetchone()[0], 0)

    def test_notice_has_only_counts_and_is_throttled_independently_per_category(self):
        from opena2a.strategy import confirm

        self.watch()
        confirm(self.root / 'strategy', self.snapshots()[0].name)
        self.accounts('fixture-moved')
        self.watch()
        self.assertEqual(self.sender.call_count, 1)
        first = self.sender.call_args.args[0]
        self.assertIn('需要 Human 核对', first)
        self.assertNotIn('期望违反', first)
        self.expect('claude/opus')
        self.watch()
        self.assertEqual(self.sender.call_count, 2)
        second = self.sender.call_args.args[0]
        self.assertIn('期望违反', second)
        self.assertNotIn('需要 Human 核对', second)
        self.accounts('fixture-again')
        self.watch()
        self.assertEqual(self.sender.call_count, 2)
        self.accounts('fixture-next-day')
        self.watch(LATER)
        self.assertEqual(self.sender.call_count, 3)
        last = self.sender.call_args.args[0]
        self.assertIn('期望违反', last)
        self.assertIn('需要 Human 核对', last)
        for body, _ in (call.args for call in self.sender.call_args_list):
            self.assertIn('核对策略', body)
            for private in ('Fixture', 'fixture', 'claude', '<', '%', '2030', '12:00'):
                self.assertNotIn(private, body)
        stored = json.loads(self.snapshots()[-1].read_text())
        self.assertFalse(stored['preview'])
